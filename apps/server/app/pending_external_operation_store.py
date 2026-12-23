"""Durable store for Pending External Operations (PEO).

docs/decisions/agent-tool-invocation-foundation-adr.md SS5.8/SS8: the
approval-gated intermediate state of one `external`-boundary Tool
Invocation, between structural validation and actual execution. Persisted
in its own bounded Postgres table -- analogous in shape and ownership
pattern to WorkspaceUpdateProposalDecisionStore, but a separate store (the
C2 rejection in the ADR's SS4: WUP's own schema does not fit a PEO record,
and this ADR does not extend or repurpose it). This durable store is the
source of truth, not EventBus.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .models import PendingExternalOperationRecord, PendingExternalOperationState, ToolExecutionResult
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config

PENDING_EXTERNAL_OPERATION_LIST_MAX_LIMIT = 200

# SS5.8's closed, linear state machine. Non-terminal/in-flight states are
# exactly what "currently-prepared" (SS5.8's own API surface wording) and
# criterion 9's "wherever pending/in-flight operations are shown" together
# require the list endpoint to surface.
_NON_TERMINAL_STATES = ("prepared", "approved", "executing")
# PEO Enforcement Foundation (docs/decisions/
# peo-enforcement-foundation-adr.md SS5.3, SS5.7): `cancelled` is an
# additive terminal state, reachable *only* as `prepared -> cancelled` /
# `approved -> cancelled`, written *only* by the operator Cancel
# transaction on a `waiting_for_human_approval` run. It is a second
# human-driven terminal path alongside `rejected`, kept distinct so audit
# can tell "the operator denied this specific operation" from "the whole
# logical run was cancelled". `executing -> cancelled` is never allowed.
_TERMINAL_STATES = ("executed_ok", "executed_error", "executed_timeout", "rejected", "cancelled")


class PendingExternalOperationStore:
    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_external_operations (
                    id uuid PRIMARY KEY,
                    project_id text NOT NULL,
                    workspace_id text NOT NULL,
                    chat_id uuid NOT NULL,
                    message_id uuid NOT NULL,
                    local_seq integer NOT NULL,
                    run_id uuid NOT NULL,
                    agent_id text NOT NULL,
                    tool_id text NOT NULL,
                    action text NOT NULL,
                    params jsonb NOT NULL,
                    artifact_id text NULL,
                    resolved_destination text NOT NULL,
                    state text NOT NULL CHECK (
                        state IN (
                            'prepared', 'approved', 'executing',
                            'executed_ok', 'executed_error', 'executed_timeout',
                            'rejected', 'cancelled'
                        )
                    ),
                    created_at timestamptz NOT NULL,
                    decision text NULL CHECK (decision IN ('approved', 'rejected')),
                    decided_at timestamptz NULL,
                    executed_at timestamptz NULL,
                    result jsonb NULL,
                    failure_reason text NULL,
                    UNIQUE (chat_id, message_id, local_seq)
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS pending_external_operations_workspace_state_idx
                ON pending_external_operations (project_id, workspace_id, state, created_at DESC)
                """
            )
            # PEO Enforcement Foundation (docs/decisions/
            # peo-enforcement-foundation-adr.md SS5.3): extend the inline,
            # auto-named `pending_external_operations_state_check` with the
            # additive terminal state `cancelled`. Same guarded
            # `DO $$ ... pg_constraint ...` idempotency pattern used for
            # `chat_runs_status_check`; the guard inspects the constraint
            # definition so this is a no-op on every startup after the
            # first.
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'pending_external_operations_state_check'
                          AND pg_get_constraintdef(oid) LIKE '%cancelled%'
                    ) THEN
                        ALTER TABLE pending_external_operations
                            DROP CONSTRAINT IF EXISTS pending_external_operations_state_check;
                        ALTER TABLE pending_external_operations
                        ADD CONSTRAINT pending_external_operations_state_check
                        CHECK (state IN (
                            'prepared', 'approved', 'executing',
                            'executed_ok', 'executed_error', 'executed_timeout',
                            'rejected', 'cancelled'
                        ));
                    END IF;
                END
                $$;
                """
            )
            # Server Connections / Target Registry Phase 2 ADR §5.18/§5.20.14:
            # additive, tolerant, nullable jsonb column. NO CHECK on the
            # action-specific shape; NO migration scan / row rewrite. The
            # generic model type is `JsonValue | None`, so any legacy/corrupt
            # value still loads and `environment_ops/execute` turns it into
            # `approval_context_changed` rather than a parse error.
            await connection.execute(
                "ALTER TABLE pending_external_operations ADD COLUMN IF NOT EXISTS approval_binding jsonb NULL"
            )

    # -- creation -----------------------------------------------------

    async def create(
        self,
        *,
        project_id: str,
        workspace_id: str,
        chat_id: UUID,
        message_id: UUID,
        local_seq: int,
        run_id: UUID,
        agent_id: str,
        tool_id: str,
        action: str,
        params: dict[str, object],
        artifact_id: str | None,
        resolved_destination: str,
        approval_binding: object | None = None,
        # PEO Enforcement Foundation (docs/decisions/
        # peo-enforcement-foundation-adr.md SS5.4a): the production boundary
        # path now INSERTs boundary PEO rows inside
        # ChatStore.publish_approval_boundary()'s atomic transaction, not
        # here. This optional parameter lets a caller that already
        # pre-allocated the id (a PreparedExternalOperationSpec) persist a
        # row with that exact id -- keeping the assistant message's
        # ToolInvocationReference.pending_operation_id valid.
        operation_id: UUID | None = None,
    ) -> tuple[PendingExternalOperationRecord, bool]:
        """Insert once, or return the winner of a concurrent retry.

        Keyed by (chat_id, message_id, local_seq) -- ADR SS9: "PEO creation
        is keyed by (chat_id, message_id, local sequence id) with a
        uniqueness constraint, so reprocessing the same declared batch
        cannot create a second PEO for the same logical declared entry."
        """
        operation_id = operation_id or uuid4()
        created_at = datetime.now(UTC)
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    INSERT INTO pending_external_operations (
                        id, project_id, workspace_id, chat_id, message_id, local_seq,
                        run_id, agent_id, tool_id, action, params, artifact_id,
                        resolved_destination, approval_binding, state, created_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, 'prepared', %s
                    )
                    ON CONFLICT (chat_id, message_id, local_seq) DO NOTHING
                    RETURNING *
                    """,
                    (
                        operation_id,
                        project_id,
                        workspace_id,
                        chat_id,
                        message_id,
                        local_seq,
                        run_id,
                        agent_id,
                        tool_id,
                        action,
                        Jsonb(params),
                        artifact_id,
                        resolved_destination,
                        Jsonb(approval_binding) if approval_binding is not None else None,
                        created_at,
                    ),
                )
                row = await cursor.fetchone()
                if row is not None:
                    return _record_from_row(row), True

                await cursor.execute(
                    """
                    SELECT * FROM pending_external_operations
                    WHERE chat_id = %s AND message_id = %s AND local_seq = %s
                    """,
                    (chat_id, message_id, local_seq),
                )
                existing = await cursor.fetchone()
                if existing is None:
                    raise RuntimeError("Failed to resolve idempotent Pending External Operation.")
                return _record_from_row(existing), False

    # -- reads ----------------------------------------------------------

    async def get(self, operation_id: UUID) -> PendingExternalOperationRecord | None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    "SELECT * FROM pending_external_operations WHERE id = %s",
                    (operation_id,),
                )
                row = await cursor.fetchone()
        return None if row is None else _record_from_row(row)

    async def list_pending(
        self,
        *,
        project_id: str,
        workspace_id: str,
        chat_id: UUID | None = None,
        limit: int = PENDING_EXTERNAL_OPERATION_LIST_MAX_LIMIT,
    ) -> list[PendingExternalOperationRecord]:
        """Non-terminal (`prepared`/`approved`/`executing`) PEOs for this
        Project/Workspace, newest first, bounded.

        PEO Enforcement Foundation ADR Amendment 1 (`peo-enforcement-
        foundation-adr.md` SS5.26a) / Implementation Review blocker 3: an
        optional `chat_id` constrains the SQL `WHERE` clause **before** the
        `LIMIT` is applied, so absence from the (Chat-scoped) result is
        authoritative negative evidence that this Chat has no pending
        approval boundary -- unlike the unfiltered Workspace-wide page,
        where a bounded first page can omit an older Chat's still-pending
        row when many newer PEOs exist in other Chats. Omitting `chat_id`
        preserves the existing unfiltered behavior exactly.
        """
        bounded_limit = max(1, min(limit, PENDING_EXTERNAL_OPERATION_LIST_MAX_LIMIT))
        where = "project_id = %s AND workspace_id = %s AND state = ANY(%s)"
        params: list[object] = [project_id, workspace_id, list(_NON_TERMINAL_STATES)]
        if chat_id is not None:
            where += " AND chat_id = %s"
            params.append(chat_id)
        params.append(bounded_limit)
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    SELECT * FROM pending_external_operations
                    WHERE {where}
                    ORDER BY created_at DESC, id DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                rows = await cursor.fetchall()
        return [_record_from_row(row) for row in rows]

    async def list_by_boundary(
        self, *, run_id: UUID, message_id: UUID
    ) -> list[PendingExternalOperationRecord]:
        """PEO Enforcement Foundation (docs/decisions/
        peo-enforcement-foundation-adr.md SS5.4/SS5.5): every PEO of the
        approval boundary `(run_id, message_id)`, in declaration order.
        Resume eligibility (SS5.5) and the boundary-outcome payload (SS5.10)
        are both evaluated over exactly this set -- never over "all PEOs
        ever associated with run_id".
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT * FROM pending_external_operations
                    WHERE run_id = %s AND message_id = %s
                    ORDER BY local_seq ASC
                    """,
                    (run_id, message_id),
                )
                rows = await cursor.fetchall()
        return [_record_from_row(row) for row in rows]

    async def list_for_run(self, run_id: UUID) -> list[PendingExternalOperationRecord]:
        """Every PEO ever associated with `run_id`, oldest first.

        Read-only. Used by product-visibility projections that must derive
        a lifecycle fact from AUTHORITATIVE PEO state rather than from a
        best-effort product-history row -- e.g. Device Operation History's
        `final_outcome` needs the authoritative "the initial
        `device_ops/propose_plan` PEO was rejected and no approved Plan was
        ever activated" fact (Managed-Machine Governance and Device
        Connections ADR SS5.33.10 #11 / SS5.33.10d).
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT * FROM pending_external_operations
                    WHERE run_id = %s
                    ORDER BY created_at ASC, local_seq ASC, id ASC
                    """,
                    (run_id,),
                )
                rows = await cursor.fetchall()
        return [_record_from_row(row) for row in rows]

    # -- state transitions ------------------------------------------------

    async def approve(self, operation_id: UUID) -> tuple[PendingExternalOperationRecord | None, bool]:
        """Atomic `prepared -> approved` compare-and-set.

        Returns (record, transitioned). `record` is None only if no such
        PEO exists at all. `transitioned=False` with a non-None record
        means the PEO was not in `prepared` -- the caller (the API layer)
        decides whether that is an idempotent no-op (already approved/
        executing/executed_*) or a refusal (already rejected).
        """
        decided_at = datetime.now(UTC)
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    UPDATE pending_external_operations
                    SET state = 'approved', decision = 'approved', decided_at = %s
                    WHERE id = %s AND state = 'prepared'
                    RETURNING *
                    """,
                    (decided_at, operation_id),
                )
                row = await cursor.fetchone()
                if row is not None:
                    return _record_from_row(row), True

                await cursor.execute(
                    "SELECT * FROM pending_external_operations WHERE id = %s",
                    (operation_id,),
                )
                existing = await cursor.fetchone()
        return (None, False) if existing is None else (_record_from_row(existing), False)

    async def reject(self, operation_id: UUID) -> tuple[PendingExternalOperationRecord | None, bool]:
        """Atomic `prepared -> rejected` compare-and-set. Same
        (record, transitioned) contract as approve() above.
        """
        decided_at = datetime.now(UTC)
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    UPDATE pending_external_operations
                    SET state = 'rejected', decision = 'rejected', decided_at = %s
                    WHERE id = %s AND state = 'prepared'
                    RETURNING *
                    """,
                    (decided_at, operation_id),
                )
                row = await cursor.fetchone()
                if row is not None:
                    return _record_from_row(row), True

                await cursor.execute(
                    "SELECT * FROM pending_external_operations WHERE id = %s",
                    (operation_id,),
                )
                existing = await cursor.fetchone()
        return (None, False) if existing is None else (_record_from_row(existing), False)

    async def claim_executing(self, operation_id: UUID) -> PendingExternalOperationRecord | None:
        """Atomic `approved -> executing` compare-and-set (SS5.8: "entered
        atomically (single compare-and-set on the stored record)"). Returns
        None if the PEO was not in `approved` (already claimed, or never
        approved) -- the caller must not execute in that case.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    UPDATE pending_external_operations
                    SET state = 'executing'
                    WHERE id = %s AND state = 'approved'
                    RETURNING *
                    """,
                    (operation_id,),
                )
                row = await cursor.fetchone()
        return None if row is None else _record_from_row(row)

    async def finish_execution(
        self,
        operation_id: UUID,
        *,
        state: PendingExternalOperationState,
        result: ToolExecutionResult | None,
        failure_reason: str | None = None,
    ) -> PendingExternalOperationRecord | None:
        """Atomic `executing -> executed_*` compare-and-set."""
        executed_at = datetime.now(UTC)
        result_payload = result.model_dump() if result is not None else None
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    UPDATE pending_external_operations
                    SET state = %s, executed_at = %s, result = %s, failure_reason = %s
                    WHERE id = %s AND state = 'executing'
                    RETURNING *
                    """,
                    (state, executed_at, Jsonb(result_payload) if result_payload is not None else None, failure_reason, operation_id),
                )
                row = await cursor.fetchone()
        return None if row is None else _record_from_row(row)

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


def _record_from_row(row: dict) -> PendingExternalOperationRecord:
    result_payload = row["result"]
    if isinstance(result_payload, str):
        result_payload = json.loads(result_payload)
    return PendingExternalOperationRecord(
        id=str(row["id"]),
        project_id=row["project_id"],
        workspace_id=row["workspace_id"],
        chat_id=str(row["chat_id"]),
        message_id=str(row["message_id"]),
        run_id=str(row["run_id"]),
        agent_id=row["agent_id"],
        tool_id=row["tool_id"],
        action=row["action"],
        params=row["params"] or {},
        artifact_id=row["artifact_id"],
        resolved_destination=row["resolved_destination"],
        state=row["state"],
        created_at=row["created_at"].isoformat(),
        decision=row["decision"],
        decided_at=row["decided_at"].isoformat() if row["decided_at"] is not None else None,
        executed_at=row["executed_at"].isoformat() if row["executed_at"] is not None else None,
        result=ToolExecutionResult.model_validate(result_payload) if result_payload is not None else None,
        failure_reason=row["failure_reason"],
        # ADR §5.20.14: assigned exactly as the jsonb driver returned it --
        # no coercion, no re-parse, no schema check. Any legacy/corrupt
        # value stays representable so this row and every unrelated row
        # keep loading. `.get` tolerates a pre-migration row shape in tests.
        approval_binding=row.get("approval_binding"),
    )


pending_external_operation_store = StoreHandle(PendingExternalOperationStore)
