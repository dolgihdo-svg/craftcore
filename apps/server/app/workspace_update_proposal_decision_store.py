from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .models import WorkspaceUpdateProposalDecisionRecord
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config


WORKSPACE_UPDATE_PROPOSAL_DECISION_HISTORY_MAX_LIMIT = 100
# Durable Decision Hydration Phase 1 (docs/decisions/
# workspace-update-proposal-durable-decision-hydration-phase1-adr.md SS8):
# a defensive ceiling for the chat-scoped read, not a product-facing
# limit. No realistic Chat approaches this value (SS4 fact 6: at most one
# decision row per message); it exists only so a future, unrelated
# regression in that invariant fails safely (409) instead of returning an
# unbounded result.
WORKSPACE_UPDATE_PROPOSAL_DECISION_CHAT_SAFETY_LIMIT = 2000


class WorkspaceUpdateProposalDecisionChatOverflowError(Exception):
    """Raised when a Chat's durable decision history exceeds
    WORKSPACE_UPDATE_PROPOSAL_DECISION_CHAT_SAFETY_LIMIT and therefore
    cannot be returned as a complete result. Mirrors the existing
    CodexAcpSessionConflictError/CodexAcpSessionNotFoundError pattern:
    a narrow, typed store exception mapped to a specific HTTPException
    status by the calling endpoint (main.py), never returned as a
    partial list.
    """

    def __init__(self, chat_id: UUID) -> None:
        self.chat_id = chat_id
        super().__init__(f"Chat {chat_id} decision history exceeds the safety limit.")


class WorkspaceUpdateProposalDecisionStore:
    """Durable history for Workspace Update Proposal decisions -- both
    approved (applied) and rejected (never applied). See
    docs/decisions/workspace-update-proposal-decision-episode-completion-phase1-adr.md.
    """

    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS workspace_update_proposal_decisions (
                    decision_id uuid PRIMARY KEY,
                    project_id text NOT NULL,
                    workspace_id text NOT NULL,
                    proposal_type text NOT NULL CHECK (
                        proposal_type IN (
                            'lifecycle_field_update',
                            'milestone_status_update',
                            'artifact_milestone_link'
                        )
                    ),
                    target_type text NOT NULL CHECK (
                        target_type IN (
                            'lifecycle_field',
                            'milestone',
                            'artifact_milestone_link'
                        )
                    ),
                    target_id text NULL,
                    target_field text NULL,
                    artifact_id text NULL,
                    previous_value jsonb NULL,
                    applied_value jsonb NULL,
                    reason text NOT NULL,
                    chat_id uuid NOT NULL,
                    message_id uuid NOT NULL,
                    agent_id text NOT NULL,
                    decided_at timestamptz NOT NULL,
                    UNIQUE (chat_id, message_id)
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS workspace_update_proposal_decisions_workspace_decided_idx
                ON workspace_update_proposal_decisions (
                    project_id,
                    workspace_id,
                    decided_at DESC,
                    decision_id DESC
                )
                """
            )
            # Decision Episode Completion Phase 1
            # (docs/decisions/workspace-update-proposal-decision-episode-completion-phase1-adr.md
            # SS8.1): additive, NOT NULL DEFAULT 'approved' -- every
            # pre-existing row was, in fact, an approval (the table has
            # never had a writer other than the approve flows), so the
            # column default backfills existing rows correctly as part of
            # this same ALTER TABLE, with no separate UPDATE statement.
            await connection.execute(
                """
                ALTER TABLE workspace_update_proposal_decisions
                ADD COLUMN IF NOT EXISTS decision text NOT NULL DEFAULT 'approved'
                """
            )
            # PostgreSQL has no `ADD CONSTRAINT IF NOT EXISTS` form and this
            # store's initialize() runs on every backend startup -- an
            # unguarded `ALTER TABLE ... ADD CONSTRAINT` would fail with a
            # duplicate-object error on the second application. Guarding on
            # pg_constraint keeps this idempotent, mirroring the
            # `chat_runs_outcome_check` precedent (chat_store.py).
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'workspace_update_proposal_decisions_decision_check'
                    ) THEN
                        ALTER TABLE workspace_update_proposal_decisions
                        ADD CONSTRAINT workspace_update_proposal_decisions_decision_check
                        CHECK (decision IN ('approved', 'rejected'));
                    END IF;
                END
                $$;
                """
            )

    async def create_or_get(
        self,
        *,
        project_id: str,
        workspace_id: str,
        proposal_type: str,
        target_type: str,
        target_id: str | None,
        target_field: str | None,
        artifact_id: str | None,
        previous_value: object,
        applied_value: object,
        reason: str,
        chat_id: UUID,
        message_id: UUID,
        agent_id: str,
        decision: str,
    ) -> tuple[WorkspaceUpdateProposalDecisionRecord, bool]:
        """Insert once, or return the winner of a concurrent retry.

        The uniqueness constraint is the authority. `ON CONFLICT` closes
        the check-then-insert race; after a conflicting transaction
        commits, the following statement reads its durable row. There is
        no `DO UPDATE` clause and no update method on this store -- a
        decision, once committed, is immutable
        (docs/decisions/workspace-update-proposal-decision-episode-completion-phase1-adr.md
        SS10): a conflicting call, regardless of the `decision` value it
        attempted to record, always receives back the first-committed
        row unchanged.
        """
        decision_id = uuid4()
        decided_at = datetime.now(UTC)
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    INSERT INTO workspace_update_proposal_decisions (
                        decision_id, project_id, workspace_id, proposal_type,
                        target_type, target_id, target_field, artifact_id,
                        previous_value, applied_value, reason, chat_id,
                        message_id, agent_id, decided_at, decision
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (chat_id, message_id) DO NOTHING
                    RETURNING decision_id, project_id, workspace_id,
                              proposal_type, target_type, target_id,
                              target_field, artifact_id, previous_value,
                              applied_value, reason, chat_id, message_id,
                              agent_id, decided_at, decision
                    """,
                    (
                        decision_id,
                        project_id,
                        workspace_id,
                        proposal_type,
                        target_type,
                        target_id,
                        target_field,
                        artifact_id,
                        Jsonb(previous_value),
                        Jsonb(applied_value),
                        reason,
                        chat_id,
                        message_id,
                        agent_id,
                        decided_at,
                        decision,
                    ),
                )
                row = await cursor.fetchone()
                if row is not None:
                    return _record_from_row(row), True

                await cursor.execute(
                    """
                    SELECT decision_id, project_id, workspace_id,
                           proposal_type, target_type, target_id,
                           target_field, artifact_id, previous_value,
                           applied_value, reason, chat_id, message_id,
                           agent_id, decided_at, decision
                    FROM workspace_update_proposal_decisions
                    WHERE chat_id = %s AND message_id = %s
                    """,
                    (chat_id, message_id),
                )
                existing = await cursor.fetchone()
                if existing is None:
                    raise RuntimeError("Failed to resolve idempotent proposal decision.")
                return _record_from_row(existing), False

    async def get_by_message(
        self,
        *,
        chat_id: UUID,
        message_id: UUID,
    ) -> WorkspaceUpdateProposalDecisionRecord | None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT decision_id, project_id, workspace_id,
                           proposal_type, target_type, target_id,
                           target_field, artifact_id, previous_value,
                           applied_value, reason, chat_id, message_id,
                           agent_id, decided_at, decision
                    FROM workspace_update_proposal_decisions
                    WHERE chat_id = %s AND message_id = %s
                    """,
                    (chat_id, message_id),
                )
                row = await cursor.fetchone()
        return None if row is None else _record_from_row(row)

    async def list_decisions(
        self,
        *,
        project_id: str,
        workspace_id: str,
        chat_id: UUID | None = None,
        limit: int,
    ) -> list[WorkspaceUpdateProposalDecisionRecord]:
        """Durable Decision Hydration Phase 1 (ADR SS8): `chat_id` is
        additive and optional. `chat_id is None` preserves the existing
        Workspace-wide, `limit`-bounded path byte-for-byte. When `chat_id`
        is supplied, `limit` has no truncating effect -- the only
        effective bound is the defensive
        WORKSPACE_UPDATE_PROPOSAL_DECISION_CHAT_SAFETY_LIMIT ceiling
        (queried as ceiling + 1 to detect overflow without ever returning
        a partial list; see WorkspaceUpdateProposalDecisionChatOverflowError).
        """
        if chat_id is not None:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        SELECT decision_id, project_id, workspace_id,
                               proposal_type, target_type, target_id,
                               target_field, artifact_id, previous_value,
                               applied_value, reason, chat_id, message_id,
                               agent_id, decided_at, decision
                        FROM workspace_update_proposal_decisions
                        WHERE project_id = %s AND workspace_id = %s AND chat_id = %s
                        ORDER BY decided_at DESC, decision_id DESC
                        LIMIT %s
                        """,
                        (
                            project_id,
                            workspace_id,
                            chat_id,
                            WORKSPACE_UPDATE_PROPOSAL_DECISION_CHAT_SAFETY_LIMIT + 1,
                        ),
                    )
                    rows = await cursor.fetchall()
            if len(rows) > WORKSPACE_UPDATE_PROPOSAL_DECISION_CHAT_SAFETY_LIMIT:
                raise WorkspaceUpdateProposalDecisionChatOverflowError(chat_id)
            return [_record_from_row(row) for row in rows]

        bounded_limit = max(1, min(limit, WORKSPACE_UPDATE_PROPOSAL_DECISION_HISTORY_MAX_LIMIT))
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT decision_id, project_id, workspace_id,
                           proposal_type, target_type, target_id,
                           target_field, artifact_id, previous_value,
                           applied_value, reason, chat_id, message_id,
                           agent_id, decided_at, decision
                    FROM workspace_update_proposal_decisions
                    WHERE project_id = %s AND workspace_id = %s
                    ORDER BY decided_at DESC, decision_id DESC
                    LIMIT %s
                    """,
                    (project_id, workspace_id, bounded_limit),
                )
                rows = await cursor.fetchall()
        return [_record_from_row(row) for row in rows]

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


def _record_from_row(row: dict) -> WorkspaceUpdateProposalDecisionRecord:
    return WorkspaceUpdateProposalDecisionRecord(
        decision_id=str(row["decision_id"]),
        project_id=row["project_id"],
        workspace_id=row["workspace_id"],
        proposal_type=row["proposal_type"],
        target_type=row["target_type"],
        target_id=row["target_id"],
        target_field=row["target_field"],
        artifact_id=row["artifact_id"],
        previous_value=row["previous_value"],
        applied_value=row["applied_value"],
        reason=row["reason"],
        chat_id=str(row["chat_id"]),
        message_id=str(row["message_id"]),
        agent_id=row["agent_id"],
        decided_at=row["decided_at"].isoformat(),
        decision=row["decision"],
    )


workspace_update_proposal_decision_store = StoreHandle(WorkspaceUpdateProposalDecisionStore)
