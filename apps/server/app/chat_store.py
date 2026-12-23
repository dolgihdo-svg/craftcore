import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .adr_review_evidence import AdrReviewEvidence, ReviewRunAuthority, evidence_is_well_formed
from .models import ArtifactReference, AttachmentMetadata, ChatRunHistoryRecord, ToolInvocationReference
from .run_completion import (
    ALL_TERMINAL_REASONS,
    COMPLETION_CONTRACT_VERSION,
    NOTIFICATION_FAILED,
    NOTIFICATION_INITIATING,
    NOTIFICATION_PENDING,
    NOTIFICATION_SENT,
    NOTIFICATION_STATES,
    NOTIFICATION_UNKNOWN,
    NOTIFICATION_DETAIL_INTERRUPTED_BY_RESTART,
    TERMINAL_REASONS_COMPLETED,
    TERMINAL_REASONS_FAILURE,
    TERMINAL_REASONS_SUCCESS,
    failure_reason_mirror,
    project_run_result,
    terminal_reason_for_failure,
    terminal_status_for_reason,
)
from .plan_rejection import (
    PLAN_REJECTED_MESSAGE,
    PLAN_REJECTED_MESSAGE_WITH_EXECUTING,
    is_plan_peo,
    plan_peo_pairs_sql_condition,
)
from .run_admission_gate import RunAdmissionClosedError, check_run_admission
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config


# Execution History Foundation Phase 1E: mirrors the existing
# GIT_EXECUTION_HISTORY_MAX_LIMIT/POSTGRES_EXECUTION_HISTORY_MAX_LIMIT/
# WORDPRESS_EXECUTION_HISTORY_MAX_LIMIT convention -- bounded, not
# configurable, same ceiling as the other Execution History phases.
CHAT_RUN_HISTORY_MAX_LIMIT = 100
# Diagnostics and Execution Event Persistence Foundation Phase 1
# (docs/decisions/diagnostics-execution-event-persistence-foundation-
# phase1-adr.md section 4.3): a fixed, truthful error message --
# reconcile_interrupted_chat_runs() never fabricates what the agent was
# doing, only that the backend restarted before the run could finish.
CHAT_RUN_RECONCILIATION_ERROR_MESSAGE = "Chat run did not complete before the backend restarted."


class ModelSelectionRejected(Exception):
    """Managed Chat Agent Model + Reasoning Selection ADR
    (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    section 26, Case P): raised by create_chat_run() when the supplied
    `validate_selection` callback rejects the Chat's current next-Run
    selection. Raised INSIDE the Run-start transaction, before the
    `chat_runs` INSERT, so the whole transaction rolls back -- no durable
    Run is ever created, no requested_*/invoked_*/provider_confirmed_*
    evidence exists anywhere. The caller (main.py) catches this and
    returns an explicit, structured rejection to the client.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ChatModelSelectionMutationResult:
    """Returned by ChatStore.set_chat_model_selection() (ADR section 9.1.A,
    section 24). `status`:
      - "ok" -- the mutation committed; `selected_model`/
        `selected_reasoning_effort` carry the FINAL persisted pair, which
        may differ from what the caller requested only through section
        24's own atomic-clear/incompatible-effort-reset rules -- never
        through any other silent substitution.
      - "chat_not_found" -- no such Chat.
      - "active_run" -- rejected: this Chat has an active Run (section 9);
        no column was written.
      - "rejected" -- rejected by catalog/state-shape validation (section
        20); `reason` explains why; no column was written.
    """

    status: str
    selected_model: str | None = None
    selected_reasoning_effort: str | None = None
    reason: str | None = None
    # ADR section 24: true only when the effort persisted above was
    # automatically cleared/reset by the backend rather than exactly what
    # the caller asked for -- surfaced honestly to the caller (section 24:
    # "visible to the caller in the mutation's response").
    reset_effort: bool = False


# Execution Continuity Foundation Amendment 1 SS15.6: the fixed, provider-
# neutral, display-only marker written by reset_chat_native_context(). It
# describes a continuation boundary, never a physical clearing of any
# provider's session history, and is never an authority for the boundary
# (the epoch is) nor prompt input.
CHAT_CONTEXT_RESET_MARKER_TEXT = (
    "Context boundary set: Runs started from this point begin a new native session "
    "instead of resuming earlier ones. Earlier messages, Runs, Artifacts and project data "
    "are unchanged. Providers without native session continuation are not affected."
)


@dataclass(frozen=True)
class ChatContextResetResult:
    """Returned by ChatStore.reset_chat_native_context() (Amendment 1
    SS15.5). `status`: "ok" (epoch incremented and marker written; `epoch`
    is the new value and `message_id` the marker), "chat_not_found", or
    "active_run" (a queued/running/waiting_for_human_approval Run exists;
    nothing was written)."""

    status: str
    epoch: int | None = None
    message_id: UUID | None = None


@dataclass(frozen=True)
class ModelSelectionResolution:
    """What a mutation-validation callback passed to
    set_chat_model_selection() returns for one proposed (model, effort)
    change (ADR section 20, section 24). `ok=False` rejects the whole
    mutation (Case-P-style, section 26) with no column written.
    `resolved_reasoning_effort` carries the FINAL effort value to persist
    -- equal to the caller's requested value unless section 24's
    atomic-clear (switching to Provider Default) or incompatible-effort
    -reset (model changed, old effort unsupported by the new model) rule
    applies, in which case it is `None` and `reset_effort` is `True` so
    the caller can surface that automatic reset honestly.
    """

    ok: bool
    reason: str | None = None
    resolved_reasoning_effort: str | None = None
    reset_effort: bool = False


class _ApprovalBoundaryPublicationLost(Exception):
    """PEO Enforcement Foundation SS5.4a: raised inside
    publish_approval_boundary()'s transaction when the guarded
    `running -> waiting_for_human_approval` UPDATE matches no row (the run
    raced to a terminal state). Forces the whole transaction to roll back
    so no assistant message, no PEO row, and no boundary pointer persist;
    caught by the method, which then returns None.
    """


class _ApprovalBoundaryPublicationFaultInjected(_ApprovalBoundaryPublicationLost):
    """PEO Enforcement Foundation SS14 N (Blocker 3): raised by a test-only
    seam inside publish_approval_boundary()'s transaction, AFTER the PEO
    row INSERTs but BEFORE the final `chat_runs` publication UPDATE, to
    prove the whole transaction rolls back -- no assistant message, no
    PEO, no boundary pointer, run not `waiting_for_human_approval`.
    Subclasses `_ApprovalBoundaryPublicationLost` so the method's existing
    catch treats it identically (return None after rollback).
    """


class _FinalizationLost(Exception):
    """Run Completion Contract ADR SS10.2: raised inside
    finalize_chat_run()'s transaction when the guard (`status IN (<allowed
    sources>) AND terminal_reason IS NULL`) does not hold -- some other
    terminal path already won. Forces the whole transaction (including the
    assistant message INSERT) to roll back; caught by the method, which then
    returns None ("lost the race").
    """


@dataclass(frozen=True)
class FinalizerMessage:
    """The assistant message a terminal transition writes in the SAME
    transaction as the terminal state (Run Completion Contract ADR SS10.2).
    `artifacts` already include the canonical final report reference for a
    success settlement."""

    message_id: UUID
    chat_id: UUID
    content: str
    actionable: bool = False
    artifacts: list[ArtifactReference] = field(default_factory=list)
    tool_invocations: list[ToolInvocationReference] = field(default_factory=list)


@dataclass(frozen=True)
class StoredChat:
    id: UUID
    title: str
    selected_agent: str = "codex"
    title_manually_edited: bool = False
    title_auto_generated: bool = False
    # Chat Workspace Attribution Foundation Phase 1: nullable, not a bug --
    # a chat created before this phase has no recorded owner and stays that
    # way permanently (see chat-workspace-attribution-foundation-phase1-adr.md
    # section 6). Never backfilled, never guessed.
    project_id: str | None = None
    workspace_id: str | None = None
    # Managed Chat Agent Model + Reasoning Selection ADR section 7:
    # None/None means Provider Default -- never a concrete model identity.
    selected_model: str | None = None
    selected_reasoning_effort: str | None = None


@dataclass(frozen=True)
class ChatSummaryRecord:
    id: UUID
    title: str
    created_at: datetime
    updated_at: datetime
    selected_agent: str
    title_manually_edited: bool
    title_auto_generated: bool
    project_id: str | None = None
    workspace_id: str | None = None
    selected_model: str | None = None
    selected_reasoning_effort: str | None = None


@dataclass(frozen=True)
class StoredMessageRecord:
    id: UUID
    role: str
    content: str
    created_at: datetime
    attachments: list[AttachmentMetadata]
    actionable: bool = False
    artifacts: list[ArtifactReference] = field(default_factory=list)
    tool_invocations: list[ToolInvocationReference] = field(default_factory=list)


@dataclass(frozen=True)
class ExecuteStepAllocationResult:
    """Managed-Machine Governance and Device Connections
    (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
    Revision 9, SS5.8a.2.3: the outcome of one concurrency-safe Run-scoped
    `execute_step` identity allocation.

      - "allocated"       -- a NEW logical step: the Run-scoped sequence was
                             incremented exactly once, `operation_id` was
                             derived from the active Plan PEO identity + that
                             value, a `device_operations` row was created
                             with immutable source provenance, and the
                             Run-scoped frontier now points at it. All in one
                             atomic transaction.
      - "reused"          -- this exact source declaration
                             `(source_run_id, source_assistant_message_id,
                             source_declaration_index)` is already bound to a
                             persisted row (retry / crash-replay / concurrent
                             duplicate first-processing): its existing
                             `operation_id` is returned, the sequence was NOT
                             incremented, no second row, the frontier was NOT
                             replaced.
      - "frontier_blocked" -- the Run-scoped `execute_step` frontier is
                             durable-nonterminal (I5): rejected fail-closed,
                             NO sequence increment, NO row, NO Device frame.
      - "no_chat_run"     -- the Chat Run row does not exist (fail closed).
      - "run_not_running" -- Plan Reject Terminalization ADR SS9.5 A2(b)/(c):
                             the Run is not in `running` (queued, waiting or
                             terminal): rejected BEFORE "reused" resolution
                             and before any write -- no sequence increment, no
                             row, no frontier, and no `operation_id` returned.
    """

    status: str
    operation_id: str | None = None
    frontier_operation_id: str | None = None


# Revision 9, SS5.8a.3 / SS5.8a.4: a `device_operations` `execute_step` row
# is a blocking frontier while its state is any of these; `completed` /
# `unknown_outcome` are terminal (and `unknown_outcome` is never auto
# -retried -- SS5.8a.7).
_EXECUTE_STEP_NONTERMINAL_STATES = ("pending", "sent", "accepted", "executing")


@dataclass(frozen=True)
class ChatRunRecord:
    id: UUID
    request_id: str
    chat_id: UUID
    execution_mode: str
    status: str
    assistant_message_id: UUID | None
    error: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    executor_started_at: datetime | None = None
    executor_completed_at: datetime | None = None
    executor_duration_ms: int | None = None
    executor_timeout_seconds: int | None = None
    executor_timed_out: bool | None = None
    # Chat Run Cancellation Foundation Phase 1 (state model only): mirrors
    # executor_timed_out's own shape -- chat_runs.status stays within the
    # existing queued/running/completed/failed set; this diagnostic flag is
    # what distinguishes a user-cancelled run from any other failure. Not
    # yet written by any code path -- there is no cancellation trigger yet.
    executor_cancelled: bool | None = None
    executor_exit_code: int | None = None
    executor_error: str | None = None
    stdout_tail: str | None = None
    stderr_tail: str | None = None
    git_status_before: str | None = None
    git_diff_stat_before: str | None = None
    git_changed_files_before: list[str] | None = None
    git_status_after: str | None = None
    git_diff_stat_after: str | None = None
    git_changed_files_after: list[str] | None = None
    working_tree_changed: bool | None = None
    changed_after_failure: bool | None = None
    # Chat Run Executor Failure Lifecycle Consistency Foundation Phase 1:
    # narrow projection of the EventBus failure reason -- see the
    # ADD COLUMN comment in initialize() for the exact contract.
    failure_reason: str | None = None
    # Chat Run Outcome Foundation Phase 1: nullable, Codex-only project
    # Outcome self-report. Never null-coalesced away -- absence (None) is
    # the honest representation for every non-Codex agent, every
    # non-completed run, and every row predating this phase.
    outcome: str | None = None
    outcome_summary: str | None = None
    # Diagnostics and Execution Event Persistence Foundation Phase 1
    # (docs/decisions/diagnostics-execution-event-persistence-foundation-
    # phase1-adr.md section 4.3): internal store-layer field only -- not
    # exposed on ChatRunHistoryRecord or any API response in this phase
    # (see that ADR's section 4.7/5, "no frontend change"). Set true only
    # by reconcile_interrupted_chat_runs() below.
    executor_interrupted_by_restart: bool | None = None
    # Execution Continuity Foundation Phase 1
    # (docs/decisions/execution-continuity-foundation-adr.md SS4.2/SS7):
    # additive, nullable continuity metadata on the existing Chat Run
    # record. None is the honest representation for every row predating
    # this phase and for every run no runner has captured continuity data
    # for yet -- no runner writes these fields in this phase.
    native_session_id: str | None = None
    native_session_provider: str | None = None
    continuation_of_run_id: UUID | None = None
    native_session_workspace_path: str | None = None
    # Role Execution Foundation (docs/decisions/
    # role-execution-foundation-adr.md SS3.7): additive, nullable
    # provenance. `governance_provenance_version` is set if and only if
    # this ADR's governance-resolution mechanism actually ran for this
    # Run -- never for a historical Run, and never backfilled. Its
    # presence (not the value of the other three fields) distinguishes a
    # Run whose governance identity is known (captured, even as
    # explicitly "no role") from one whose governance identity is unknown
    # (this mechanism never ran for it at all).
    governance_provenance_version: int | None = None
    effective_role: str | None = None
    effective_role_contract_hash: str | None = None
    effective_agents_md_hash: str | None = None
    # PEO Enforcement Foundation (docs/decisions/
    # peo-enforcement-foundation-adr.md SS5.3): load-bearing, not derived.
    # The assistant messages.id of the provider turn whose declared PEO(s)
    # form the *current* approval boundary. Written only by the atomic
    # boundary-publication transaction (SS5.4a), in the same transaction
    # that inserts the boundary's PEO rows and sets
    # status = 'waiting_for_human_approval'. NULL means this run never
    # entered the PEO pause/resume lifecycle; a terminal run keeps its
    # last boundary pointer as a historical value.
    current_approval_boundary_message_id: UUID | None = None
    # Managed-Machine Governance and Device Connections
    # (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
    # SS5.20/SS5.21b/SS5.34: additive, nullable, immutable Run provenance.
    # `managed_machine_policy_hash` is set if and only if this Run entered
    # explicit managed-machine execution context (the SS5.21a trigger fired
    # -- a managed-machine working role, or a resolved Run-scoped
    # destination). `managed_machine_destination_kind`/`_id` mirror the
    # resolved SS5.21b destination ("device"/"server_target" + concrete id),
    # or stay NULL when the trigger fired via a working role alone. All
    # three MUST participate in every provider-native continuation
    # comparison (SS5.20a -- all three layers) and in PEO resume
    # revalidation (SS9.9). NULL on every historical row and every ordinary
    # Run, permanently.
    managed_machine_policy_hash: str | None = None
    managed_machine_destination_kind: str | None = None
    managed_machine_destination_id: str | None = None
    # Managed-Machine Governance and Device Connections
    # (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
    # Increment 6 (ADR SS13 item 6), SS5.22/SS5.27/SS5.34: the pointer to
    # this Run's ACTIVE approved managed-machine plan. Unlike the three
    # immutable-provenance columns above, this pair is deliberately MUTABLE
    # Run state -- set by the trivial backend step a `device_ops/propose_plan`
    # PEO's Approve performs (SS5.22), and re-pointed by an approved
    # `device_ops/revise_plan` to supersede the prior revision (SS5.27).
    # NULL means "this Run has no active approved plan" -- the fail-closed
    # default for every ordinary Run and for a managed-machine Run whose
    # plan has only been proposed or was rejected. `active_..._operation_id`
    # is the `operation_id` of the plan PEO currently in authority;
    # `active_..._revision` is that plan's `plan_revision`.
    active_managed_machine_plan_operation_id: UUID | None = None
    active_managed_machine_plan_revision: int | None = None
    # Managed-Machine Governance and Device Connections
    # (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
    # Revision 9, SS5.8a.2.3: Run-scoped durable state for the `execute_step`
    # durable-identity model. `..._sequence` is a monotonically increasing
    # per-Run counter (the next ordinal is allocated from it, NULL == 0);
    # `..._frontier_operation_id` is the most recently allocated Run-scoped
    # `execute_step` frontier (I5 -- a new step is blocked while it is
    # durable-nonterminal, across Plan revisions). NULL on every historical
    # row and every Run with no `execute_step` yet.
    managed_machine_execute_step_sequence: int | None = None
    managed_machine_execute_step_frontier_operation_id: UUID | None = None
    # Governed Server Target Execution Foundation
    # (docs/decisions/governed-server-target-execution-foundation-adr.md §6.6):
    # the exact sibling of the two Device columns above, for the
    # `server_ops` execute_step / put_file durable-identity model. The
    # Run-scoped sequence grows across Plan revisions and is never reset;
    # the frontier is the most recently allocated Run-scoped server-step
    # (a new step is blocked while it is durable-nonterminal). NULL on every
    # historical row and every Run with no server_ops step yet.
    managed_machine_server_step_sequence: int | None = None
    managed_machine_server_step_frontier_operation_id: UUID | None = None
    # Agent Tool Continuation Lifecycle
    # (docs/decisions/agent-tool-continuation-lifecycle-adr.md SS5.9 /
    # SS5.13a): additive, nullable/defaulted continuation-loop state.
    # NULL / 0 / false on every historical row and every run that never
    # entered the tool-continuation loop, permanently.
    current_tool_continuation_message_id: UUID | None = None
    tool_continuation_resume_dispatched: bool = False
    tool_continuation_turns_used: int = 0
    tool_continuation_forced_final_used: bool = False
    device_verification_required_generation: int = 0
    device_verification_satisfied_generation: int = 0
    device_verification_outcome: str | None = None
    # Role Completion Reporting Epilogue
    # (docs/decisions/role-completion-reporting-epilogue-adr.md SS6.11.1),
    # NARROWED by the Run Completion Contract ADR (SS8.5): the durable state
    # machine of the Completion Declaration Turn ONLY -- never a criterion of
    # success (`terminal_reason` is the authority). For a contract-2 Run:
    # NULL = no declaration turn was used; `ready`/`claimed` = non-terminal
    # CAS markers; `satisfied` = the turn obtained the declarations;
    # `incomplete` = it did not (the Run failed). `not_required` and
    # `unknown_outcome` are never written for a contract-2 Run (the turn has
    # no external effect); they remain the historical vocabulary of
    # pre-contract rows, which keep their historical meaning (SS21).
    completion_epilogue_state: str | None = None
    # SS6.11.1: machine-formed, non-agent-authored, length-bounded reason
    # for the current completion_epilogue_state -- degrades the same way
    # outcome_summary already does (never fails the write, never raises).
    completion_epilogue_detail: str | None = None
    # SS6.11.1: OPTIONAL diagnostic-only timestamp of the successful
    # `ready -> claimed` CAS transition. Never read by any normative rule.
    completion_epilogue_claimed_at: datetime | None = None
    # Managed Chat Agent Model + Reasoning Selection ADR
    # (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    # section 8): the three-level Run evidence model. See the ADD COLUMN
    # comment in initialize() for the exact write-once contract of each.
    requested_model: str | None = None
    requested_reasoning_effort: str | None = None
    invoked_model: str | None = None
    invoked_reasoning_effort: str | None = None
    provider_confirmed_model: str | None = None
    provider_confirmed_reasoning_effort: str | None = None
    # Session-Scoped Stable Instruction Delivery ADR SS5.4: the Run's
    # established SIS identity beyond the governance columns above --
    # additive, nullable, written once at Run start and immutable.
    # `instruction_delivery_mode` NULL means a historical (or non-Claude)
    # Run, which is treated as `conversation_legacy`; the other three are
    # set only for a `native_system` Run.
    instruction_delivery_mode: str | None = None
    execution_contract_hash: str | None = None
    instruction_renderer_version: int | None = None
    stable_instruction_set_hash: str | None = None
    # Chat Console ADR (docs/decisions/chat-console-unified-governed-
    # execution-adr.md SS7 item 3, SS17.6): the Run's immutable execution
    # path, `headless` | `native_console`, written once at Run start.
    # NULL means a historical (or non-Claude) Run, which is `headless`.
    execution_path: str | None = None
    # Execution Continuity Foundation Amendment 1 (docs/decisions/
    # execution-continuity-foundation-adr.md SS15.3): the Chat's context
    # epoch at Run creation, written once inside the Run-creation
    # transaction and immutable afterwards. NULL (historical) means epoch 0.
    native_context_epoch: int | None = None
    # Run Completion Contract ADR (docs/decisions/run-completion-contract-
    # adr.md) SS8/SS11/SS14/SS21: additive, nullable. `completion_contract_
    # version` is NULL on every historical row, permanently; the rest are
    # NULL on every row the contract has not (yet) reached.
    #   terminal_reason -- the single authoritative typed reason of a
    #     terminal Run (write-once, same UPDATE as `status`);
    #   final_report_artifact_id -- the canonical final Run report (an
    #     Artifact id; canonical status is decided HERE, SS11.1);
    #   completion_notification_* -- the durable backend-owned notification
    #     intent / initiation / result (SS14.3).
    completion_contract_version: int | None = None
    terminal_reason: str | None = None
    final_report_artifact_id: str | None = None
    completion_notification_state: str | None = None
    completion_notification_attempts: int = 0
    completion_notification_detail: str | None = None
    completion_notification_updated_at: datetime | None = None


# Outcomes of ChatStore.set_chat_run_instruction_identity().
IDENTITY_ESTABLISHED = "established"
IDENTITY_UNCHANGED = "unchanged"
IDENTITY_CONFLICT = "conflict"
IDENTITY_RUN_MISSING = "run_missing"


def _sql_in_list(values: tuple[str, ...]) -> str:
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


# Plan Reject Terminalization ADR SS9.5 A1/A2: the single status predicates.
# A Plan pointer may be created/replaced only while the Run is `waiting`;
# within-approved-plan execution may be authorized only while it is `running`.
PLAN_ACTIVATION_RUN_STATUS = "waiting_for_human_approval"
WITHIN_PLAN_EXECUTION_RUN_STATUS = "running"


def run_may_authorize_within_plan_execution(status: str | None) -> bool:
    """The ONE predicate (A2(c)) used by the normal allocation path, the
    `UniqueViolation` fallback and the dispatcher's reuse admission."""
    return status == WITHIN_PLAN_EXECUTION_RUN_STATUS


# The two constraints whose vocabulary `plan_rejected` extends (Plan Reject
# Terminalization ADR SS8.3); both need the guarded DROP/ADD migration.
_CONSTRAINTS_EXTENDED_WITH_PLAN_REJECTED = frozenset(
    {"chat_runs_terminal_reason_check", "chat_runs_cc_status_reason_match"}
)


def _completion_contract_constraints() -> list[tuple[str, str]]:
    """Run Completion Contract ADR SS8.6 (+ the vocabulary checks): the
    named CHECK constraints, as (name, boolean SQL expression). Values come
    from `run_completion`, the one definition of the vocabularies."""
    guard = "completion_contract_version IS NULL OR "
    return [
        (
            "chat_runs_terminal_reason_check",
            f"terminal_reason IS NULL OR terminal_reason IN ({_sql_in_list(ALL_TERMINAL_REASONS)})",
        ),
        (
            "chat_runs_completion_notification_state_check",
            "completion_notification_state IS NULL OR completion_notification_state IN "
            f"({_sql_in_list(NOTIFICATION_STATES)})",
        ),
        (
            "chat_runs_cc_terminal_reason_required",
            f"{guard}status NOT IN ('completed', 'failed') OR terminal_reason IS NOT NULL",
        ),
        (
            "chat_runs_cc_status_reason_match",
            f"{guard}terminal_reason IS NULL OR "
            f"(status = 'completed' AND terminal_reason IN ({_sql_in_list(TERMINAL_REASONS_COMPLETED)})) OR "
            f"(status = 'failed' AND terminal_reason IN ({_sql_in_list(TERMINAL_REASONS_FAILURE)}))",
        ),
        (
            "chat_runs_cc_report_requires_success",
            f"{guard}final_report_artifact_id IS NULL OR "
            f"(status = 'completed' AND terminal_reason IN ({_sql_in_list(TERMINAL_REASONS_SUCCESS)}))",
        ),
        (
            "chat_runs_cc_notification_requires_report",
            f"{guard}completion_notification_state IS NULL OR final_report_artifact_id IS NOT NULL",
        ),
    ]


PLAN_REJECT_TERMINALIZED = "terminalized"
PLAN_REJECT_NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class PlanRejectResult:
    """Outcome of ChatStore.reject_plan_and_terminalize(): `terminalized`
    (the atomic transaction committed; `run` is the terminal record) or
    `not_applicable` (nothing was mutated; the caller continues on the
    pre-existing Reject path, which also owns duplicate/conflict handling)."""

    kind: str
    run: "ChatRunRecord | None" = None
    boundary_message_id: UUID | None = None
    had_executing_sibling: bool = False


class _PlanRejectRollback(Exception):
    """Internal: abort (roll back) the Plan Reject transaction."""


class ChatStore:
    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS chats (
                    id uuid PRIMARY KEY,
                    title text NOT NULL,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id uuid PRIMARY KEY,
                    chat_id uuid NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    role text NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
                    content text NOT NULL,
                    created_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS messages_chat_id_created_at_idx
                ON messages (chat_id, created_at)
                """
            )
            await connection.execute(
                """
                ALTER TABLE messages
                ADD COLUMN IF NOT EXISTS attachments jsonb NOT NULL DEFAULT '[]'::jsonb
                """
            )
            await connection.execute(
                """
                ALTER TABLE messages
                ADD COLUMN IF NOT EXISTS actionable boolean NOT NULL DEFAULT false
                """
            )
            await connection.execute(
                """
                ALTER TABLE messages
                ADD COLUMN IF NOT EXISTS artifacts jsonb NOT NULL DEFAULT '[]'::jsonb
                """
            )
            # Agent Tool Invocation Foundation (docs/decisions/
            # agent-tool-invocation-foundation-adr.md SS6): the same
            # additive, self-backfilling pattern as `artifacts` above.
            await connection.execute(
                """
                ALTER TABLE messages
                ADD COLUMN IF NOT EXISTS tool_invocations jsonb NOT NULL DEFAULT '[]'::jsonb
                """
            )
            await connection.execute(
                """
                ALTER TABLE chats
                ADD COLUMN IF NOT EXISTS title_manually_edited boolean NOT NULL DEFAULT false
                """
            )
            await connection.execute(
                """
                ALTER TABLE chats
                ADD COLUMN IF NOT EXISTS title_auto_generated boolean NOT NULL DEFAULT false
                """
            )
            await connection.execute(
                """
                ALTER TABLE chats
                ADD COLUMN IF NOT EXISTS selected_agent text NOT NULL DEFAULT 'codex'
                """
            )
            # Chat Workspace Attribution Foundation Phase 1: nullable, not a
            # transitional state -- every chat created before this migration
            # has no recorded owner and stays that way permanently. Only
            # chats created from this point on always carry both. See
            # chat-workspace-attribution-foundation-phase1-adr.md section 6/8.
            await connection.execute(
                """
                ALTER TABLE chats
                ADD COLUMN IF NOT EXISTS project_id text NULL
                """
            )
            await connection.execute(
                """
                ALTER TABLE chats
                ADD COLUMN IF NOT EXISTS workspace_id text NULL
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS chats_project_workspace_idx
                ON chats (project_id, workspace_id)
                """
            )
            # Managed Chat Agent Model + Reasoning Selection ADR
            # (docs/decisions/managed-chat-agent-model-and-reasoning-
            # selection-adr.md section 7, section 27): additive, nullable,
            # mutable-while-idle Chat-level "next-Run selection". NULL/NULL
            # on every existing row (Provider Default, no migration, no
            # backfill) -- the same pattern this table already used when
            # selected_agent/execution_mode were introduced.
            await connection.execute(
                """
                ALTER TABLE chats
                ADD COLUMN IF NOT EXISTS selected_model text NULL
                """
            )
            await connection.execute(
                """
                ALTER TABLE chats
                ADD COLUMN IF NOT EXISTS selected_reasoning_effort text NULL
                """
            )
            # Execution Continuity Foundation Amendment 1 (docs/decisions/
            # execution-continuity-foundation-adr.md SS15.3): the Chat's
            # current native context epoch, bumped only by an explicit
            # Reset Context. Never-reset Chats stay at 0; no backfill.
            await connection.execute(
                """
                ALTER TABLE chats
                ADD COLUMN IF NOT EXISTS native_context_epoch integer NOT NULL DEFAULT 0
                """
            )
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_runs (
                    id uuid PRIMARY KEY,
                    request_id text NOT NULL,
                    chat_id uuid NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    status text NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed')),
                    assistant_message_id uuid NULL REFERENCES messages(id) ON DELETE SET NULL,
                    error text NULL,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    started_at timestamptz NULL,
                    completed_at timestamptz NULL,
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS chat_runs_chat_id_status_idx
                ON chat_runs (chat_id, status)
                """
            )
            for column_name, column_type in (
                ("execution_mode", "text NOT NULL DEFAULT 'Auto'"),
                ("executor_started_at", "timestamptz NULL"),
                ("executor_completed_at", "timestamptz NULL"),
                ("executor_duration_ms", "integer NULL"),
                ("executor_timeout_seconds", "integer NULL"),
                ("executor_timed_out", "boolean NULL"),
                # Chat Run Cancellation Foundation Phase 1 (state model
                # only): additive, nullable, no CHECK constraint change --
                # chat_runs.status keeps its existing
                # queued/running/completed/failed set unchanged.
                ("executor_cancelled", "boolean NULL"),
                ("executor_exit_code", "integer NULL"),
                ("executor_error", "text NULL"),
                ("stdout_tail", "text NULL"),
                ("stderr_tail", "text NULL"),
                ("git_status_before", "text NULL"),
                ("git_diff_stat_before", "text NULL"),
                ("git_changed_files_before", "jsonb NOT NULL DEFAULT '[]'::jsonb"),
                ("git_status_after", "text NULL"),
                ("git_diff_stat_after", "text NULL"),
                ("git_changed_files_after", "jsonb NOT NULL DEFAULT '[]'::jsonb"),
                ("working_tree_changed", "boolean NULL"),
                ("changed_after_failure", "boolean NULL"),
                # Chat Run Executor Failure Lifecycle Consistency Foundation
                # Phase 1 (docs/decisions/chat-run-executor-failure-lifecycle-consistency-foundation-phase1-adr.md,
                # independent-review correction): additive, nullable,
                # narrow projection of the same stable reason string
                # already published on the EventBus "failed" event
                # (chat_execution_timeout.CHAT_RUN_FAILURE_REASON_EXECUTOR_ERROR).
                # Written only for a ChatExecutorReportedError (Path A/B);
                # left NULL for UnsupportedChatAgentError, other outer
                # exceptions, timeout (already identified by
                # executor_timed_out), and cancellation (already identified
                # by executor_cancelled) -- lets the frontend distinguish an
                # ADR executor failure from every other failed run without
                # parsing human-readable text.
                ("failure_reason", "text NULL"),
                # Chat Run Outcome Foundation Phase 1
                # (docs/decisions/chat-run-outcome-foundation-phase1-adr.md
                # SS3.7): additive, nullable, Codex-only for now. `outcome`
                # is a project-meaning self-report, orthogonal to `status`/
                # `executor_timed_out`/`executor_cancelled`, which continue
                # to describe execution mechanics only. The vocabulary is
                # enforced separately below via a guarded CHECK constraint
                # (ADD COLUMN IF NOT EXISTS has no CHECK-constraint
                # equivalent that is itself safe to repeat).
                ("outcome", "text NULL"),
                ("outcome_summary", "text NULL"),
                # Diagnostics and Execution Event Persistence Foundation
                # Phase 1 (docs/decisions/diagnostics-execution-event-
                # persistence-foundation-phase1-adr.md section 4.3):
                # additive, nullable, platform-observed boolean --
                # structurally identical to executor_timed_out/
                # executor_cancelled, deliberately not a failure_reason
                # value (see that ADR's Alternative G for why). Set true
                # only by reconcile_interrupted_chat_runs() below, for a
                # row a backend restart left 'queued'/'running' with no
                # surviving process left to finish it.
                ("executor_interrupted_by_restart", "boolean NULL"),
                # Execution Continuity Foundation Phase 1
                # (docs/decisions/execution-continuity-foundation-adr.md
                # SS4.2/SS8): four additive, nullable columns realizing the
                # accepted "Execution Session" conceptual contract entirely
                # on the existing Chat Run record -- no new table, no new
                # entity. NULL means continuity metadata was never captured
                # for a run, which is the correct, permanent meaning for
                # every row predating this phase and for every agent that
                # does not participate in native continuation. This phase
                # adds persistence only -- no runner captures these values
                # yet and no code path resumes a native session (SS12 Phase
                # 1 is explicitly "no behavior change; every existing row is
                # unaffected").
                ("native_session_id", "text NULL"),
                ("native_session_provider", "text NULL"),
                ("continuation_of_run_id", "uuid NULL REFERENCES chat_runs(id)"),
                ("native_session_workspace_path", "text NULL"),
                # Role Execution Foundation (docs/decisions/
                # role-execution-foundation-adr.md SS3.7/SS9): four
                # additive, nullable columns. NULL on every historical
                # row, permanently -- this ADR's own resolution mechanism
                # never ran for a Run created before it existed, and its
                # actual governance context is genuinely unknowable after
                # the fact, so it is never backfilled or inferred. See
                # governance_provenance_version's own dataclass docstring
                # above for why its presence (not these three fields'
                # values) is the load-bearing distinction.
                ("governance_provenance_version", "integer NULL"),
                ("effective_role", "text NULL"),
                ("effective_role_contract_hash", "text NULL"),
                ("effective_agents_md_hash", "text NULL"),
                # PEO Enforcement Foundation (docs/decisions/
                # peo-enforcement-foundation-adr.md SS5.3): additive,
                # nullable. Load-bearing pointer to the current approval
                # boundary's assistant message id -- see the dataclass
                # field docstring above. Written only by the atomic
                # boundary-publication transaction
                # (publish_approval_boundary() below).
                ("current_approval_boundary_message_id", "uuid NULL"),
                # Managed-Machine Governance and Device Connections
                # (docs/decisions/managed-machine-governance-and-device-
                # connections-adr.md) SS5.20/SS5.21b/SS5.34: three additive,
                # nullable columns for the managed-machine Run provenance
                # this Increment introduces. Immutable for the Run's whole
                # life (same discipline as effective_role_contract_hash);
                # NULL on every historical row and every ordinary Run. The
                # plan-pointer columns (active_managed_machine_plan_*) named
                # by SS5.34 belong to the later device_ops increment and are
                # deliberately NOT added here.
                ("managed_machine_policy_hash", "text NULL"),
                ("managed_machine_destination_kind", "text NULL"),
                ("managed_machine_destination_id", "text NULL"),
                # Managed-Machine Governance and Device Connections
                # (docs/decisions/managed-machine-governance-and-device-
                # connections-adr.md) Increment 6 (ADR SS13 item 6),
                # SS5.22/SS5.27/SS5.34: the two additive, nullable
                # plan-pointer columns. MUTABLE Run state (not immutable
                # provenance): written by an approved propose_plan PEO, and
                # re-pointed by an approved revise_plan. NULL on every
                # historical row, every ordinary Run, and every
                # managed-machine Run with no approved plan yet.
                ("active_managed_machine_plan_operation_id", "uuid NULL"),
                ("active_managed_machine_plan_revision", "integer NULL"),
                # Managed-Machine Governance and Device Connections
                # (docs/decisions/managed-machine-governance-and-device-
                # connections-adr.md) Revision 9, SS5.8a.2.3: the two
                # additive, nullable Run-scoped durable-state fields for the
                # `execute_step` durable-identity model.
                #   managed_machine_execute_step_sequence -- a monotonically
                #     increasing integer counter, scoped PER Chat Run; the
                #     next `execute_step` `plan_step_ordinal` is allocated
                #     from it (NULL treated as 0 -> first value 1). It grows
                #     ACROSS Plan revisions and is never reset. NULL until
                #     the first allocation and forever on every historical /
                #     non-Device Run.
                #   managed_machine_execute_step_frontier_operation_id -- the
                #     `operation_id` of the most recently allocated Run-scoped
                #     `execute_step` frontier (SS5.8a.2 I5), regardless of
                #     which Plan revision allocated it. A new `execute_step`
                #     cannot be allocated while this operation is durable
                #     -nonterminal; changing the active Plan PEO never
                #     bypasses it. NULL until the Run's first `execute_step`.
                # No historical backfill.
                ("managed_machine_execute_step_sequence", "integer NULL"),
                ("managed_machine_execute_step_frontier_operation_id", "uuid NULL"),
                # Governed Server Target Execution Foundation
                # (docs/decisions/governed-server-target-execution-foundation-adr.md
                # §6.6): the sibling Run-scoped durable-state fields for the
                # `server_ops` execute_step / put_file durable-identity
                # model -- guarded-ALTER forward-only, same pattern as the
                # two Device columns above. No historical backfill.
                ("managed_machine_server_step_sequence", "integer NULL"),
                ("managed_machine_server_step_frontier_operation_id", "uuid NULL"),
                # Agent Tool Continuation Lifecycle
                # (docs/decisions/agent-tool-continuation-lifecycle-adr.md
                # SS5.9 / Increment 3): additive, nullable/defaulted. NULL /
                # 0 / false means "this run never used the tool-continuation
                # loop", permanently -- every historical row and every
                # non-continuation run. No new `chat_runs.status` value.
                #   current_tool_continuation_message_id -- the assistant
                #     messages.id of the provider turn whose result-bearing
                #     tool result(s) have NOT yet been consumed by a
                #     subsequent provider turn. Written only by the SS5.9.1
                #     atomic publication transaction; NULL again at a
                #     terminating turn / approval boundary.
                #   tool_continuation_resume_dispatched -- set true together
                #     with the turns_used increment in the SS5.9.2
                #     single-flight resume-claim transaction, BEFORE
                #     create_subprocess_exec; reset false by the next turn's
                #     publication.
                #   tool_continuation_turns_used -- the durable,
                #     restart-surviving count for SS5.5.2 Ceiling A.
                #   tool_continuation_forced_final_used -- guards the one
                #     reserved SS5.5.7 forced-final resume to at-most-once.
                #   device_verification_required_generation /
                #   device_verification_satisfied_generation -- the SS5.13a
                #     monotonic two-cursor generation model. Verification is
                #     OUTSTANDING iff required > satisfied.
                #   device_verification_outcome -- the last recorded
                #     verification outcome (historical); the outstanding
                #     predicate never reads it.
                ("current_tool_continuation_message_id", "uuid NULL"),
                ("tool_continuation_resume_dispatched", "boolean NOT NULL DEFAULT false"),
                ("tool_continuation_turns_used", "integer NOT NULL DEFAULT 0"),
                ("tool_continuation_forced_final_used", "boolean NOT NULL DEFAULT false"),
                ("device_verification_required_generation", "integer NOT NULL DEFAULT 0"),
                ("device_verification_satisfied_generation", "integer NOT NULL DEFAULT 0"),
                ("device_verification_outcome", "text NULL"),
                # Role Completion Reporting Epilogue
                # (docs/decisions/role-completion-reporting-epilogue-adr.md
                # SS6.11.1/SS8 item 2): three additive, nullable columns.
                # `completion_epilogue_state` NULL = "not_started" -- never
                # backfilled for a historical row. `chat_runs.status` and
                # `chat_runs.outcome`/`outcome_summary` are NOT touched by
                # this ADR; see the guarded CHECK constraint added below
                # (same idempotent pattern as `chat_runs_outcome_check`).
                ("completion_epilogue_state", "text NULL"),
                ("completion_epilogue_detail", "text NULL"),
                ("completion_epilogue_claimed_at", "timestamptz NULL"),
                # Managed Chat Agent Model + Reasoning Selection ADR
                # (docs/decisions/managed-chat-agent-model-and-reasoning-
                # selection-adr.md section 8, section 27): six additive,
                # nullable columns realizing the three-level Run evidence
                # model. NULL on every historical row and every row this
                # ADR's mechanism never touched -- never backfilled, never
                # inferred.
                #   requested_model / requested_reasoning_effort -- Level 1,
                #     the immutable snapshot of the Chat's
                #     selected_model/selected_reasoning_effort at the
                #     Run-start linearization point (create_chat_run()
                #     below). Written exactly once, inside that same
                #     transaction; never touched again.
                #   invoked_model / invoked_reasoning_effort -- Level 2,
                #     written by the runner at the process-launch attempt
                #     boundary via record_chat_run_invocation() below,
                #     regardless of launch outcome. One-way NULL -> value.
                #   provider_confirmed_model / provider_confirmed_reasoning_effort
                #     -- Level 3, written only if a runner ever observes a
                #     genuine independent provider confirmation. None of
                #     the four in-scope runners currently populate this in
                #     this stage (no provider exposes such a confirmation
                #     in its own machine-readable output, per Discovery) --
                #     the column exists so a future runner change can
                #     populate it without a further migration, and so
                #     record_chat_run_provider_confirmation() below has
                #     somewhere durable to write.
                ("requested_model", "text NULL"),
                ("requested_reasoning_effort", "text NULL"),
                ("invoked_model", "text NULL"),
                ("invoked_reasoning_effort", "text NULL"),
                ("provider_confirmed_model", "text NULL"),
                ("provider_confirmed_reasoning_effort", "text NULL"),
                # Session-Scoped Stable Instruction Delivery ADR SS5.4/SS14:
                # four additive, nullable columns for the Run's established
                # SIS identity, written once at Run start (never modified).
                # NULL on every historical row, permanently -- a historical
                # Run is treated as `conversation_legacy`.
                ("instruction_delivery_mode", "text NULL"),
                ("execution_contract_hash", "text NULL"),
                ("instruction_renderer_version", "integer NULL"),
                ("stable_instruction_set_hash", "text NULL"),
                # Chat Console ADR SS7 item 3 / SS17.6: the immutable
                # execution path of the Run, written once (`WHERE
                # execution_path IS NULL`). NULL on every historical row,
                # permanently -- read as `headless`.
                ("execution_path", "text NULL"),
                # Execution Continuity Foundation Amendment 1 SS15.3: the
                # epoch stamp. NULL on every historical row = epoch 0.
                ("native_context_epoch", "integer NULL"),
                # Run Completion Contract ADR SS8/SS11/SS14/SS21: additive,
                # nullable/defaulted, forward-only, NO historical backfill
                # (a historical row keeps `completion_contract_version` NULL
                # and its historical semantics, SS21). The vocabularies and
                # cross-column invariants are enforced by the guarded CHECK
                # constraints below.
                ("completion_contract_version", "integer NULL"),
                ("terminal_reason", "text NULL"),
                ("final_report_artifact_id", "text NULL"),
                ("completion_notification_state", "text NULL"),
                ("completion_notification_attempts", "integer NOT NULL DEFAULT 0"),
                ("completion_notification_detail", "text NULL"),
                ("completion_notification_updated_at", "timestamptz NULL"),
            ):
                await connection.execute(
                    f"""
                    ALTER TABLE chat_runs
                    ADD COLUMN IF NOT EXISTS {column_name} {column_type}
                    """
                )
            # Chat Run Outcome Foundation Phase 1 SS3.7: the accepted ADR
            # requires a database CHECK constraint on `outcome`, but
            # PostgreSQL has no `ADD CONSTRAINT IF NOT EXISTS` form and this
            # store's initialize() runs on every backend startup -- an
            # unguarded `ALTER TABLE ... ADD CONSTRAINT` would fail with a
            # duplicate-object error on the second application. Guarding on
            # pg_constraint keeps this idempotent, matching the ADD COLUMN
            # IF NOT EXISTS convention used for every other additive column
            # above.
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint WHERE conname = 'chat_runs_outcome_check'
                    ) THEN
                        ALTER TABLE chat_runs
                        ADD CONSTRAINT chat_runs_outcome_check
                        CHECK (
                            outcome IS NULL OR outcome IN (
                                'resolved',
                                'no_changes_required',
                                'clarification_required',
                                'confirmation_required',
                                'blocked'
                            )
                        );
                    END IF;
                END
                $$;
                """
            )
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint WHERE conname = 'chat_runs_execution_path_check'
                    ) THEN
                        ALTER TABLE chat_runs
                        ADD CONSTRAINT chat_runs_execution_path_check
                        CHECK (execution_path IS NULL OR execution_path IN ('headless', 'native_console'));
                    END IF;
                END
                $$;
                """
            )
            # Role Completion Reporting Epilogue
            # (docs/decisions/role-completion-reporting-epilogue-adr.md
            # SS6.11.1): same idempotent guarded-CHECK-constraint pattern as
            # `chat_runs_outcome_check` above, for the six-value durable
            # completion-epilogue state machine.
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint WHERE conname = 'chat_runs_completion_epilogue_state_check'
                    ) THEN
                        ALTER TABLE chat_runs
                        ADD CONSTRAINT chat_runs_completion_epilogue_state_check
                        CHECK (
                            completion_epilogue_state IS NULL OR completion_epilogue_state IN (
                                'ready',
                                'claimed',
                                'satisfied',
                                'incomplete',
                                'unknown_outcome',
                                'not_required'
                            )
                        );
                    END IF;
                END
                $$;
                """
            )
            # PEO Enforcement Foundation (docs/decisions/
            # peo-enforcement-foundation-adr.md SS5.3): add the
            # non-terminal status value `waiting_for_human_approval`.
            # `chat_runs.status`'s CHECK is the inline, auto-named
            # `chat_runs_status_check` created by `CREATE TABLE IF NOT
            # EXISTS chat_runs`, so extending the value set on an existing
            # database requires a guarded DROP + ADD of the named
            # constraint, using the same `DO $$ ... pg_constraint ...`
            # idempotency pattern as `chat_runs_outcome_check` above. The
            # guard inspects the constraint definition itself so this is a
            # true no-op on every startup after the first.
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'chat_runs_status_check'
                          AND pg_get_constraintdef(oid) LIKE '%waiting_for_human_approval%'
                    ) THEN
                        ALTER TABLE chat_runs DROP CONSTRAINT IF EXISTS chat_runs_status_check;
                        ALTER TABLE chat_runs
                        ADD CONSTRAINT chat_runs_status_check
                        CHECK (status IN (
                            'queued',
                            'running',
                            'waiting_for_human_approval',
                            'completed',
                            'failed'
                        ));
                    END IF;
                END
                $$;
                """
            )
            # Agent Tool Continuation Lifecycle ADR SS5.13a.1: the
            # `device_verification_outcome` vocabulary, enforced with the
            # same guarded `DO $$ ... pg_constraint ...` idempotency
            # pattern as `chat_runs_outcome_check`.
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'chat_runs_device_verification_outcome_check'
                    ) THEN
                        ALTER TABLE chat_runs
                        ADD CONSTRAINT chat_runs_device_verification_outcome_check
                        CHECK (
                            device_verification_outcome IS NULL
                            OR device_verification_outcome IN ('verified', 'failed', 'inconclusive')
                        );
                    END IF;
                END
                $$;
                """
            )
            # Run Completion Contract ADR SS8.2/SS8.6/SS14.3: the typed
            # terminal-reason vocabulary, the notification-state vocabulary
            # and the cross-column invariants, as guarded CHECK constraints
            # (the same idempotent `DO $$ ... pg_constraint ...` pattern as
            # `chat_runs_outcome_check`). The cross-column ones apply ONLY to
            # rows with a non-NULL `completion_contract_version` -- historical
            # rows are exempt (SS8.6) -- and never as triggers (SS25 A9).
            for constraint_name, constraint_sql in _completion_contract_constraints():
                if constraint_name in _CONSTRAINTS_EXTENDED_WITH_PLAN_REJECTED:
                    # Plan Reject Terminalization ADR SS8.3/SS15: these two
                    # constraints were created without `plan_rejected` on
                    # existing schemas; the guard inspects the definition so
                    # the DROP/ADD runs once and is a no-op afterwards.
                    await connection.execute(
                        f"""
                        DO $$
                        BEGIN
                            IF NOT EXISTS (
                                SELECT 1 FROM pg_constraint
                                WHERE conname = '{constraint_name}'
                                  AND pg_get_constraintdef(oid) LIKE '%plan_rejected%'
                            ) THEN
                                ALTER TABLE chat_runs DROP CONSTRAINT IF EXISTS {constraint_name};
                                ALTER TABLE chat_runs
                                ADD CONSTRAINT {constraint_name}
                                CHECK ({constraint_sql});
                            END IF;
                        END
                        $$;
                        """
                    )
                    continue
                await connection.execute(
                    f"""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint WHERE conname = '{constraint_name}'
                        ) THEN
                            ALTER TABLE chat_runs
                            ADD CONSTRAINT {constraint_name}
                            CHECK ({constraint_sql});
                        END IF;
                    END
                    $$;
                    """
                )
            await connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS chat_runs_final_report_artifact_id_uidx
                ON chat_runs (final_report_artifact_id)
                WHERE final_report_artifact_id IS NOT NULL
                """
            )
            # Project-local canonical ADR lifecycle ADR (Accepted Revision 4)
            # SS5.2a: authoritative, append-only ADR Review Evidence, in the
            # same PostgreSQL storage as `chat_runs` and OUTSIDE the
            # agent-writable Workspace. One record per Review Artifact (the
            # primary key). No FK to `chat_runs`: deleting a Chat must not
            # cascade-delete audit evidence, and promotion re-resolves the Run
            # (a dangling `run_id` fails closed there). The verdict is a
            # closed schema constraint (roles/adr-review.md). No UPDATE/DELETE
            # method exists on this Store.
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS adr_review_evidence (
                    review_artifact_id text PRIMARY KEY CHECK (length(btrim(review_artifact_id)) > 0),
                    review_artifact_sha256 text NOT NULL CHECK (review_artifact_sha256 ~ '^[0-9a-f]{64}$'),
                    run_id uuid NOT NULL,
                    message_id uuid NOT NULL,
                    invocation_index integer NOT NULL CHECK (invocation_index >= 1),
                    project_id text NOT NULL CHECK (length(btrim(project_id)) > 0),
                    workspace_id text NOT NULL CHECK (length(btrim(workspace_id)) > 0),
                    candidate_artifact_id text NOT NULL CHECK (length(btrim(candidate_artifact_id)) > 0),
                    candidate_revision text NOT NULL CHECK (candidate_revision ~ '^[0-9]{1,4}$'),
                    candidate_sha256 text NOT NULL CHECK (candidate_sha256 ~ '^[0-9a-f]{64}$'),
                    verdict text NOT NULL CHECK (
                        verdict IN ('PASS', 'APPROVED WITH REQUIRED CHANGES', 'REJECTED', 'BLOCKED BY MISSING EVIDENCE')
                    ),
                    recorded_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            # Session-Scoped Stable Instruction Delivery ADR SS5.10/SS6:
            # append-only Execution evidence, one row per provider-launch
            # ATTEMPT (including an attempt rejected before the provider was
            # invoked). Supporting Entity subordinate to the Run; hashes and
            # metadata only -- never SIS text.
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_run_provider_attempts (
                    id uuid PRIMARY KEY,
                    run_id uuid NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
                    turn_number integer NOT NULL CHECK (turn_number >= 1),
                    turn_kind text NOT NULL,
                    provider text NOT NULL,
                    cli_version text NULL,
                    instruction_delivery_mode text NOT NULL,
                    continuation_decision text NOT NULL,
                    expected_identity jsonb NULL,
                    current_identity jsonb NULL,
                    changed_components jsonb NULL,
                    failure_reason text NULL,
                    sis_bytes integer NULL,
                    dynamic_input_chars integer NULL,
                    provider_invoked boolean NOT NULL DEFAULT false,
                    provider_usage jsonb NULL,
                    error text NULL,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    completed_at timestamptz NULL,
                    UNIQUE (run_id, turn_number)
                )
                """
            )

    async def record_adr_review_evidence(self, evidence: AdrReviewEvidence) -> str:
        """Appends one Review Evidence record (ADR SS5.2a "Durability и
        uniqueness"). Returns `"recorded"`, or `"already_recorded"` when the
        existing record for that `review_artifact_id` is identical (safe
        no-op). A record that conflicts by key with a DIFFERENT one raises
        `AdrReviewEvidenceConflictError`; the existing record is never
        modified. A malformed record is refused before any write."""
        if not evidence_is_well_formed(evidence):
            raise ValueError("adr_review_evidence record is malformed.")
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    INSERT INTO adr_review_evidence (
                        review_artifact_id, review_artifact_sha256, run_id, message_id, invocation_index,
                        project_id, workspace_id, candidate_artifact_id, candidate_revision,
                        candidate_sha256, verdict
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (review_artifact_id) DO NOTHING
                    RETURNING review_artifact_id
                    """,
                    (
                        evidence.review_artifact_id,
                        evidence.review_artifact_sha256,
                        UUID(evidence.run_id),
                        UUID(evidence.message_id),
                        evidence.invocation_index,
                        evidence.project_id,
                        evidence.workspace_id,
                        evidence.candidate_artifact_id,
                        evidence.candidate_revision,
                        evidence.candidate_sha256,
                        evidence.verdict,
                    ),
                )
                if await cursor.fetchone() is not None:
                    return "recorded"
                await cursor.execute(
                    f"SELECT {_ADR_REVIEW_EVIDENCE_COLUMNS} FROM adr_review_evidence WHERE review_artifact_id = %s",
                    (evidence.review_artifact_id,),
                )
                existing = await cursor.fetchone()
        if existing is not None and _adr_review_evidence_from_row(existing) == evidence:
            return "already_recorded"
        raise AdrReviewEvidenceConflictError(evidence.review_artifact_id)

    async def get_adr_review_evidence(self, review_artifact_id: str) -> AdrReviewEvidence | None:
        """The authoritative record for one Review Artifact, or None when it
        is absent or malformed (a malformed record is treated as absence)."""
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"SELECT {_ADR_REVIEW_EVIDENCE_COLUMNS} FROM adr_review_evidence WHERE review_artifact_id = %s",
                    (review_artifact_id,),
                )
                row = await cursor.fetchone()
        if row is None:
            return None
        evidence = _adr_review_evidence_from_row(row)
        return evidence if evidence_is_well_formed(evidence) else None

    async def get_review_run_authority(self, run_id: UUID) -> ReviewRunAuthority | None:
        """The persisted `effective_role` of a Run plus its Chat's
        Project/Workspace (ADR SS5.2a: the role is always re-read from
        `chat_runs`). None when the Run does not exist."""
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT r.id, r.effective_role, c.project_id, c.workspace_id
                    FROM chat_runs r
                    JOIN chats c ON c.id = r.chat_id
                    WHERE r.id = %s
                    """,
                    (run_id,),
                )
                row = await cursor.fetchone()
        if row is None:
            return None
        return ReviewRunAuthority(
            run_id=str(row["id"]),
            effective_role=row["effective_role"],
            project_id=row["project_id"],
            workspace_id=row["workspace_id"],
        )

    async def get_or_create_default_chat(self, *, project_id: str, workspace_id: str) -> StoredChat:
        """Resolve the chat POST /api/chat falls back to when the caller
        omits chat_id. Chat Workspace Attribution Foundation Phase 1: this
        used to pick the platform's globally oldest chat, ignoring Workspace
        entirely -- a minimal correctness fix, not a new feature. It now
        picks (or creates) the oldest chat already attributed to this exact
        (project_id, workspace_id), never a chat from a different Workspace
        and never an unattributed legacy chat.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT id, title, selected_agent, title_manually_edited, title_auto_generated,
                           project_id, workspace_id
                    FROM chats
                    WHERE project_id = %s AND workspace_id = %s
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (project_id, workspace_id),
                )
                row = await cursor.fetchone()
                if row is not None:
                    return StoredChat(
                        id=row["id"],
                        title=row["title"],
                        selected_agent=row["selected_agent"],
                        title_manually_edited=row["title_manually_edited"],
                        title_auto_generated=row["title_auto_generated"],
                        project_id=row["project_id"],
                        workspace_id=row["workspace_id"],
                    )

                await cursor.execute(
                    """
                    INSERT INTO chats (id, title, project_id, workspace_id)
                    VALUES (%s, %s, %s, %s)
                    RETURNING id, title, selected_agent, title_manually_edited, title_auto_generated,
                              project_id, workspace_id
                    """,
                    (uuid4(), "Default Chat", project_id, workspace_id),
                )
                created = await cursor.fetchone()
                if created is None:
                    raise RuntimeError("Failed to create default chat.")
                return StoredChat(
                    id=created["id"],
                    title=created["title"],
                    selected_agent=created["selected_agent"],
                    title_manually_edited=created["title_manually_edited"],
                    title_auto_generated=created["title_auto_generated"],
                    project_id=created["project_id"],
                    workspace_id=created["workspace_id"],
                )

    async def create_chat(
        self,
        *,
        project_id: str,
        workspace_id: str,
        title: str = "New chat",
        selected_agent: str = "codex",
        # Managed Chat Agent Model + Reasoning Selection ADR section 28:
        # "New Chat: select Agent -> ... select Model or truthful Provider
        # Default -> ... start Chat". Both default to None (Provider
        # Default), matching selected_model/selected_reasoning_effort's own
        # column defaults -- no existing caller needs to change.
        selected_model: str | None = None,
        selected_reasoning_effort: str | None = None,
    ) -> ChatSummaryRecord:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    INSERT INTO chats (id, title, selected_agent, project_id, workspace_id,
                                        selected_model, selected_reasoning_effort)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, title, created_at, updated_at, selected_agent, title_manually_edited,
                              title_auto_generated, project_id, workspace_id,
                              selected_model, selected_reasoning_effort
                    """,
                    (
                        uuid4(),
                        title.strip() or "New chat",
                        selected_agent,
                        project_id,
                        workspace_id,
                        selected_model,
                        selected_reasoning_effort,
                    ),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise RuntimeError("Failed to create chat.")

                return ChatSummaryRecord(
                    id=row["id"],
                    title=row["title"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    selected_agent=row["selected_agent"],
                    title_manually_edited=row["title_manually_edited"],
                    title_auto_generated=row["title_auto_generated"],
                    project_id=row["project_id"],
                    workspace_id=row["workspace_id"],
                    selected_model=row["selected_model"],
                    selected_reasoning_effort=row["selected_reasoning_effort"],
                )

    async def get_chat(self, chat_id: UUID) -> StoredChat | None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT id, title, selected_agent, title_manually_edited, title_auto_generated,
                           project_id, workspace_id, selected_model, selected_reasoning_effort
                    FROM chats
                    WHERE id = %s
                    """,
                    (chat_id,),
                )
                row = await cursor.fetchone()
                if row is None:
                    return None

                return StoredChat(
                    id=row["id"],
                    title=row["title"],
                    selected_agent=row["selected_agent"],
                    title_manually_edited=row["title_manually_edited"],
                    title_auto_generated=row["title_auto_generated"],
                    project_id=row["project_id"],
                    workspace_id=row["workspace_id"],
                    selected_model=row["selected_model"],
                    selected_reasoning_effort=row["selected_reasoning_effort"],
                )

    async def update_chat_title(self, *, chat_id: UUID, title: str, manually_edited: bool) -> ChatSummaryRecord | None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    UPDATE chats
                    SET title = %s,
                        title_manually_edited = CASE WHEN %s THEN true ELSE title_manually_edited END,
                        updated_at = now()
                    WHERE id = %s
                    RETURNING id, title, created_at, updated_at, selected_agent, title_manually_edited,
                              title_auto_generated, project_id, workspace_id,
                              selected_model, selected_reasoning_effort
                    """,
                    (title.strip() or "New chat", manually_edited, chat_id),
                )
                row = await cursor.fetchone()
                if row is None:
                    return None

                return ChatSummaryRecord(
                    id=row["id"],
                    title=row["title"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    selected_agent=row["selected_agent"],
                    title_manually_edited=row["title_manually_edited"],
                    title_auto_generated=row["title_auto_generated"],
                    project_id=row["project_id"],
                    workspace_id=row["workspace_id"],
                    selected_model=row["selected_model"],
                    selected_reasoning_effort=row["selected_reasoning_effort"],
                )

    async def delete_chat(self, chat_id: UUID) -> bool:
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT id
                    FROM chats
                    WHERE id = %s
                    """,
                    (chat_id,),
                )
                if await cursor.fetchone() is None:
                    return False

                await cursor.execute(
                    """
                    DELETE FROM messages
                    WHERE chat_id = %s
                    """,
                    (chat_id,),
                )
                await cursor.execute(
                    """
                    DELETE FROM chats
                    WHERE id = %s
                    """,
                    (chat_id,),
                )
                return True

    async def list_chats(self, *, project_id: str, workspace_id: str) -> list[ChatSummaryRecord]:
        """Workspace-scoped by construction (Chat Workspace Attribution
        Foundation Phase 1): only chats attributed to this exact
        (project_id, workspace_id) are returned. Unattributed legacy chats
        (project_id/workspace_id NULL) are never included here -- they
        remain reachable only through direct-id paths (get_chat, add_message
        via an existing chat_id), not through this workspace-scoped list.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT id, title, created_at, updated_at, selected_agent, title_manually_edited,
                           title_auto_generated, project_id, workspace_id,
                           selected_model, selected_reasoning_effort
                    FROM chats
                    WHERE project_id = %s AND workspace_id = %s
                    ORDER BY updated_at DESC, created_at DESC
                    """,
                    (project_id, workspace_id),
                )
                rows = await cursor.fetchall()
                return [
                    ChatSummaryRecord(
                        id=row["id"],
                        title=row["title"],
                        created_at=row["created_at"],
                        updated_at=row["updated_at"],
                        selected_agent=row["selected_agent"],
                        title_manually_edited=row["title_manually_edited"],
                        title_auto_generated=row["title_auto_generated"],
                        project_id=row["project_id"],
                        workspace_id=row["workspace_id"],
                        selected_model=row["selected_model"],
                        selected_reasoning_effort=row["selected_reasoning_effort"],
                    )
                    for row in rows
                ]

    async def list_chat_run_history(
        self,
        *,
        project_id: str,
        workspace_id: str,
        limit: int,
    ) -> list[ChatRunHistoryRecord]:
        """Execution History Foundation Phase 1E: Workspace-scoped, bounded,
        read-only Chat Run history.

        `chat_runs` remains the single source of truth and gains no new
        columns -- ownership (`project_id`/`workspace_id`) and `agent_id`
        are read through the existing `chat_runs.chat_id -> chats.id`
        relation, never denormalized, because `chats` is itself a durable,
        cascade-consistent row that a `chat_runs` entry can never outlive
        (`chat_runs.chat_id REFERENCES chats(id) ON DELETE CASCADE`). The
        equality filter on `chats.project_id`/`chats.workspace_id` excludes
        legacy NULL-owned chats the same way list_chats() already does --
        NULL never equals a supplied string. See
        docs/decisions/execution-history-foundation-phase1e-chat-run-adr.md.
        """
        bounded_limit = max(1, min(limit, CHAT_RUN_HISTORY_MAX_LIMIT))
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT chat_runs.id AS run_id,
                           chat_runs.chat_id AS chat_id,
                           chats.selected_agent AS agent_id,
                           chat_runs.status AS status,
                           chat_runs.executor_cancelled AS executor_cancelled,
                           chat_runs.executor_timed_out AS executor_timed_out,
                           chat_runs.error AS error,
                           chat_runs.created_at AS created_at,
                           chat_runs.started_at AS started_at,
                           chat_runs.completed_at AS completed_at,
                           chat_runs.executor_duration_ms AS executor_duration_ms,
                           chat_runs.outcome AS outcome,
                           chat_runs.outcome_summary AS outcome_summary,
                           chat_runs.executor_interrupted_by_restart AS executor_interrupted_by_restart,
                           chat_runs.completion_contract_version AS completion_contract_version,
                           chat_runs.terminal_reason AS terminal_reason,
                           chat_runs.final_report_artifact_id AS final_report_artifact_id,
                           chat_runs.completion_notification_state AS completion_notification_state,
                           chat_runs.completion_epilogue_state AS completion_epilogue_state,
                           chat_runs.failure_reason AS failure_reason
                    FROM chat_runs
                    JOIN chats ON chat_runs.chat_id = chats.id
                    WHERE chats.project_id = %s AND chats.workspace_id = %s
                    ORDER BY chat_runs.created_at DESC
                    LIMIT %s
                    """,
                    (project_id, workspace_id, bounded_limit),
                )
                rows = await cursor.fetchall()
        return [
            ChatRunHistoryRecord(
                run_id=str(row["run_id"]),
                chat_id=str(row["chat_id"]),
                agent_id=row["agent_id"],
                status=row["status"],
                executor_cancelled=row["executor_cancelled"],
                executor_timed_out=row["executor_timed_out"],
                error=row["error"],
                created_at=row["created_at"].isoformat(),
                started_at=row["started_at"].isoformat() if row["started_at"] is not None else None,
                completed_at=row["completed_at"].isoformat() if row["completed_at"] is not None else None,
                executor_duration_ms=row["executor_duration_ms"],
                outcome=row["outcome"],
                outcome_summary=row["outcome_summary"],
                executor_interrupted_by_restart=row["executor_interrupted_by_restart"],
                **_completion_projection_fields(row),
            )
            for row in rows
        ]

    async def list_chat_runs_for_chat(
        self,
        *,
        chat_id: UUID,
        project_id: str,
        workspace_id: str,
        terminal_limit: int,
    ) -> list[ChatRunHistoryRecord]:
        """Chat-scoped, read-only Run query (docs/decisions/
        chat-rename-and-mcp-chat-run-discovery-adr.md SS7): in ONE statement,
        every non-terminal Run of `chat_id` (`queued`, `running`,
        `waiting_for_human_approval`) plus at most `terminal_limit` of its
        most recent terminal Runs (`completed`, `failed`). Non-terminal Runs
        are never displaced by, or counted against, `terminal_limit`.
        Ownership is enforced in the same query through the `chats` join
        (NULL-owned legacy chats never match). Newest first.
        """
        bounded_limit = max(1, min(terminal_limit, CHAT_RUN_HISTORY_MAX_LIMIT))
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT chat_runs.id AS run_id,
                           chat_runs.chat_id AS chat_id,
                           chats.selected_agent AS agent_id,
                           chat_runs.status AS status,
                           chat_runs.executor_cancelled AS executor_cancelled,
                           chat_runs.executor_timed_out AS executor_timed_out,
                           chat_runs.error AS error,
                           chat_runs.created_at AS created_at,
                           chat_runs.started_at AS started_at,
                           chat_runs.completed_at AS completed_at,
                           chat_runs.executor_duration_ms AS executor_duration_ms,
                           chat_runs.outcome AS outcome,
                           chat_runs.outcome_summary AS outcome_summary,
                           chat_runs.executor_interrupted_by_restart AS executor_interrupted_by_restart,
                           chat_runs.completion_contract_version AS completion_contract_version,
                           chat_runs.terminal_reason AS terminal_reason,
                           chat_runs.final_report_artifact_id AS final_report_artifact_id,
                           chat_runs.completion_notification_state AS completion_notification_state,
                           chat_runs.completion_epilogue_state AS completion_epilogue_state,
                           chat_runs.failure_reason AS failure_reason
                    FROM chat_runs
                    JOIN chats ON chat_runs.chat_id = chats.id
                    WHERE chat_runs.chat_id = %s
                      AND chats.project_id = %s AND chats.workspace_id = %s
                      AND (
                        chat_runs.status IN ('queued', 'running', 'waiting_for_human_approval')
                        OR chat_runs.id IN (
                          SELECT recent.id
                          FROM chat_runs AS recent
                          WHERE recent.chat_id = %s
                            AND recent.status IN ('completed', 'failed')
                          ORDER BY recent.created_at DESC, recent.id DESC
                          LIMIT %s
                        )
                      )
                    ORDER BY chat_runs.created_at DESC, chat_runs.id DESC
                    """,
                    (chat_id, project_id, workspace_id, chat_id, bounded_limit),
                )
                rows = await cursor.fetchall()
        return [
            ChatRunHistoryRecord(
                run_id=str(row["run_id"]),
                chat_id=str(row["chat_id"]),
                agent_id=row["agent_id"],
                status=row["status"],
                executor_cancelled=row["executor_cancelled"],
                executor_timed_out=row["executor_timed_out"],
                error=row["error"],
                created_at=row["created_at"].isoformat(),
                started_at=row["started_at"].isoformat() if row["started_at"] is not None else None,
                completed_at=row["completed_at"].isoformat() if row["completed_at"] is not None else None,
                executor_duration_ms=row["executor_duration_ms"],
                outcome=row["outcome"],
                outcome_summary=row["outcome_summary"],
                executor_interrupted_by_restart=row["executor_interrupted_by_restart"],
                **_completion_projection_fields(row),
            )
            for row in rows
        ]

    async def list_messages(self, chat_id: UUID) -> list[StoredMessageRecord] | None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT id
                    FROM chats
                    WHERE id = %s
                    """,
                    (chat_id,),
                )
                if await cursor.fetchone() is None:
                    return None

                await cursor.execute(
                    """
                    SELECT id, role, content, created_at, attachments, actionable, artifacts, tool_invocations
                    FROM messages
                    WHERE chat_id = %s
                    ORDER BY created_at ASC
                    """,
                    (chat_id,),
                )
                rows = await cursor.fetchall()
                return [
                    StoredMessageRecord(
                        id=row["id"],
                        role=row["role"],
                        content=row["content"],
                        created_at=row["created_at"],
                        attachments=[
                            AttachmentMetadata.model_validate(attachment)
                            for attachment in (row["attachments"] or [])
                        ],
                        actionable=row["actionable"],
                        artifacts=[
                            ArtifactReference.model_validate(artifact)
                            for artifact in (row["artifacts"] or [])
                        ],
                        tool_invocations=[
                            ToolInvocationReference.model_validate(reference)
                            for reference in (row["tool_invocations"] or [])
                        ],
                    )
                    for row in rows
                ]

    async def get_message(self, chat_id: UUID, message_id: UUID) -> StoredMessageRecord | None:
        """Exact, single-message lookup scoped to its owning Chat.

        Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
        Phase 1 (docs/decisions/agent-proposed-artifact-milestone-link-multi-artifact-selection-phase1-adr.md
        SS9.2): a direct, chat-scoped query -- never `list_messages()` plus
        application-side filtering -- returning `None` when the message
        does not belong to `chat_id` (including when `chat_id` itself does
        not exist). Internal store method only; no public endpoint is
        introduced for this lookup.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT id, role, content, created_at, attachments, actionable, artifacts, tool_invocations
                    FROM messages
                    WHERE id = %s AND chat_id = %s
                    """,
                    (message_id, chat_id),
                )
                row = await cursor.fetchone()
                if row is None:
                    return None

                return StoredMessageRecord(
                    id=row["id"],
                    role=row["role"],
                    content=row["content"],
                    created_at=row["created_at"],
                    attachments=[
                        AttachmentMetadata.model_validate(attachment) for attachment in (row["attachments"] or [])
                    ],
                    actionable=row["actionable"],
                    artifacts=[ArtifactReference.model_validate(artifact) for artifact in (row["artifacts"] or [])],
                    tool_invocations=[
                        ToolInvocationReference.model_validate(reference)
                        for reference in (row["tool_invocations"] or [])
                    ],
                )

    async def add_message(
        self,
        *,
        chat_id: UUID,
        role: str,
        content: str,
        attachments: list[AttachmentMetadata] | None = None,
        actionable: bool = False,
        artifacts: list[ArtifactReference] | None = None,
        tool_invocations: list[ToolInvocationReference] | None = None,
        message_id: UUID | None = None,
    ) -> UUID:
        message_id = message_id or uuid4()
        attachment_payload = [attachment.model_dump() for attachment in attachments or []]
        artifact_payload = [artifact.model_dump() for artifact in artifacts or []]
        tool_invocation_payload = [reference.model_dump() for reference in tool_invocations or []]
        async with await self._connect() as connection:
            await connection.execute(
                """
                INSERT INTO messages (id, chat_id, role, content, attachments, actionable, artifacts, tool_invocations)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    message_id,
                    chat_id,
                    role,
                    content,
                    Jsonb(attachment_payload),
                    actionable,
                    Jsonb(artifact_payload),
                    Jsonb(tool_invocation_payload),
                ),
            )
            await connection.execute(
                """
                UPDATE chats
                SET updated_at = now()
                WHERE id = %s
                """,
                (chat_id,),
            )
            return message_id

    async def create_chat_run(
        self,
        *,
        request_id: str,
        chat_id: UUID,
        execution_mode: str = "Auto",
        # Execution Continuity Foundation Phase 1
        # (docs/decisions/execution-continuity-foundation-adr.md SS4.2):
        # optional and defaulting to None so every existing call site
        # (POST /api/chat included) is unaffected and keeps writing NULL,
        # exactly as it already does today. This phase does not select a
        # parent run automatically -- a caller must supply an explicit
        # value; nothing here inspects prior runs.
        continuation_of_run_id: UUID | None = None,
        # Managed Chat Agent Model + Reasoning Selection ADR
        # (docs/decisions/managed-chat-agent-model-and-reasoning-selection-
        # adr.md section 9.1.B, section 20, section 26 Case P): called,
        # while the `chats` row lock below is already held, with
        # (selected_agent, selected_model, selected_reasoning_effort) read
        # from that same locked row. Must return `None` when the selection
        # is authoritatively valid, or a short rejection-reason string when
        # it is not -- in which case this method raises
        # ModelSelectionRejected and the whole transaction rolls back
        # (§9.2's rollback semantics): no chat_runs row is ever created, no
        # requested_*/invoked_*/provider_confirmed_* evidence exists. Every
        # existing call site that omits this (every test call site that
        # predates this ADR) keeps creating a Run unconditionally --
        # main.py's real POST /api/chat path always supplies it.
        validate_selection: Callable[[str, str | None, str | None], Awaitable[str | None]] | None = None,
    ) -> ChatRunRecord:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                # ADR section 9.1.B step 2: the same `chats` row lock the
                # mutation transaction (set_chat_model_selection() below)
                # takes, serializing the two against each other. Step 2
                # itself only BEGINS serialization (section 9.2) -- it does
                # not yet prove a durable Run exists.
                await cursor.execute(
                    "SELECT selected_agent, selected_model, selected_reasoning_effort, native_context_epoch FROM chats WHERE id = %s FOR UPDATE",
                    (chat_id,),
                )
                chat_row = await cursor.fetchone()
                if chat_row is None:
                    raise RuntimeError("Failed to create chat run: chat does not exist.")

                # ADR section 9.1.B step 3: read the current selection
                # while still holding the lock.
                selected_model = chat_row["selected_model"]
                selected_reasoning_effort = chat_row["selected_reasoning_effort"]

                # ADR section 9.1.B step 4: authoritative validation. A
                # rejection here raises out of this `async with` block,
                # which rolls back the transaction (release the lock,
                # write nothing) -- Case P (section 26).
                if validate_selection is not None:
                    rejection_reason = await validate_selection(
                        chat_row["selected_agent"], selected_model, selected_reasoning_effort
                    )
                    if rejection_reason is not None:
                        raise ModelSelectionRejected(rejection_reason)

                # Run Admission Gate (Amendment 2 Revision A, D16(1)): the
                # AUTHORITATIVE checkpoint -- evaluated while the `chats`
                # row lock above is still held and immediately before the
                # INSERT below. Unlike `validate_selection` above, this is
                # not a per-call optional argument: it is always consulted
                # here, so no caller of create_chat_run() can omit it. A
                # CLOSED result raises out of this `async with` block,
                # which rolls back the transaction -- no chat_runs row is
                # ever created (mirrors ModelSelectionRejected's rollback
                # shape). This catches the residual admission race: a
                # request that already passed the early `chat()` refusal
                # (checkpoint 2) but whose state flips to CLOSED before
                # this point still creates no Run (ADR section 23.10).
                admission = check_run_admission()
                if not admission.open:
                    raise RunAdmissionClosedError(admission.reason_class)

                # ADR section 9.1.B steps 5-6: insert the queued Run,
                # snapshotting the just-validated selection into
                # requested_model/requested_reasoning_effort (section 8,
                # Level 1) -- both immutable from this point on.
                await cursor.execute(
                    f"""
                    INSERT INTO chat_runs (
                        id, request_id, chat_id, execution_mode, status, continuation_of_run_id,
                        requested_model, requested_reasoning_effort, completion_contract_version,
                        native_context_epoch
                    )
                    VALUES (%s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s)
                    RETURNING {_chat_run_returning_columns()}
                    """,
                    (
                        uuid4(),
                        request_id,
                        chat_id,
                        execution_mode or "Auto",
                        continuation_of_run_id,
                        selected_model,
                        selected_reasoning_effort,
                        COMPLETION_CONTRACT_VERSION,
                        # SS15.3 rule 2: stamped from the row locked above.
                        chat_row["native_context_epoch"],
                    ),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise RuntimeError("Failed to create chat run.")
                # ADR section 9.1.B step 7 / section 9.2: this method's
                # normal return -- committing the `async with` connection
                # block below -- is the Run-start linearization point.
                return _chat_run_from_row(row)

    async def set_chat_model_selection(
        self,
        *,
        chat_id: UUID,
        model_field_present: bool,
        requested_model: str | None,
        effort_field_present: bool,
        requested_reasoning_effort: str | None,
        resolve_selection: Callable[
            [str, str, str | None, bool, str | None], Awaitable[ModelSelectionResolution]
        ],
    ) -> ChatModelSelectionMutationResult:
        """Managed Chat Agent Model + Reasoning Selection ADR section 9.1.A,
        section 24: the Chat-level model/reasoning mutation transaction.

        `model_field_present`/`effort_field_present` distinguish "the
        caller did not touch this field" from "the caller explicitly set
        it to `None`" -- required because `None` is itself the valid
        Provider-Default value for both fields (never a sentinel for
        "absent"). `resolve_selection`, called only when the resulting
        model is an explicit, non-`None` value (Provider Default never
        needs catalog validation -- section 7), receives
        `(selected_agent, final_model, current_reasoning_effort,
        effort_field_present, requested_reasoning_effort)` while the
        `chats` row lock below is held, and must return the FINAL
        `resolved_reasoning_effort` to persist together with `final_model`
        -- equal to `requested_reasoning_effort` when the caller explicitly
        set it (a genuinely invalid combination is rejected there, not
        silently repaired), or the auto-decided carry-over/reset-to-None
        value (section 24) when the caller left the effort field
        untouched during a model change.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                # ADR section 9.1.A steps 1-2: begin transaction, acquire
                # the same `chats` row lock create_chat_run() takes.
                await cursor.execute(
                    "SELECT selected_agent, selected_model, selected_reasoning_effort FROM chats WHERE id = %s FOR UPDATE",
                    (chat_id,),
                )
                chat_row = await cursor.fetchone()
                if chat_row is None:
                    return ChatModelSelectionMutationResult(status="chat_not_found")

                # ADR section 9.1.A step 3-4: the Active Run Lock (section
                # 9) -- reject while any non-terminal Run exists for this
                # Chat, checked inside this same transaction, after the
                # lock is held (never a separate read-then-write).
                await cursor.execute(
                    """
                    SELECT 1 FROM chat_runs
                    WHERE chat_id = %s AND status IN ('queued', 'running', 'waiting_for_human_approval')
                    LIMIT 1
                    """,
                    (chat_id,),
                )
                if await cursor.fetchone() is not None:
                    return ChatModelSelectionMutationResult(status="active_run")

                final_model = requested_model if model_field_present else chat_row["selected_model"]
                previous_effort = chat_row["selected_reasoning_effort"]
                reset_effort = False

                # ADR section 20 state-shape validation: a caller that
                # explicitly supplies a non-None effort in THIS same
                # mutation while the resulting model is None is rejected
                # outright -- never silently normalized to (None, None).
                # Only when the effort field is left untouched does the
                # section 24 atomic-clear convenience apply below.
                if final_model is None and effort_field_present and requested_reasoning_effort is not None:
                    return ChatModelSelectionMutationResult(
                        status="rejected",
                        reason=(
                            "Explicit reasoning/effort requires an explicit model; "
                            "Provider Default cannot carry an effort value."
                        ),
                    )

                if final_model is None:
                    # ADR section 7/24: switching to (or staying at)
                    # Provider Default never carries an explicit effort --
                    # forced atomically here, no catalog lookup needed,
                    # always a valid state.
                    final_effort = None
                    reset_effort = previous_effort is not None
                else:
                    resolution = await resolve_selection(
                        chat_row["selected_agent"],
                        final_model,
                        previous_effort,
                        effort_field_present,
                        requested_reasoning_effort,
                    )
                    if not resolution.ok:
                        # ADR section 20/26: rejected -- step 5's own
                        # validation failure. Nothing is written; the
                        # transaction commits with no change (equivalent
                        # to a no-op read), releasing the lock normally.
                        return ChatModelSelectionMutationResult(status="rejected", reason=resolution.reason)
                    final_effort = resolution.resolved_reasoning_effort
                    reset_effort = resolution.reset_effort

                # ADR section 9.1.A steps 5-7: apply the mutation, commit.
                await cursor.execute(
                    """
                    UPDATE chats
                    SET selected_model = %s, selected_reasoning_effort = %s, updated_at = now()
                    WHERE id = %s
                    """,
                    (final_model, final_effort, chat_id),
                )
                return ChatModelSelectionMutationResult(
                    status="ok",
                    selected_model=final_model,
                    selected_reasoning_effort=final_effort,
                    reset_effort=reset_effort,
                )

    async def reset_chat_native_context(self, *, chat_id: UUID) -> ChatContextResetResult:
        """Execution Continuity Foundation Amendment 1 SS15.5/SS15.6: one
        transaction that takes the same `chats` row lock create_chat_run()
        takes, rejects while any Run is non-terminal, then increments the
        Chat's context epoch and writes the visible `system` marker
        together. Nothing else about the Chat or any Run is modified."""
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    "SELECT native_context_epoch FROM chats WHERE id = %s FOR UPDATE",
                    (chat_id,),
                )
                chat_row = await cursor.fetchone()
                if chat_row is None:
                    return ChatContextResetResult(status="chat_not_found")
                await cursor.execute(
                    """
                    SELECT 1 FROM chat_runs
                    WHERE chat_id = %s AND status IN ('queued', 'running', 'waiting_for_human_approval')
                    LIMIT 1
                    """,
                    (chat_id,),
                )
                if await cursor.fetchone() is not None:
                    return ChatContextResetResult(status="active_run")
                new_epoch = chat_row["native_context_epoch"] + 1
                message_id = uuid4()
                await cursor.execute(
                    """
                    UPDATE chats
                    SET native_context_epoch = %s, updated_at = now()
                    WHERE id = %s
                    """,
                    (new_epoch, chat_id),
                )
                await cursor.execute(
                    """
                    INSERT INTO messages (id, chat_id, role, content, actionable)
                    VALUES (%s, %s, 'system', %s, false)
                    """,
                    (message_id, chat_id, CHAT_CONTEXT_RESET_MARKER_TEXT),
                )
                return ChatContextResetResult(status="ok", epoch=new_epoch, message_id=message_id)

    async def record_chat_run_invocation(
        self, *, run_id: UUID, invoked_model: str | None, invoked_reasoning_effort: str | None
    ) -> ChatRunRecord | None:
        """Managed Chat Agent Model + Reasoning Selection ADR section 8
        (Level 2): written by the runner at the process-launch attempt
        boundary, regardless of launch outcome. `None -> concrete value`
        is the only permitted transition per field -- the `WHERE` guard
        below makes this a true one-way write: a Run whose native
        continuation/PEO/tool-continuation loop invokes the runner more
        than once for the SAME logical Run (same requested_* the whole
        time, by construction -- section 11) writes this at most once,
        at the first invocation attempt, and every later attempt's call
        here is a harmless no-op (no matched row, `_update_chat_run`
        returns `None`, exactly like any other unmatched guarded UPDATE
        in this file).
        """
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET invoked_model = %s,
                invoked_reasoning_effort = %s,
                updated_at = now()
            WHERE id = %s AND invoked_model IS NULL AND invoked_reasoning_effort IS NULL
            RETURNING {_chat_run_returning_columns()}
            """,
            (invoked_model, invoked_reasoning_effort, run_id),
        )

    async def record_chat_run_provider_confirmation(
        self, *, run_id: UUID, provider_confirmed_model: str | None, provider_confirmed_reasoning_effort: str | None
    ) -> ChatRunRecord | None:
        """Managed Chat Agent Model + Reasoning Selection ADR section 8
        (Level 3): written by the runner only if a genuine, independent,
        machine-readable provider confirmation is observed -- never
        inferred, never copied from requested_*/invoked_*. Same one-way
        `None -> concrete value` guard as record_chat_run_invocation()
        above. Not called by any of the four in-scope runners in this
        implementation stage (Discovery found no provider exposing such a
        confirmation in its own machine-readable output yet) -- exists so
        a future runner change can populate it without a further
        migration.
        """
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET provider_confirmed_model = %s,
                provider_confirmed_reasoning_effort = %s,
                updated_at = now()
            WHERE id = %s AND provider_confirmed_model IS NULL AND provider_confirmed_reasoning_effort IS NULL
            RETURNING {_chat_run_returning_columns()}
            """,
            (provider_confirmed_model, provider_confirmed_reasoning_effort, run_id),
        )

    async def get_native_continuation_leaves(
        self,
        *,
        chat_id: UUID,
        native_session_provider: str,
        # Role Execution Foundation (docs/decisions/
        # role-execution-foundation-adr.md SS3.12), Implementation Review
        # correction (live defect: a governance-incompatible run still
        # made the topology "ambiguous" for an otherwise-eligible new
        # Run): when `governance_provenance_version` is given (not None),
        # every row this query considers -- both as a candidate leaf and
        # as a possible superseding child -- must additionally match the
        # new Run's own governance identity exactly (including
        # `effective_role`/both hashes being equally unset). Governance-
        # incompatible rows are excluded from consideration entirely, so
        # they can never make an otherwise-unambiguous, compatible tip
        # look ambiguous, and can never themselves be returned as a leaf.
        # Left at the default None, this method's behavior is completely
        # unchanged from before this correction (every existing
        # ChatRunPhase2ContinuationStoreTest call site in
        # test_chat_store.py exercises pure Execution Continuity topology
        # with no governance filtering at all, and continues to do so).
        governance_provenance_version: int | None = None,
        effective_role: str | None = None,
        effective_role_contract_hash: str | None = None,
        effective_agents_md_hash: str | None = None,
        # Managed-Machine Governance and Device Connections
        # (docs/decisions/managed-machine-governance-and-device-connections-
        # adr.md) SS5.20a, layer 1 of 3: when the governance filter is
        # active (governance_provenance_version is not None), every row
        # this query considers must ALSO match the new Run's managed-machine
        # identity exactly -- the immutable policy hash and the resolved
        # Run-scoped destination (kind, id), each compared with
        # IS NOT DISTINCT FROM so "both unset" (an ordinary Run on both
        # sides) still matches and "absent vs present" never does. An
        # ordinary prior Run is thereby filtered out for a new Run that
        # explicitly targets a Device / Server Target, so it can never make
        # the compatible tip look ambiguous and can never be returned as a
        # leaf. Defaults keep every existing caller/behaviour unchanged.
        managed_machine_policy_hash: str | None = None,
        managed_machine_destination_kind: str | None = None,
        managed_machine_destination_id: str | None = None,
        # Session-Scoped Stable Instruction Delivery ADR SS5.4 (A): when
        # `instruction_delivery_mode` is given, every row this query
        # considers must ALSO match the new Run's delivery mode (a NULL
        # historical mode counts as `conversation_legacy`) and, for a
        # `native_system` new Run, its `execution_contract_hash`,
        # `instruction_renderer_version` and `stable_instruction_set_hash`.
        # Mismatching rows are excluded entirely, exactly like
        # governance-incompatible rows, so they can never be returned as a
        # leaf nor make the compatible tip look ambiguous. Left None, the
        # behavior is unchanged.
        instruction_delivery_mode: str | None = None,
        execution_contract_hash: str | None = None,
        instruction_renderer_version: int | None = None,
        stable_instruction_set_hash: str | None = None,
        # Chat Console ADR SS17.6: the new Run's execution path; when given,
        # candidates with another path (NULL = headless) are excluded.
        execution_path: str | None = None,
        # Execution Continuity Foundation Amendment 1 SS15.3 rule 4: the
        # epoch recorded on the new Run. When given, the outer candidate AND
        # the superseding child must both be in that epoch (NULL = 0).
        native_context_epoch: int | None = None,
    ) -> list[ChatRunRecord]:
        """Execution Continuity Foundation Phase 2 (docs/decisions/
        execution-continuity-foundation-adr.md SS4.5), generalized to any
        provider by Execution Continuity Foundation Phase 3 (Claude Code):
        renamed from get_codex_continuation_leaves -- the SQL below already
        took `native_session_provider` as an explicit parameter and
        contained no Codex-specific condition, so Phase 3 Discovery found
        this to be a pure naming generalization, not a behavior change.
        Every existing caller/behavior for native_session_provider="codex"
        is unchanged; the same method now also serves
        native_session_provider="claude_code".

        Implementation Review correction, second pass (blocking finding
        1): neither `created_at` nor `completed_at` is a guaranteed-unique
        ordering key -- both are timestamptz values that can theoretically
        tie -- so "the latest run" can never be defined correctly by
        timestamp comparison alone, and a UUIDv4 primary key carries no
        creation-order meaning at all (explicitly rejected as a tie-break
        by that review). This method instead answers a purely topological
        question, using only the already-persisted continuation graph:
        which eligible runs are not themselves superseded by another
        eligible run's `continuation_of_run_id`? Those are this Chat's
        native continuation "leaves" for the given provider.

        A row is eligible ("in S") when it belongs to `chat_id`, carries
        the requested `native_session_provider` together with a non-null
        `native_session_id` and `native_session_workspace_path`, has
        reached `status = 'completed'`, and carries a non-null
        `governance_provenance_version` (Role Execution Foundation,
        docs/decisions/role-execution-foundation-adr.md SS3.12: a
        historical row, or any row this ADR's resolution mechanism never
        processed, is never eligible as a continuation parent, regardless
        of what its nullable `effective_role`/hash columns contain) --
        and, when the governance parameters above are supplied, only when
        its own governance identity exactly matches them. A row in S is a
        *leaf* when no other row in S has that row's id as its own
        `continuation_of_run_id` (the `child.id != r.id` guard excludes a
        self-referencing row from "superseding itself," so a corrupted
        self-cycle still surfaces as its own leaf here, to be caught by
        the separate chain-validity walk in main.py, rather than silently
        vanishing from this result).

        Under the accepted ChatContinuationSequencer FIFO design, at most
        one linear chain ever exists per (chat, provider, governance
        identity) pair under normal operation, so this returns exactly one
        row in the ordinary case -- the true chain tip, entirely
        independent of any timestamp or physical row order. An empty list
        means either no eligible run exists yet for this exact governance
        identity (the ordinary first-run/first-role-switch case) or every
        eligible run sharing this governance identity is mutually
        superseded (a cycle spanning that eligible set) --
        `has_any_native_continuity_bearing_run()` below is what
        distinguishes those two for the caller. More than one row means
        the continuation topology itself is ambiguous *among runs sharing
        this governance identity* (for example two independent, unlinked
        chains under the same role) and the caller cannot determine the
        active tip without guessing -- a governance-incompatible run
        existing elsewhere in the same Chat is never itself a source of
        that ambiguity, because it never enters this result at all when
        the governance parameters are supplied. Because every query here
        filters on the caller's own `native_session_provider`, a run from
        a different provider (e.g. Codex rows while resolving for
        "claude_code") can never appear in, or affect, this result --
        provider isolation is enforced by this filter, not by the caller.
        """
        governance_clause = ""
        governance_params: tuple[object, ...] = ()
        if governance_provenance_version is not None:
            governance_clause = """
                      AND r.governance_provenance_version = %s
                      AND r.effective_role IS NOT DISTINCT FROM %s
                      AND r.effective_role_contract_hash IS NOT DISTINCT FROM %s
                      AND r.effective_agents_md_hash IS NOT DISTINCT FROM %s
                      AND r.managed_machine_policy_hash IS NOT DISTINCT FROM %s
                      AND r.managed_machine_destination_kind IS NOT DISTINCT FROM %s
                      AND r.managed_machine_destination_id IS NOT DISTINCT FROM %s
            """
            governance_params = (
                governance_provenance_version,
                effective_role,
                effective_role_contract_hash,
                effective_agents_md_hash,
                managed_machine_policy_hash,
                managed_machine_destination_kind,
                managed_machine_destination_id,
            )
        instruction_clause, instruction_params = _instruction_identity_clause(
            "r.",
            instruction_delivery_mode=instruction_delivery_mode,
            execution_contract_hash=execution_contract_hash,
            instruction_renderer_version=instruction_renderer_version,
            stable_instruction_set_hash=stable_instruction_set_hash,
        )
        path_clause, path_params = _execution_path_clause("r.", execution_path)
        epoch_clause, epoch_params = _native_context_epoch_clause("r.", native_context_epoch)
        child_epoch_clause, child_epoch_params = _native_context_epoch_clause("child.", native_context_epoch)
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    SELECT {_chat_run_returning_columns()}
                    FROM chat_runs AS r
                    WHERE r.chat_id = %s
                      AND r.native_session_provider = %s
                      AND r.native_session_id IS NOT NULL
                      AND r.native_session_workspace_path IS NOT NULL
                      AND r.status = 'completed'
                      AND r.governance_provenance_version IS NOT NULL
                      {governance_clause}
                      {instruction_clause}
                      {path_clause}
                      {epoch_clause}
                      {_compromised_native_session_clause("r.")}
                      AND NOT EXISTS (
                          SELECT 1
                          FROM chat_runs AS child
                          WHERE child.continuation_of_run_id = r.id
                            AND child.id != r.id
                            AND child.chat_id = r.chat_id
                            AND child.native_session_provider = %s
                            AND child.native_session_id IS NOT NULL
                            AND child.native_session_workspace_path IS NOT NULL
                            AND child.status = 'completed'
                            {child_epoch_clause}
                      )
                    """,
                    (
                        chat_id,
                        native_session_provider,
                        *governance_params,
                        *instruction_params,
                        *path_params,
                        *epoch_params,
                        native_session_provider,
                        *child_epoch_params,
                    ),
                )
                rows = await cursor.fetchall()
                return [_chat_run_from_row(row) for row in rows]

    async def has_any_native_continuity_bearing_run(
        self,
        *,
        chat_id: UUID,
        native_session_provider: str,
        # Implementation Review correction: mirrors
        # get_native_continuation_leaves()'s own governance parameters
        # exactly, including the identical "None means unfiltered,
        # preserving every existing test_chat_store.py call site's current
        # behavior" default -- see that method's own docstring for the
        # full rationale.
        governance_provenance_version: int | None = None,
        effective_role: str | None = None,
        effective_role_contract_hash: str | None = None,
        effective_agents_md_hash: str | None = None,
        # Managed-Machine Governance and Device Connections
        # (docs/decisions/managed-machine-governance-and-device-connections-
        # adr.md) SS5.20a, layer 2 of 3 (RC5.1): mirrors
        # get_native_continuation_leaves()'s own managed-machine parameters
        # exactly. Without the SAME filter here, an ordinary prior Run would
        # still be counted as a continuity-bearing run for a new Run that
        # explicitly targets a Device -- layer 1 correctly finds no leaf,
        # then this layer's stale `True` makes
        # _resolve_native_continuation_candidate() report a false
        # cycle/topology conflict and the new Run FAILS instead of starting
        # a fresh provider-native session (ADR SS13a case 2).
        managed_machine_policy_hash: str | None = None,
        managed_machine_destination_kind: str | None = None,
        managed_machine_destination_id: str | None = None,
        # Session-Scoped Stable Instruction Delivery ADR SS5.4 (A): when
        # `instruction_delivery_mode` is given, every row this query
        # considers must ALSO match the new Run's delivery mode (a NULL
        # historical mode counts as `conversation_legacy`) and, for a
        # `native_system` new Run, its `execution_contract_hash`,
        # `instruction_renderer_version` and `stable_instruction_set_hash`.
        # Mismatching rows are excluded entirely, exactly like
        # governance-incompatible rows, so they can never be returned as a
        # leaf nor make the compatible tip look ambiguous. Left None, the
        # behavior is unchanged.
        instruction_delivery_mode: str | None = None,
        execution_contract_hash: str | None = None,
        instruction_renderer_version: int | None = None,
        stable_instruction_set_hash: str | None = None,
        # Chat Console ADR SS17.6: the new Run's execution path; when given,
        # candidates with another path (NULL = headless) are excluded.
        execution_path: str | None = None,
        # Amendment 1 SS15.3 rule 4 (3): same epoch condition as the leaf query.
        native_context_epoch: int | None = None,
    ) -> bool:
        """Execution Continuity Foundation Phase 3 (Claude Code):
        renamed from has_any_codex_continuity_bearing_run -- same
        generalization as get_native_continuation_leaves() above, pure
        rename, no SQL/behavior change.

        Existence check over the exact same eligibility filter
        get_native_continuation_leaves() uses (same chat_id, provider,
        non-null native_session_id/native_session_workspace_path,
        status='completed', and -- when supplied -- the identical
        governance-identity match), without the leaf/topology condition.

        Used only when get_native_continuation_leaves() returns an empty
        list, to distinguish "no eligible run exists yet [for this exact
        governance identity, when filtering]" (ordinary first-run/fresh
        case) from "eligible runs [sharing this governance identity, when
        filtering] exist, but every one of them is mutually superseded" (a
        cycle spanning that eligible set -- must fail closed, not be
        silently treated as fresh). Role Execution Foundation (docs/
        decisions/role-execution-foundation-adr.md SS3.12): when governance
        parameters are supplied, a governance-incompatible run existing
        elsewhere in the Chat must never itself cause this to report
        `True` -- doing so would misclassify "no compatible tip exists" as
        "a compatible cycle exists," failing an otherwise-valid new Run
        instead of starting it fresh.
        """
        governance_clause = ""
        governance_params: tuple[object, ...] = ()
        if governance_provenance_version is not None:
            governance_clause = """
                      AND governance_provenance_version = %s
                      AND effective_role IS NOT DISTINCT FROM %s
                      AND effective_role_contract_hash IS NOT DISTINCT FROM %s
                      AND effective_agents_md_hash IS NOT DISTINCT FROM %s
                      AND managed_machine_policy_hash IS NOT DISTINCT FROM %s
                      AND managed_machine_destination_kind IS NOT DISTINCT FROM %s
                      AND managed_machine_destination_id IS NOT DISTINCT FROM %s
            """
            governance_params = (
                governance_provenance_version,
                effective_role,
                effective_role_contract_hash,
                effective_agents_md_hash,
                managed_machine_policy_hash,
                managed_machine_destination_kind,
                managed_machine_destination_id,
            )
        instruction_clause, instruction_params = _instruction_identity_clause(
            "",
            instruction_delivery_mode=instruction_delivery_mode,
            execution_contract_hash=execution_contract_hash,
            instruction_renderer_version=instruction_renderer_version,
            stable_instruction_set_hash=stable_instruction_set_hash,
        )
        path_clause, path_params = _execution_path_clause("", execution_path)
        epoch_clause, epoch_params = _native_context_epoch_clause("", native_context_epoch)
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"""
                    SELECT 1
                    FROM chat_runs AS r
                    WHERE chat_id = %s
                      AND native_session_provider = %s
                      AND native_session_id IS NOT NULL
                      AND native_session_workspace_path IS NOT NULL
                      AND status = 'completed'
                      AND governance_provenance_version IS NOT NULL
                      {governance_clause}
                      {instruction_clause}
                      {path_clause}
                      {epoch_clause}
                      {_compromised_native_session_clause("r.")}
                    LIMIT 1
                    """,
                    (
                        chat_id,
                        native_session_provider,
                        *governance_params,
                        *instruction_params,
                        *path_params,
                        *epoch_params,
                    ),
                )
                return await cursor.fetchone() is not None

    async def set_chat_run_continuation_parent(
        self, *, run_id: UUID, continuation_of_run_id: UUID
    ) -> ChatRunRecord | None:
        """Execution Continuity Foundation Phase 2 (docs/decisions/
        execution-continuity-foundation-adr.md SS4.2): records that
        `run_id` is deliberately being invoked as a native-resume
        continuation of `continuation_of_run_id`. Called once, after the
        full identity/parent-linkage validation (ADR SS4.4/SS4.5) has
        already succeeded, and before Codex is invoked -- so the pointer
        reflects "this run was invoked as a continuation attempt"
        regardless of whether Codex itself then succeeds or fails (ADR
        SS4.6), not only a fully successful one.
        """
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET continuation_of_run_id = %s,
                updated_at = now()
            WHERE id = %s
            RETURNING {_chat_run_returning_columns()}
            """,
            (continuation_of_run_id, run_id),
        )

    async def set_chat_run_instruction_identity(
        self,
        *,
        run_id: UUID,
        instruction_delivery_mode: str,
        execution_contract_hash: str | None,
        instruction_renderer_version: int | None,
        stable_instruction_set_hash: str | None,
    ) -> tuple[str, ChatRunRecord | None]:
        """Session-Scoped Stable Instruction Delivery ADR SS5.4 (immutable
        established identity): establishes the Run's SIS identity (beyond the
        governance columns), immediately before the provider is first invoked.

        Returns `(outcome, record)` where `record` is the Run row as stored
        afterwards and `outcome` is exactly one of:

        - `IDENTITY_ESTABLISHED`: the Run had no established identity; the
          supplied one is now persisted.
        - `IDENTITY_UNCHANGED`: the Run was already established with exactly
          this identity (all four components equal) -- an idempotent no-op.
        - `IDENTITY_CONFLICT`: the Run was already established with a
          DIFFERENT identity; nothing was written and the stored identity is
          unchanged. The caller MUST fail the Run closed before the provider.
        - `IDENTITY_RUN_MISSING`: no such Run.

        Race safety: the establishing write is ONE conditional UPDATE
        (`... WHERE instruction_delivery_mode IS NULL`), so exactly one
        identity can ever become established. Only when that UPDATE matched no
        row is the stored identity read -- and because an established identity
        is never modified again, that read is stable; comparing it with the
        supplied identity cleanly separates an identical retry from a conflict.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    UPDATE chat_runs
                    SET instruction_delivery_mode = %s,
                        execution_contract_hash = %s,
                        instruction_renderer_version = %s,
                        stable_instruction_set_hash = %s,
                        updated_at = now()
                    WHERE id = %s AND instruction_delivery_mode IS NULL
                    RETURNING {_chat_run_returning_columns()}
                    """,
                    (
                        instruction_delivery_mode,
                        execution_contract_hash,
                        instruction_renderer_version,
                        stable_instruction_set_hash,
                        run_id,
                    ),
                )
                row = await cursor.fetchone()
                if row is not None:
                    return IDENTITY_ESTABLISHED, _chat_run_from_row(row)
                await cursor.execute(
                    f"""
                    SELECT {_chat_run_returning_columns()}
                    FROM chat_runs
                    WHERE id = %s
                    """,
                    (run_id,),
                )
                row = await cursor.fetchone()
                if row is None:
                    return IDENTITY_RUN_MISSING, None
                stored = _chat_run_from_row(row)
                same = (
                    stored.instruction_delivery_mode == instruction_delivery_mode
                    and stored.execution_contract_hash == execution_contract_hash
                    and stored.instruction_renderer_version == instruction_renderer_version
                    and stored.stable_instruction_set_hash == stable_instruction_set_hash
                )
                return (IDENTITY_UNCHANGED if same else IDENTITY_CONFLICT), stored

    async def set_chat_run_execution_path(
        self, *, run_id: UUID, execution_path: str
    ) -> tuple[str, ChatRunRecord | None]:
        """Chat Console ADR SS7 item 3: establishes the Run's immutable
        execution path, immediately before the provider is first invoked.
        Same race-safe shape as `set_chat_run_instruction_identity`: ONE
        conditional UPDATE (`... WHERE execution_path IS NULL`); only when it
        matched no row is the stored value read, which is then stable.
        Outcomes: `IDENTITY_ESTABLISHED` / `IDENTITY_UNCHANGED` (idempotent
        same value) / `IDENTITY_CONFLICT` (a DIFFERENT path is already
        established -- nothing written, the caller must fail closed) /
        `IDENTITY_RUN_MISSING`.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    UPDATE chat_runs
                    SET execution_path = %s, updated_at = now()
                    WHERE id = %s AND execution_path IS NULL
                    RETURNING {_chat_run_returning_columns()}
                    """,
                    (execution_path, run_id),
                )
                row = await cursor.fetchone()
                if row is not None:
                    return IDENTITY_ESTABLISHED, _chat_run_from_row(row)
                await cursor.execute(
                    f"SELECT {_chat_run_returning_columns()} FROM chat_runs WHERE id = %s", (run_id,)
                )
                row = await cursor.fetchone()
                if row is None:
                    return IDENTITY_RUN_MISSING, None
                stored = _chat_run_from_row(row)
                return (
                    IDENTITY_UNCHANGED if stored.execution_path == execution_path else IDENTITY_CONFLICT
                ), stored

    async def count_active_native_console_runs(self) -> int:
        """Chat Console ADR SS18.4: instance-wide count of Runs currently
        executing on `native_console` (queued/running; a Run paused at a
        human-approval boundary holds no process and is not counted)."""
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT count(*) FROM chat_runs
                    WHERE execution_path = 'native_console' AND status IN ('queued', 'running')
                    """
                )
                row = await cursor.fetchone()
                return int(row[0]) if row else 0

    async def record_provider_attempt(
        self,
        *,
        run_id: UUID,
        turn_kind: str,
        provider: str,
        cli_version: str | None,
        instruction_delivery_mode: str,
        continuation_decision: str,
        expected_identity: dict | None,
        current_identity: dict | None,
        changed_components: list[str] | None,
        failure_reason: str | None,
        sis_bytes: int | None,
        dynamic_input_chars: int | None,
        provider_invoked: bool,
        error: str | None = None,
    ) -> UUID:
        """Session-Scoped Stable Instruction Delivery ADR SS5.10: appends one
        provider-launch ATTEMPT record (also for an attempt rejected before
        the provider was invoked, which carries no usage). The per-Run turn
        number is allocated atomically by the insert itself.
        """
        attempt_id = uuid4()
        async with await self._connect() as connection:
            await connection.execute(
                """
                INSERT INTO chat_run_provider_attempts (
                    id, run_id, turn_number, turn_kind, provider, cli_version,
                    instruction_delivery_mode, continuation_decision, expected_identity,
                    current_identity, changed_components, failure_reason, sis_bytes,
                    dynamic_input_chars, provider_invoked, error
                )
                SELECT %s, %s, COALESCE(MAX(turn_number), 0) + 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                FROM chat_run_provider_attempts
                WHERE run_id = %s
                """,
                (
                    attempt_id,
                    run_id,
                    turn_kind,
                    provider,
                    cli_version,
                    instruction_delivery_mode,
                    continuation_decision,
                    Jsonb(expected_identity) if expected_identity is not None else None,
                    Jsonb(current_identity) if current_identity is not None else None,
                    Jsonb(changed_components) if changed_components is not None else None,
                    failure_reason,
                    sis_bytes,
                    dynamic_input_chars,
                    provider_invoked,
                    error,
                    run_id,
                ),
            )
        return attempt_id

    async def complete_provider_attempt(
        self,
        *,
        attempt_id: UUID,
        provider_usage: dict | None,
        error: str | None,
        conversation_input_chars: int | None = None,
        # Set only when the runner refused the launch before the provider
        # process existed (ADR SS5.8): the attempt is then re-labelled
        # rejected, with no usage.
        rejected_failure_reason: str | None = None,
        rejected_decision: str | None = None,
    ) -> None:
        """Records the provider-reported usage (where available), the
        conversation-input size and any error on an attempt; or, for a launch
        the runner refused before the provider existed, re-labels it as a
        rejected pre-provider attempt. Touches only that one row.
        """
        async with await self._connect() as connection:
            await connection.execute(
                """
                UPDATE chat_run_provider_attempts
                SET provider_usage = %s,
                    error = %s,
                    dynamic_input_chars = COALESCE(%s, dynamic_input_chars),
                    provider_invoked = CASE WHEN %s::text IS NULL THEN provider_invoked ELSE false END,
                    failure_reason = COALESCE(%s, failure_reason),
                    continuation_decision = COALESCE(%s, continuation_decision),
                    completed_at = now()
                WHERE id = %s
                """,
                (
                    Jsonb(provider_usage) if provider_usage is not None else None,
                    error,
                    conversation_input_chars,
                    rejected_failure_reason,
                    rejected_failure_reason,
                    rejected_decision,
                    attempt_id,
                ),
            )

    async def list_provider_attempts(self, *, run_id: UUID) -> list[dict]:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT * FROM chat_run_provider_attempts
                    WHERE run_id = %s
                    ORDER BY turn_number
                    """,
                    (run_id,),
                )
                return list(await cursor.fetchall())

    async def set_chat_run_governance(
        self,
        *,
        run_id: UUID,
        governance_provenance_version: int,
        effective_role: str | None,
        effective_role_contract_hash: str | None,
        effective_agents_md_hash: str | None,
        managed_machine_policy_hash: str | None = None,
        managed_machine_destination_kind: str | None = None,
        managed_machine_destination_id: str | None = None,
    ) -> ChatRunRecord | None:
        """Role Execution Foundation (docs/decisions/
        role-execution-foundation-adr.md SS3.6 step 4/SS3.7): persists this
        Run's governance provenance from the exact in-memory snapshot
        already captured for it, written once, before the provider is
        invoked -- never modified afterward. Called only for a Run whose
        selected_agent is a governance-delivery-capable provider; every
        other Run leaves all columns unset, exactly as a historical Run
        does.

        Managed-Machine Governance and Device Connections ADR SS5.20/SS5.34:
        the three managed-machine provenance columns are persisted in the
        same single write, from the same snapshot -- immutable for the
        Run's whole life. They stay NULL for an ordinary Run (the SS5.21a
        trigger did not fire).
        """
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET governance_provenance_version = %s,
                effective_role = %s,
                effective_role_contract_hash = %s,
                effective_agents_md_hash = %s,
                managed_machine_policy_hash = %s,
                managed_machine_destination_kind = %s,
                managed_machine_destination_id = %s,
                updated_at = now()
            WHERE id = %s
            RETURNING {_chat_run_returning_columns()}
            """,
            (
                governance_provenance_version,
                effective_role,
                effective_role_contract_hash,
                effective_agents_md_hash,
                managed_machine_policy_hash,
                managed_machine_destination_kind,
                managed_machine_destination_id,
                run_id,
            ),
        )

    async def set_active_managed_machine_plan(
        self,
        *,
        run_id: UUID,
        operation_id: UUID,
        revision: int,
        expected_operation_id: UUID | None,
        expected_revision: int | None,
    ) -> ChatRunRecord | None:
        """Managed-Machine Governance and Device Connections
        (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
        SS5.22/SS5.27: the trivial backend step an approved
        `device_ops/propose_plan` / `device_ops/revise_plan` PEO performs --
        record `operation_id` as this Run's active approved plan and
        `revision` as its plan revision.

        Review Fix 2 -- COMPARE-AND-SET: the UPDATE applies ONLY if the
        Run's current plan pointer still equals
        `(expected_operation_id, expected_revision)`. Returns the updated
        record, or `None` when that precondition no longer holds (another
        plan won the activation race) OR the Run does not exist -- the
        caller fails closed with `approval_context_changed` and never
        overwrites the winner.

          - initial proposal activation passes `(None, None)` -> succeeds
            only while the Run still has NO active plan;
          - a revision passes the prior plan's exact
            `(operation_id, revision)` -> succeeds only while that exact
            plan is still in authority, superseding it atomically.

        Plan Reject Terminalization ADR SS9.5 A1 -- STATUS GUARD: the
        authority to create or replace the pointer exists only while the
        Run is exactly `waiting_for_human_approval` (the only status in
        which an approved Plan-PEO is executed). The predicate is INSIDE
        the UPDATE, so under `READ COMMITTED` a concurrent terminalization
        (Reject / Cancel) is awaited and the predicate re-evaluated on the
        committed row -- a stale earlier status read cannot bypass it. A
        refusal leaves the pointer exactly as it was.

        The PEO state machine is untouched; the plan PEO reaches
        `executed_ok` exactly as any other approved external operation
        does. `updated_at` is bumped for ordinary change-tracking consumers.
        """
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET active_managed_machine_plan_operation_id = %s,
                active_managed_machine_plan_revision = %s,
                updated_at = now()
            WHERE id = %s
              AND status = '{PLAN_ACTIVATION_RUN_STATUS}'
              AND active_managed_machine_plan_operation_id IS NOT DISTINCT FROM %s
              AND active_managed_machine_plan_revision IS NOT DISTINCT FROM %s
            RETURNING {_chat_run_returning_columns()}
            """,
            (operation_id, revision, run_id, expected_operation_id, expected_revision),
        )

    async def allocate_execute_step_operation(
        self,
        *,
        run_id: UUID,
        device_id: str,
        request_payload: dict,
        source_run_id: str,
        source_assistant_message_id: str,
        source_declaration_index: int,
        derive_operation_id,  # Callable[[int], str]
    ) -> ExecuteStepAllocationResult:
        """Managed-Machine Governance and Device Connections
        (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
        Revision 9, SS5.8a.2.3 / SS5.8a.2b: the concurrency-safe Run-scoped
        `execute_step` identity allocator.

        The existing authority / approved-Plan gates (SS5.21a / SS5.23 /
        SS5.28) MUST already have passed BEFORE this is called; exact source
        provenance is resolved HERE, inside the lock. One guarded
        transaction over the `chat_runs` row (`SELECT ... FOR UPDATE`, the
        `set_active_managed_machine_plan` precedent):

          1. lock the Chat Run row;
          2. resolve this exact source declaration -- if a
             `device_operations` row is already bound to
             `(source_run_id, source_assistant_message_id,
             source_declaration_index)`, return it ("reused"): NO sequence
             increment, NO second row, the frontier is NOT replaced (retry /
             crash-replay / the losing side of a concurrent duplicate
             first-processing, which -- serialized by the row lock -- sees
             the winner's row here);
          3. read the Run-scoped frontier
             (`managed_machine_execute_step_frontier_operation_id`);
          4. if it points at a durable-nonterminal `execute_step`, reject
             fail-closed ("frontier_blocked"): NO sequence increment, NO
             row, NO Device frame (I5 -- across Plan revisions);
          5. otherwise increment `managed_machine_execute_step_sequence`
             exactly once (NULL == 0 -> 1), derive `operation_id` from the
             active Plan PEO identity + that value, INSERT the
             `device_operations` row with immutable source provenance, and
             set the frontier to the new `operation_id`;
          6. commit atomically -- a failed transaction leaves no consumed
             sequence value and no partially-updated frontier.

        The SS5.8a.2b partial UNIQUE index is the backstop: a code path that
        somehow bypassed the row lock and raced a second INSERT for the same
        complete provenance tuple aborts on the unique violation, which is
        caught here and re-resolved to the winner's row.
        """
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        SELECT managed_machine_execute_step_sequence AS seq,
                               managed_machine_execute_step_frontier_operation_id AS frontier,
                               status
                        FROM chat_runs WHERE id = %s FOR UPDATE
                        """,
                        (run_id,),
                    )
                    current = await cursor.fetchone()
                    if current is None:
                        return ExecuteStepAllocationResult(status="no_chat_run")
                    # ADR SS9.5 A2(b): the authoritative within-plan boundary.
                    # BEFORE "reused": re-delivering the same operation_id to
                    # a non-running Run is also a new external initiation.
                    if not run_may_authorize_within_plan_execution(current["status"]):
                        return ExecuteStepAllocationResult(status="run_not_running")

                    # Step 2 -- exact source-provenance resolution, inside
                    # the lock (retry contract + concurrency backstop).
                    await cursor.execute(
                        """
                        SELECT operation_id FROM device_operations
                        WHERE source_run_id = %s
                          AND source_assistant_message_id = %s
                          AND source_declaration_index = %s
                        """,
                        (
                            _as_uuid_or_none(source_run_id),
                            _as_uuid_or_none(source_assistant_message_id),
                            source_declaration_index,
                        ),
                    )
                    existing = await cursor.fetchone()
                    if existing is not None:
                        return ExecuteStepAllocationResult(
                            status="reused",
                            operation_id=str(existing["operation_id"]),
                        )

                    # Steps 3-4 -- Run-scoped frontier safety (I5).
                    frontier = current["frontier"]
                    if frontier is not None:
                        await cursor.execute(
                            "SELECT state FROM device_operations WHERE operation_id = %s",
                            (frontier,),
                        )
                        frontier_row = await cursor.fetchone()
                        if (
                            frontier_row is None
                            or frontier_row["state"] in _EXECUTE_STEP_NONTERMINAL_STATES
                        ):
                            return ExecuteStepAllocationResult(
                                status="frontier_blocked",
                                frontier_operation_id=str(frontier),
                            )

                    # Steps 5-6 -- allocate, create the row, advance the
                    # frontier, commit atomically.
                    sequence_value = (current["seq"] or 0) + 1
                    operation_id = derive_operation_id(sequence_value)
                    await cursor.execute(
                        """
                        INSERT INTO device_operations (
                            operation_id, device_id, kind, request_payload,
                            source_run_id, source_assistant_message_id,
                            source_declaration_index
                        )
                        VALUES (%s, %s, 'execute_step', %s, %s, %s, %s)
                        """,
                        (
                            _as_uuid_or_none(operation_id),
                            _as_uuid_or_none(device_id),
                            Jsonb(request_payload),
                            _as_uuid_or_none(source_run_id),
                            _as_uuid_or_none(source_assistant_message_id),
                            source_declaration_index,
                        ),
                    )
                    await cursor.execute(
                        """
                        UPDATE chat_runs
                        SET managed_machine_execute_step_sequence = %s,
                            managed_machine_execute_step_frontier_operation_id = %s,
                            updated_at = now()
                        WHERE id = %s
                        """,
                        (sequence_value, _as_uuid_or_none(operation_id), run_id),
                    )
                    return ExecuteStepAllocationResult(
                        status="allocated",
                        operation_id=str(operation_id),
                        frontier_operation_id=str(operation_id),
                    )
        except psycopg.errors.UniqueViolation:
            # SS5.8a.2b backstop: another writer created the row for this
            # exact provenance tuple first. Re-resolve to it -- one persisted
            # operation, one Device effect. The failed transaction above has
            # already rolled back (nothing from it committed); the fallback
            # runs in a NEW transaction that first takes the Run lock and
            # applies the SAME status predicate as the normal path (ADR
            # SS9.5 A2(c)) before it may answer "reused".
            return await self._resolve_allocation_after_unique_violation(
                table="device_operations",
                run_id=run_id,
                source_run_id=source_run_id,
                source_assistant_message_id=source_assistant_message_id,
                source_declaration_index=source_declaration_index,
            )

    async def _resolve_allocation_after_unique_violation(
        self,
        *,
        table: str,
        run_id: UUID,
        source_run_id: str,
        source_assistant_message_id: str,
        source_declaration_index: int,
        _test_seam_after_run_lock=None,
    ) -> ExecuteStepAllocationResult:
        """ADR SS9.5 A2(c): the `UniqueViolation` fallback shared by both
        allocators. New transaction -> `SELECT status FROM chat_runs ...
        FOR UPDATE` (Run-first; no other lock) -> the common predicate ->
        only for a `running` Run, read the provenance row in the SAME
        transaction under the SAME lock, require `source_run_id == run_id`,
        and return "reused". Creates, rewrites and deletes nothing. When
        no provenance row exists the original violation is re-raised."""
        if table not in ("device_operations", "server_operations"):
            raise ValueError(f"Unexpected operations table {table!r}.")
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    "SELECT status FROM chat_runs WHERE id = %s FOR UPDATE", (run_id,)
                )
                locked = await cursor.fetchone()
                if locked is None:
                    return ExecuteStepAllocationResult(status="no_chat_run")
                if _test_seam_after_run_lock is not None:
                    await _test_seam_after_run_lock()
                if not run_may_authorize_within_plan_execution(locked["status"]):
                    return ExecuteStepAllocationResult(status="run_not_running")
                await cursor.execute(
                    f"""
                    SELECT operation_id, source_run_id FROM {table}
                    WHERE source_run_id = %s
                      AND source_assistant_message_id = %s
                      AND source_declaration_index = %s
                    """,
                    (
                        _as_uuid_or_none(source_run_id),
                        _as_uuid_or_none(source_assistant_message_id),
                        source_declaration_index,
                    ),
                )
                existing = await cursor.fetchone()
        if existing is not None and existing["source_run_id"] == run_id:
            return ExecuteStepAllocationResult(
                status="reused", operation_id=str(existing["operation_id"])
            )
        # No provenance row, or one that belongs to a different Run: never
        # "reused" (fail closed) -- the original violation stays an error.
        raise psycopg.errors.UniqueViolation(
            "Allocation conflicted but no provenance row of this Run could be resolved."
        )

    async def allocate_server_ops_step_operation(
        self,
        *,
        run_id: UUID,
        target_id: str,
        kind: str,
        request_payload: dict,
        source_run_id: str,
        source_assistant_message_id: str,
        source_declaration_index: int,
        derive_operation_id,  # Callable[[int], str]
    ) -> ExecuteStepAllocationResult:
        """Governed Server Target Execution Foundation
        (docs/decisions/governed-server-target-execution-foundation-adr.md
        §6.6): the concurrency-safe Run-scoped `server_ops`
        execute_step / put_file identity allocator -- the exact sibling of
        `allocate_execute_step_operation`, with identical discipline
        (`SELECT ... FOR UPDATE` the chat_runs row; exact source-provenance
        resolution inside the lock with reuse-on-retry; Run-scoped frontier
        safety; atomic sequence increment), writing to the narrow
        `server_operations` ledger instead of `device_operations`.

        The existing §6.2 / §6.4 gates MUST already have passed. The new
        row is created in state `executing` -- durable `executing` committed
        BEFORE the first remote effect (§6.6). `kind` is `execute_step` or
        `put_file`.
        """
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        SELECT managed_machine_server_step_sequence AS seq,
                               managed_machine_server_step_frontier_operation_id AS frontier,
                               status
                        FROM chat_runs WHERE id = %s FOR UPDATE
                        """,
                        (run_id,),
                    )
                    current = await cursor.fetchone()
                    if current is None:
                        return ExecuteStepAllocationResult(status="no_chat_run")
                    # ADR SS9.5 A2(b): see allocate_execute_step_operation.
                    if not run_may_authorize_within_plan_execution(current["status"]):
                        return ExecuteStepAllocationResult(status="run_not_running")

                    await cursor.execute(
                        """
                        SELECT operation_id FROM server_operations
                        WHERE source_run_id = %s
                          AND source_assistant_message_id = %s
                          AND source_declaration_index = %s
                        """,
                        (
                            _as_uuid_or_none(source_run_id),
                            _as_uuid_or_none(source_assistant_message_id),
                            source_declaration_index,
                        ),
                    )
                    existing = await cursor.fetchone()
                    if existing is not None:
                        return ExecuteStepAllocationResult(
                            status="reused",
                            operation_id=str(existing["operation_id"]),
                        )

                    frontier = current["frontier"]
                    if frontier is not None:
                        await cursor.execute(
                            "SELECT state FROM server_operations WHERE operation_id = %s",
                            (frontier,),
                        )
                        frontier_row = await cursor.fetchone()
                        if frontier_row is None or frontier_row["state"] == "executing":
                            return ExecuteStepAllocationResult(
                                status="frontier_blocked",
                                frontier_operation_id=str(frontier),
                            )

                    sequence_value = (current["seq"] or 0) + 1
                    operation_id = derive_operation_id(sequence_value)
                    await cursor.execute(
                        """
                        INSERT INTO server_operations (
                            operation_id, target_id, run_id, kind, request_payload,
                            source_run_id, source_assistant_message_id, source_declaration_index
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            _as_uuid_or_none(operation_id),
                            target_id,
                            run_id,
                            kind,
                            Jsonb(request_payload),
                            _as_uuid_or_none(source_run_id),
                            _as_uuid_or_none(source_assistant_message_id),
                            source_declaration_index,
                        ),
                    )
                    await cursor.execute(
                        """
                        UPDATE chat_runs
                        SET managed_machine_server_step_sequence = %s,
                            managed_machine_server_step_frontier_operation_id = %s,
                            updated_at = now()
                        WHERE id = %s
                        """,
                        (sequence_value, _as_uuid_or_none(operation_id), run_id),
                    )
                    return ExecuteStepAllocationResult(
                        status="allocated",
                        operation_id=str(operation_id),
                        frontier_operation_id=str(operation_id),
                    )
        except psycopg.errors.UniqueViolation:
            # ADR SS9.5 A2(c): same Run-locked, status-checked fallback as
            # the Device allocator.
            return await self._resolve_allocation_after_unique_violation(
                table="server_operations",
                run_id=run_id,
                source_run_id=source_run_id,
                source_assistant_message_id=source_assistant_message_id,
                source_declaration_index=source_declaration_index,
            )

    async def mark_chat_run_running(self, *, run_id: UUID) -> ChatRunRecord | None:
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET status = 'running',
                started_at = COALESCE(started_at, now()),
                updated_at = now()
            WHERE id = %s
            RETURNING {_chat_run_returning_columns()}
            """,
            (run_id,),
        )

    async def finalize_chat_run(
        self,
        *,
        run_id: UUID,
        terminal_reason: str,
        message: FinalizerMessage | None = None,
        outcome: str | None = None,
        outcome_summary: str | None = None,
        error: str | None = None,
        failure_reason: str | None = None,
        allowed_from: tuple[str, ...] = ("running",),
        final_report_artifact_id: str | None = None,
        executor_cancelled: bool = False,
        completion_epilogue_state: str | None = None,
        completion_epilogue_detail: str | None = None,
        _test_seam_before_update=None,
    ) -> ChatRunRecord | None:
        """Run Completion Contract ADR SS10.2/SS18.1: the ONE transactional
        terminal primitive of the Run Finalizer for ONE Run. Every terminal
        write in the backend -- this method, `cancel_waiting_run` and the
        restart sweep -- goes through the single in-transaction step
        `_terminalize`; there is no other terminal SQL writer.

        ONE PostgreSQL transaction: `SELECT ... FOR UPDATE` of the Run row ->
        guard (`status IN (allowed_from) AND terminal_reason IS NULL`) ->
        INSERT the assistant message (when given) -> `UPDATE chats.updated_at`
        -> the terminal `UPDATE chat_runs` with EVERY terminal field at once
        (status, typed reason, the diagnostic mirrors, the report reference and
        the notification intent). When the guard does not hold the transaction
        rolls back -- including the message -- and this returns `None` ("lost
        the race"): nothing was written and the caller must compensate only
        what it created for this attempt (SS10.5).

        `terminal_reason` decides everything else: its group fixes `status`
        (success / normal end -> `completed`, failure -> `failed`, SS8.3); a
        success settlement REQUIRES `final_report_artifact_id` and writes the
        durable notification intent `pending` in the same statement (SS9, SS14.3).
        `failure_reason` / `executor_*` are the SS8.4 diagnostic mirrors; they
        are derived from `terminal_reason`, never the other way round.
        """
        if terminal_reason not in ALL_TERMINAL_REASONS:
            raise ValueError(f"Unknown terminal_reason {terminal_reason!r}.")
        status = terminal_status_for_reason(terminal_reason)
        is_success = terminal_reason in TERMINAL_REASONS_SUCCESS
        if is_success and not final_report_artifact_id:
            raise ValueError("A success settlement requires final_report_artifact_id (ADR SS9).")
        if not is_success and final_report_artifact_id:
            raise ValueError("Only a success settlement may carry final_report_artifact_id (ADR SS8.6).")

        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    return await self._terminalize(
                        cursor,
                        run_id=run_id,
                        terminal_reason=terminal_reason,
                        message=message,
                        outcome=outcome,
                        outcome_summary=outcome_summary,
                        error=error,
                        failure_reason=failure_reason,
                        allowed_from=allowed_from,
                        final_report_artifact_id=final_report_artifact_id,
                        executor_cancelled=executor_cancelled,
                        completion_epilogue_state=completion_epilogue_state,
                        completion_epilogue_detail=completion_epilogue_detail,
                        _test_seam_before_update=_test_seam_before_update,
                    )
        except _FinalizationLost:
            return None

    async def _terminalize(
        self,
        cursor,
        *,
        run_id: UUID,
        terminal_reason: str,
        message: FinalizerMessage | None,
        outcome: str | None,
        outcome_summary: str | None,
        error: str | None,
        failure_reason: str | None,
        allowed_from: tuple[str, ...],
        final_report_artifact_id: str | None,
        executor_cancelled: bool,
        completion_epilogue_state: str | None,
        completion_epilogue_detail: str | None,
        _test_seam_before_update=None,
    ) -> ChatRunRecord:
        """The one in-transaction terminal-settlement step (ADR SS10.2/SS18.1):
        the ONLY code in the backend that writes `status IN ('completed',
        'failed')` / `terminal_reason` of a Chat Run. It runs on the CALLER's
        cursor/transaction so every disposition composes it with its own
        atomic work -- `finalize_chat_run` (one Run), `cancel_waiting_run`
        (PEO rows locked and cancelled in the same transaction) and
        `reconcile_interrupted_chat_runs` (the restart sweep). Raises
        `_FinalizationLost` when the guard (`status IN allowed_from AND
        terminal_reason IS NULL`) does not hold; the caller's transaction then
        decides how to roll back."""
        status = terminal_status_for_reason(terminal_reason)
        is_success = terminal_reason in TERMINAL_REASONS_SUCCESS
        await cursor.execute(
            "SELECT status, terminal_reason, chat_id FROM chat_runs WHERE id = %s FOR UPDATE",
            (run_id,),
        )
        locked = await cursor.fetchone()
        if (
            locked is None
            or locked["status"] not in allowed_from
            or locked["terminal_reason"] is not None
        ):
            raise _FinalizationLost()
        if _test_seam_before_update is not None:
            await _test_seam_before_update()
        if message is not None:
            await cursor.execute(
                """
                INSERT INTO messages
                    (id, chat_id, role, content, attachments, actionable, artifacts, tool_invocations)
                VALUES (%s, %s, 'assistant', %s, %s, %s, %s, %s)
                """,
                (
                    message.message_id,
                    message.chat_id,
                    message.content,
                    Jsonb([]),
                    message.actionable,
                    Jsonb([artifact.model_dump() for artifact in message.artifacts]),
                    Jsonb([reference.model_dump() for reference in message.tool_invocations]),
                ),
            )
            await cursor.execute(
                "UPDATE chats SET updated_at = now() WHERE id = %s", (message.chat_id,)
            )
        mirror = failure_reason_mirror(terminal_reason) if status == "failed" else None
        await cursor.execute(
            f"""
            UPDATE chat_runs
            SET status = %s,
                terminal_reason = %s,
                assistant_message_id = CASE WHEN %s THEN %s ELSE assistant_message_id END,
                error = CASE WHEN %s THEN %s ELSE error END,
                outcome = CASE WHEN %s THEN %s ELSE outcome END,
                outcome_summary = CASE WHEN %s THEN %s ELSE outcome_summary END,
                failure_reason = COALESCE(chat_runs.failure_reason, %s),
                executor_timed_out = CASE WHEN %s THEN true ELSE executor_timed_out END,
                executor_cancelled = CASE WHEN %s THEN true ELSE executor_cancelled END,
                executor_interrupted_by_restart = CASE WHEN %s THEN true ELSE executor_interrupted_by_restart END,
                current_tool_continuation_message_id = CASE
                    WHEN %s THEN NULL ELSE current_tool_continuation_message_id END,
                completion_epilogue_state = COALESCE(%s, completion_epilogue_state),
                completion_epilogue_detail = COALESCE(%s, completion_epilogue_detail),
                final_report_artifact_id = %s,
                completion_notification_state = %s,
                completion_notification_updated_at = CASE WHEN %s THEN now() ELSE NULL END,
                completed_at = now(),
                updated_at = now()
            WHERE id = %s AND status = ANY(%s) AND terminal_reason IS NULL
            RETURNING {_chat_run_returning_columns()}
            """,
            (
                status,
                terminal_reason,
                status == "completed" and message is not None,
                message.message_id if message is not None else None,
                status == "failed",
                error,
                status == "completed",
                outcome,
                status == "completed",
                outcome_summary,
                failure_reason if failure_reason is not None else mirror,
                terminal_reason == "timeout",
                terminal_reason == "cancelled" or executor_cancelled,
                terminal_reason == "interrupted_by_restart",
                status == "completed",
                completion_epilogue_state,
                completion_epilogue_detail,
                final_report_artifact_id if is_success else None,
                NOTIFICATION_PENDING if is_success else None,
                is_success,
                run_id,
                list(allowed_from),
            ),
        )
        row = await cursor.fetchone()
        if row is None:
            raise _FinalizationLost()
        return _chat_run_from_row(row)

    async def fail_chat_run_guarded(
        self,
        *,
        run_id: UUID,
        error: str,
        failure_reason: str | None = None,
        executor_cancelled: bool = False,
        allowed_from: tuple[str, ...] = ("queued", "running"),
        # Role Completion Reporting Epilogue ADR SS6.11/SS6.12 (narrowed by
        # Run Completion Contract ADR SS8.5/SS13.6): the declaration-turn
        # state written in the SAME guarded terminal write as `status =
        # 'failed'`.
        completion_epilogue_state: str | None = None,
        completion_epilogue_detail: str | None = None,
        # Run Completion Contract ADR SS8.2: the typed terminal reason. When
        # omitted it is derived from the facts the caller already passes
        # (`terminal_reason_for_failure`); an unclassifiable failure is
        # `internal_error`.
        terminal_reason: str | None = None,
        executor_timed_out: bool = False,
        # SS10.7/SS11.5: an optional assistant message committed in the SAME
        # transaction as the failure (precedent: a tool result recorded but
        # the agent could not continue; `final_report_persist_failed` keeping
        # the full reply). Never given `assistant_message_id`: a failed Run
        # has no assistant_message_id.
        message: FinalizerMessage | None = None,
    ) -> ChatRunRecord | None:
        """The failure disposition of the Run Finalizer (ADR SS10.1/SS10.7):
        a status-guarded terminal write -- the only failure writer; the former
        unguarded `fail_chat_run()` no longer exists (SS18.1, D5). Returns
        `None`, writing nothing (not even `message`), when the Run is not in
        `allowed_from` or already carries a terminal reason, so at most one
        terminal write ever takes effect and the caller publishes a lifecycle
        event only when this returns a row. `allowed_from` defaults to
        `('queued', 'running')`; the startup boundary-recovery paths and the
        cancel-of-a-paused-Run path pass a set that also includes
        `'waiting_for_human_approval'`.
        """
        reason = terminal_reason or terminal_reason_for_failure(
            failure_reason=failure_reason,
            executor_cancelled=executor_cancelled,
            executor_timed_out=executor_timed_out,
        )
        if terminal_status_for_reason(reason) != "failed":
            raise ValueError(f"fail_chat_run_guarded() needs a failure terminal_reason, got {reason!r}.")
        return await self.finalize_chat_run(
            run_id=run_id,
            terminal_reason=reason,
            message=message,
            error=error,
            failure_reason=failure_reason,
            allowed_from=allowed_from,
            executor_cancelled=executor_cancelled,
            completion_epilogue_state=completion_epilogue_state,
            completion_epilogue_detail=completion_epilogue_detail,
        )

    # -- backend-owned completion notification (Run Completion Contract ADR SS14) --

    async def claim_completion_notification_initiation(self, *, run_id: UUID) -> ChatRunRecord | None:
        """SS14.3/SS14.4/SS18.2: the single, durable `pending -> initiating`
        compare-and-set, with `attempts += 1`, committed BEFORE any external
        call. Only the caller whose UPDATE matches a row may contact Telegram;
        two dispatchers (live task + recovery) can never both initiate."""
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET completion_notification_state = '{NOTIFICATION_INITIATING}',
                completion_notification_attempts = completion_notification_attempts + 1,
                completion_notification_detail = NULL,
                completion_notification_updated_at = now(),
                updated_at = now()
            WHERE id = %s AND completion_notification_state = '{NOTIFICATION_PENDING}'
            RETURNING {_chat_run_returning_columns()}
            """,
            (run_id,),
        )

    async def record_completion_notification_result(
        self, *, run_id: UUID, state: str, detail: str | None
    ) -> ChatRunRecord | None:
        """SS14.3: `initiating -> sent | failed | unknown` (terminal for the
        notification) or `initiating -> pending` (only when the attempt was
        DEFINITELY not sent, and the caller checked the attempt limit). A
        guarded CAS: it only matches while the state is still `initiating`."""
        if state not in (NOTIFICATION_SENT, NOTIFICATION_FAILED, NOTIFICATION_UNKNOWN, NOTIFICATION_PENDING):
            raise ValueError(f"Invalid completion notification result state {state!r}.")
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET completion_notification_state = %s,
                completion_notification_detail = %s,
                completion_notification_updated_at = now(),
                updated_at = now()
            WHERE id = %s AND completion_notification_state = '{NOTIFICATION_INITIATING}'
            RETURNING {_chat_run_returning_columns()}
            """,
            (state, detail, run_id),
        )

    async def list_completion_notification_runs(self, state: str) -> list[ChatRunRecord]:
        """SS17: every Run whose notification is at `state`, from durable
        state only (startup recovery: `pending` -> dispatch)."""
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    SELECT {_chat_run_returning_columns()}
                    FROM chat_runs
                    WHERE completion_notification_state = %s
                    ORDER BY created_at ASC, id ASC
                    """,
                    (state,),
                )
                return [_chat_run_from_row(row) for row in await cursor.fetchall()]

    async def mark_initiating_completion_notifications_unknown(self) -> list[UUID]:
        """SS15.3/SS17 (windows 4-5): at startup, every notification left
        `initiating` by a dead process becomes `unknown` -- WITHOUT a resend,
        even though the message may in fact never have left. A deliberate cost
        of never duplicating. Returns the affected Run ids."""
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    f"""
                    UPDATE chat_runs
                    SET completion_notification_state = '{NOTIFICATION_UNKNOWN}',
                        completion_notification_detail = '{NOTIFICATION_DETAIL_INTERRUPTED_BY_RESTART}',
                        completion_notification_updated_at = now(),
                        updated_at = now()
                    WHERE completion_notification_state = '{NOTIFICATION_INITIATING}'
                    RETURNING id
                    """
                )
                return [row[0] for row in await cursor.fetchall()]

    async def read_chat_run_status(self, run_id: UUID) -> str | None:
        """PEO Enforcement Foundation SS5.6 continuation cancellation fence:
        a cheap single-row status read against durable state. The
        continuation path treats this as authoritative at Checkpoint 1
        (pre-`chat_run_tasks` registration) and Checkpoint 2
        (pre-`create_subprocess_exec`).
        """
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute("SELECT status FROM chat_runs WHERE id = %s", (run_id,))
                row = await cursor.fetchone()
                return None if row is None else row[0]

    async def claim_continuation(self, *, run_id: UUID) -> ChatRunRecord | None:
        """PEO Enforcement Foundation SS5.6: the single-flight continuation
        claim -- a compare-and-set `waiting_for_human_approval -> running`.
        Exactly one caller (an Approve handler, a Reject handler, or the
        restart-recovery routine) wins this per pause; the winner
        dispatches the continuation, a loser (no row returned) does
        nothing further.
        """
        # Plan Reject Terminalization ADR SS8.4: fail-closed INSIDE the
        # UPDATE. A Run whose CURRENT boundary already holds a `rejected`
        # Plan-PEO (legacy data created before B3, or a future caller) is
        # never resumed; it stays `waiting` and the operator ends it with
        # the existing Stop.
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET status = 'running', updated_at = now()
            WHERE id = %s AND status = 'waiting_for_human_approval'
              AND NOT EXISTS (
                  SELECT 1 FROM pending_external_operations AS p
                  WHERE p.run_id = chat_runs.id
                    AND p.message_id = chat_runs.current_approval_boundary_message_id
                    AND p.state = 'rejected'
                    AND {plan_peo_pairs_sql_condition('p')}
              )
            RETURNING {_chat_run_returning_columns()}
            """,
            (run_id,),
        )

    async def earlier_active_run_exists(
        self,
        *,
        chat_id: UUID,
        run_id: UUID,
        run_created_at: datetime,
    ) -> bool:
        """PEO Enforcement Foundation SS8.2: the durable, restart-surviving
        same-Chat FIFO predicate. Returns True iff some *other* run in the
        same Chat is non-terminal (`queued`/`running`/
        `waiting_for_human_approval`) and orders strictly before this run
        by the deterministic `(created_at, id)` tuple. The runner MUST
        proceed only when this returns False, re-checked immediately
        before `create_subprocess_exec`. A `waiting_for_human_approval`
        run is by construction the earliest non-terminal run in its Chat,
        so its own continuation turn always finds this False.
        """
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT 1
                    FROM chat_runs AS earlier
                    WHERE earlier.chat_id = %s
                      AND earlier.id <> %s
                      AND earlier.status IN ('queued', 'running', 'waiting_for_human_approval')
                      AND (earlier.created_at, earlier.id) < (%s, %s)
                    LIMIT 1
                    """,
                    (chat_id, run_id, run_created_at, run_id),
                )
                return await cursor.fetchone() is not None

    async def get_immediate_predecessor_run(self, *, run_id: UUID) -> ChatRunRecord | None:
        """Plan Reject Terminalization ADR SS12.3: the Run that directly
        precedes `run_id` in its Chat by the durable `(created_at, id)` order
        (the same order the FIFO predicate uses) -- independent of
        `continuation_of_run_id` and of any native-session candidate.
        Read-only; `None` when the Run is the Chat's first or does not exist."""
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    SELECT {_chat_run_returning_columns()}
                    FROM chat_runs
                    WHERE id = (
                        SELECT p.id
                        FROM chat_runs AS p
                        JOIN chat_runs AS r ON r.id = %s
                        WHERE p.chat_id = r.chat_id
                          AND p.id <> r.id
                          AND (p.created_at, p.id) < (r.created_at, r.id)
                        ORDER BY p.created_at DESC, p.id DESC
                        LIMIT 1
                    )
                    """,
                    (run_id,),
                )
                row = await cursor.fetchone()
                return _chat_run_from_row(row) if row is not None else None

    async def list_chat_runs_by_status(self, status: str) -> list[ChatRunRecord]:
        """PEO Enforcement Foundation SS5.21: restart-recovery reads every
        `waiting_for_human_approval` row (and, separately, every `running`
        row) purely from durable Postgres state -- no EventBus, no
        `chat_run_tasks`.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    SELECT {_chat_run_returning_columns()}
                    FROM chat_runs
                    WHERE status = %s
                    ORDER BY created_at ASC, id ASC
                    """,
                    (status,),
                )
                return [_chat_run_from_row(row) for row in await cursor.fetchall()]

    async def publish_immediate_continuation_boundary(
        self,
        *,
        run_id: UUID,
        chat_id: UUID,
        assistant_message_id: UUID,
        content: str,
        actionable: bool,
        artifacts: list[ArtifactReference],
        tool_invocations: list[ToolInvocationReference],
        device_verification_events: list[dict] | None = None,
        _test_seam_before_publication=None,
    ) -> ChatRunRecord | None:
        """Agent Tool Continuation Lifecycle
        (docs/decisions/agent-tool-continuation-lifecycle-adr.md SS5.9.1):
        publish an Immediate Continuation Boundary as ONE store-level
        method opening exactly ONE PostgreSQL transaction -- the exact
        `publish_approval_boundary()` precedent. Atomically, committed
        once:

        1. INSERT the assistant `messages` row for the turn (with its
           `tool_invocations` JSONB, exactly the shape `add_message`
           writes);
        2. UPDATE chats SET updated_at = now();
        3. replay `device_verification_events` in declaration order against
           this Run's current `chat_runs` generation cursors (SS5.13a.3
           left-fold): `evidence` -> required += 1;
           `record` -> satisfied = required (at that point) + outcome;
        4. SET `current_tool_continuation_message_id = <that message id>`,
           `tool_continuation_resume_dispatched = false`, and the replayed
           `(required, satisfied, outcome)`;

        guarded `WHERE chat_runs.id = :run_id AND status = 'running'`. If
        the guard matches no row (the run raced to terminal), the whole
        transaction rolls back and this returns None -- no message, no
        marker, no counter change persists.

        Implementation MUST NOT be satisfied by composing the existing
        independently-committing store calls (SS5.9.1).
        """
        events = device_verification_events or []
        attachment_payload: list[object] = []
        artifact_payload = [artifact.model_dump() for artifact in artifacts]
        tool_invocation_payload = [reference.model_dump() for reference in tool_invocations]
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        SELECT status,
                               device_verification_required_generation AS req,
                               device_verification_satisfied_generation AS sat,
                               device_verification_outcome AS outcome
                        FROM chat_runs WHERE id = %s FOR UPDATE
                        """,
                        (run_id,),
                    )
                    current = await cursor.fetchone()
                    if current is None or current["status"] != "running":
                        raise _ApprovalBoundaryPublicationLost()
                    required, satisfied, outcome = _replay_device_verification_events(
                        events, current["req"], current["sat"], current["outcome"]
                    )
                    await cursor.execute(
                        """
                        INSERT INTO messages
                            (id, chat_id, role, content, attachments, actionable, artifacts, tool_invocations)
                        VALUES (%s, %s, 'assistant', %s, %s, %s, %s, %s)
                        """,
                        (
                            assistant_message_id,
                            chat_id,
                            content,
                            Jsonb(attachment_payload),
                            actionable,
                            Jsonb(artifact_payload),
                            Jsonb(tool_invocation_payload),
                        ),
                    )
                    await cursor.execute(
                        "UPDATE chats SET updated_at = now() WHERE id = %s", (chat_id,)
                    )
                    if _test_seam_before_publication is not None:
                        await _test_seam_before_publication()
                    await cursor.execute(
                        f"""
                        UPDATE chat_runs
                        SET current_tool_continuation_message_id = %s,
                            tool_continuation_resume_dispatched = false,
                            device_verification_required_generation = %s,
                            device_verification_satisfied_generation = %s,
                            device_verification_outcome = %s,
                            updated_at = now()
                        WHERE id = %s AND status = 'running'
                        RETURNING {_chat_run_returning_columns()}
                        """,
                        (assistant_message_id, required, satisfied, outcome, run_id),
                    )
                    row = await cursor.fetchone()
                    if row is None:
                        raise _ApprovalBoundaryPublicationLost()
                    return _chat_run_from_row(row)
        except _ApprovalBoundaryPublicationLost:
            return None

    async def publish_completion_epilogue_ready(
        self,
        *,
        run_id: UUID,
        chat_id: UUID,
        message_id: UUID,
        content: str,
        actionable: bool,
        artifacts: list[ArtifactReference],
        tool_invocations: list[ToolInvocationReference],
        # Run Completion Contract ADR SS13.1: the fixed, machine-formed tokens
        # of what the Completion Declaration Turn is asked to obtain
        # (`missing_report` / `missing_outcome`), committed in the same
        # transaction as `ready`. Never agent text.
        detail: str | None = None,
    ) -> ChatRunRecord | None:
        """Role Completion Reporting Epilogue
        (docs/decisions/role-completion-reporting-epilogue-adr.md SS6.3
        step 5 / SS6.6 step 1): the exact `publish_immediate_continuation_
        boundary()` precedent, applied to the completion-epilogue path --
        ONE store-level method, ONE PostgreSQL transaction, atomically:

        1. INSERT the assistant `messages` row for the turn-candidate
           (intermediate -- it does NOT get `chat_runs.assistant_message_id`,
           exactly like an Immediate Continuation Boundary message);
        2. UPDATE chats SET updated_at = now();
        3. SET `chat_runs.completion_epilogue_state = 'ready'`.

        Guarded `WHERE chat_runs.id = :run_id AND status = 'running'`. If
        the guard matches no row (the run raced to a terminal state), the
        whole transaction rolls back and this returns None -- no message,
        no state change persists.
        """
        attachment_payload: list[object] = []
        artifact_payload = [artifact.model_dump() for artifact in artifacts]
        tool_invocation_payload = [reference.model_dump() for reference in tool_invocations]
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        "SELECT status FROM chat_runs WHERE id = %s FOR UPDATE", (run_id,)
                    )
                    current = await cursor.fetchone()
                    if current is None or current["status"] != "running":
                        raise _ApprovalBoundaryPublicationLost()
                    await cursor.execute(
                        """
                        INSERT INTO messages
                            (id, chat_id, role, content, attachments, actionable, artifacts, tool_invocations)
                        VALUES (%s, %s, 'assistant', %s, %s, %s, %s, %s)
                        """,
                        (
                            message_id,
                            chat_id,
                            content,
                            Jsonb(attachment_payload),
                            actionable,
                            Jsonb(artifact_payload),
                            Jsonb(tool_invocation_payload),
                        ),
                    )
                    await cursor.execute(
                        "UPDATE chats SET updated_at = now() WHERE id = %s", (chat_id,)
                    )
                    await cursor.execute(
                        f"""
                        UPDATE chat_runs
                        SET completion_epilogue_state = 'ready',
                            completion_epilogue_detail = %s,
                            updated_at = now()
                        WHERE id = %s AND status = 'running'
                        RETURNING {_chat_run_returning_columns()}
                        """,
                        (detail, run_id),
                    )
                    row = await cursor.fetchone()
                    if row is None:
                        raise _ApprovalBoundaryPublicationLost()
                    return _chat_run_from_row(row)
        except _ApprovalBoundaryPublicationLost:
            return None

    async def claim_completion_epilogue(self, *, run_id: UUID) -> ChatRunRecord | None:
        """Role Completion Reporting Epilogue ADR SS6.6 step 2 (Revision 1
        Finding 2): the single, atomic, guarded compare-and-swap
        `ready -> claimed` -- the exact same single-flight CAS pattern
        `claim_continuation()` already implements for PEO/tool-continuation
        resume, applied to this state machine's own two columns. Only the
        caller whose UPDATE matches exactly one row may dispatch the
        Completion Epilogue Continuation Turn; every other concurrent
        caller (0 rows matched) does nothing further. This is the one
        durable point after which no `ready` state is ever created again
        for this Run (SS6.11.3).
        """
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET completion_epilogue_state = 'claimed',
                completion_epilogue_claimed_at = now(),
                updated_at = now()
            WHERE id = %s AND status = 'running' AND completion_epilogue_state = 'ready'
            RETURNING {_chat_run_returning_columns()}
            """,
            (run_id,),
        )

    async def list_completion_epilogue_runs(self, state: str) -> list[ChatRunRecord]:
        """Role Completion Reporting Epilogue ADR SS6.12: every `running`
        row currently at the given `completion_epilogue_state` -- used by
        restart recovery to find orphaned `ready` rows (safe to retry the
        claim) and orphaned `claimed` rows (fail closed to
        `unknown_outcome`). Driven entirely from durable Postgres state.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    SELECT {_chat_run_returning_columns()}
                    FROM chat_runs
                    WHERE status = 'running' AND completion_epilogue_state = %s
                    ORDER BY created_at ASC, id ASC
                    """,
                    (state,),
                )
                return [_chat_run_from_row(row) for row in await cursor.fetchall()]

    async def claim_tool_continuation_resume(
        self, *, run_id: UUID, marker_message_id: UUID, c_effective: int
    ) -> ChatRunRecord | None:
        """Agent Tool Continuation Lifecycle ADR SS5.9.2: the single-flight
        resume-claim transaction -- ONE guarded `UPDATE ... RETURNING`.
        Sets `tool_continuation_resume_dispatched = true` and increments
        `tool_continuation_turns_used` by exactly 1 (the SS5.5.1 unit is
        consumed HERE, before `create_subprocess_exec`). The
        `tool_continuation_turns_used < :c_effective` predicate is where
        SS5.5.2 Ceiling A is enforced. A caller that gets no row does
        nothing further (a claim that fails only on the ceiling predicate
        routes to the SS5.5.7 forced-final path).
        """
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET tool_continuation_resume_dispatched = true,
                tool_continuation_turns_used = tool_continuation_turns_used + 1,
                updated_at = now()
            WHERE id = %s
              AND status = 'running'
              AND current_tool_continuation_message_id = %s
              AND tool_continuation_resume_dispatched = false
              AND tool_continuation_turns_used < %s
            RETURNING {_chat_run_returning_columns()}
            """,
            (run_id, marker_message_id, c_effective),
        )

    async def claim_tool_continuation_forced_final(
        self, *, run_id: UUID, marker_message_id: UUID
    ) -> ChatRunRecord | None:
        """Agent Tool Continuation Lifecycle ADR SS5.5.7: the analogous
        single-flight claim for the ONE reserved forced-final resume,
        guarded on `tool_continuation_forced_final_used = false` instead of
        the turns-used ceiling. Does NOT touch `tool_continuation_turns_used`.
        """
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET tool_continuation_forced_final_used = true,
                tool_continuation_resume_dispatched = true,
                updated_at = now()
            WHERE id = %s
              AND status = 'running'
              AND current_tool_continuation_message_id = %s
              AND tool_continuation_forced_final_used = false
            RETURNING {_chat_run_returning_columns()}
            """,
            (run_id, marker_message_id),
        )

    async def publish_approval_boundary(
        self,
        *,
        run_id: UUID,
        chat_id: UUID,
        assistant_message_id: UUID,
        content: str,
        actionable: bool,
        artifacts: list[ArtifactReference],
        tool_invocations: list[ToolInvocationReference],
        external_operations: list[dict[str, object]],
        device_verification_events: list[dict] | None = None,
        _test_seam_before_publication=None,
    ) -> ChatRunRecord | None:
        """PEO Enforcement Foundation SS5.4a (closes Blocker 1): publish a
        new approval boundary as ONE store-level transaction across
        `messages`, `pending_external_operations`, and `chat_runs`.
        Atomically:

        1. INSERT the assistant message for the provider turn;
        2. INSERT every boundary PEO (state `prepared`, `(run_id,
           message_id)`), from the already-validated/resolved specs;
        3. SET `chat_runs.current_approval_boundary_message_id`;
        4. transition `running -> waiting_for_human_approval`, guarded
           `WHERE id = :run_id AND status = 'running'`.

        Before COMMIT none of the four effects is durable -- in particular
        no boundary PEO row exists, so `GET /pending` omits it and
        approve/reject return 404. If step 4 matches no row (the run raced
        to a terminal state), the whole transaction rolls back and this
        returns None -- no message, no PEO, no boundary pointer persists.
        `finalize_chat_run()` is never called on this path.
        """
        attachment_payload: list[object] = []
        artifact_payload = [artifact.model_dump() for artifact in artifacts]
        tool_invocation_payload = [reference.model_dump() for reference in tool_invocations]
        created_at = datetime.now(UTC)
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        INSERT INTO messages
                            (id, chat_id, role, content, attachments, actionable, artifacts, tool_invocations)
                        VALUES (%s, %s, 'assistant', %s, %s, %s, %s, %s)
                        """,
                        (
                            assistant_message_id,
                            chat_id,
                            content,
                            Jsonb(attachment_payload),
                            actionable,
                            Jsonb(artifact_payload),
                            Jsonb(tool_invocation_payload),
                        ),
                    )
                    await cursor.execute(
                        "UPDATE chats SET updated_at = now() WHERE id = %s",
                        (chat_id,),
                    )
                    for spec in external_operations:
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
                            """,
                            (
                                UUID(str(spec["operation_id"])),
                                spec["project_id"],
                                spec["workspace_id"],
                                chat_id,
                                assistant_message_id,
                                spec["local_seq"],
                                run_id,
                                spec["agent_id"],
                                spec["tool_id"],
                                spec["action"],
                                Jsonb(spec["params"]),
                                spec["artifact_id"],
                                spec["resolved_destination"],
                                # Server Connections / Target Registry Phase 2
                                # ADR §5.20.3.2 step 6 / §14.2: persisted in
                                # the SAME atomic transaction as the PEO row.
                                Jsonb(spec["approval_binding"])
                                if spec.get("approval_binding") is not None
                                else None,
                                created_at,
                            ),
                        )
                    # SS14 N (Blocker 3): test-only fault-injection seam --
                    # every PEO INSERT above has run, the final publication
                    # UPDATE below has not, nothing is committed. A raise
                    # here exits the `async with` with an exception, so the
                    # connection rolls back the whole transaction.
                    if _test_seam_before_publication is not None:
                        await _test_seam_before_publication()
                    # Agent Tool Continuation Lifecycle ADR SS5.7/SS5.13a.3:
                    # a mixed `human_peo` + result-bearing turn is published
                    # ONLY through this method (the Approval boundary
                    # dominates); the already-executed result-bearing
                    # entries of the same turn still advance the SS5.13a
                    # generation cursors, replayed in declaration order in
                    # THIS one transaction. `current_tool_continuation_message_id`
                    # is NOT written (SS5.7).
                    events = device_verification_events or []
                    dv_clause = ""
                    dv_params: tuple = ()
                    if events:
                        await cursor.execute(
                            """
                            SELECT device_verification_required_generation AS req,
                                   device_verification_satisfied_generation AS sat,
                                   device_verification_outcome AS outcome
                            FROM chat_runs WHERE id = %s
                            """,
                            (run_id,),
                        )
                        cur = await cursor.fetchone()
                        required, satisfied, outcome = _replay_device_verification_events(
                            events, cur["req"], cur["sat"], cur["outcome"]
                        )
                        dv_clause = (
                            ", device_verification_required_generation = %s"
                            ", device_verification_satisfied_generation = %s"
                            ", device_verification_outcome = %s"
                        )
                        dv_params = (required, satisfied, outcome)
                    await cursor.execute(
                        f"""
                        UPDATE chat_runs
                        SET current_approval_boundary_message_id = %s,
                            status = 'waiting_for_human_approval',
                            updated_at = now()
                            {dv_clause}
                        WHERE id = %s AND status = 'running'
                        RETURNING {_chat_run_returning_columns()}
                        """,
                        (assistant_message_id, *dv_params, run_id),
                    )
                    row = await cursor.fetchone()
                    if row is None:
                        raise _ApprovalBoundaryPublicationLost()
                    return _chat_run_from_row(row)
        except _ApprovalBoundaryPublicationLost:
            return None

    async def cancel_waiting_run(
        self,
        *,
        run_id: UUID,
        cancel_message: str,
        _test_seam_after_locks=None,
    ) -> tuple[bool, str | None, ChatRunRecord | None]:
        """PEO Enforcement Foundation SS5.7 (closes Blocker 3): the
        linearizable Cancel transaction for the `waiting_for_human_approval`
        branch only. One Postgres transaction that takes `FOR UPDATE` on
        the `chat_runs` row and every current-boundary PEO row, so a
        concurrent `approve()` / `reject()` / `claim_executing()` either
        already committed (Cancel sees the result) or blocks until Cancel
        commits and then finds its `WHERE` predicate no longer matches.

        Returns `(did_cancel, observed_status, record)`:
        - `did_cancel=True`  -> the transaction ran: not-yet-`executing`
          boundary PEOs are now `cancelled`, the run is `failed` +
          `executor_cancelled`; the caller publishes exactly one
          `"cancelled"` event and returns `record`.
        - `did_cancel=False` -> under the row lock the status was not
          `waiting_for_human_approval`; nothing was mutated. The caller
          re-dispatches on `observed_status` (never a 409, never a second
          event).
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT status, current_approval_boundary_message_id
                    FROM chat_runs WHERE id = %s FOR UPDATE
                    """,
                    (run_id,),
                )
                locked = await cursor.fetchone()
                if locked is None:
                    return (False, None, None)
                if locked["status"] != "waiting_for_human_approval":
                    return (False, locked["status"], None)

                boundary_message_id = locked["current_approval_boundary_message_id"]
                await cursor.execute(
                    """
                    SELECT id FROM pending_external_operations
                    WHERE run_id = %s AND message_id = %s
                    FOR UPDATE
                    """,
                    (run_id, boundary_message_id),
                )
                await cursor.fetchall()
                # SS14 P1-P4 (Blocker 3): test-only seam. The `chat_runs`
                # row lock and every current-boundary PEO row lock are now
                # held for the rest of this transaction; a concurrent
                # approve()/reject()/claim_executing() targeting one of
                # those rows blocks here until this transaction commits.
                if _test_seam_after_locks is not None:
                    await _test_seam_after_locks()
                await cursor.execute(
                    """
                    UPDATE pending_external_operations
                    SET state = 'cancelled', decided_at = now()
                    WHERE run_id = %s AND message_id = %s
                      AND state IN ('prepared', 'approved')
                    """,
                    (run_id, boundary_message_id),
                )
                # ONE authoritative terminal step, on THIS transaction: the PEO
                # rows above and the Run's terminal state commit (or roll
                # back) together.
                try:
                    record = await self._terminalize(
                        cursor,
                        run_id=run_id,
                        terminal_reason="cancelled",
                        message=None,
                        outcome=None,
                        outcome_summary=None,
                        error=cancel_message,
                        failure_reason=None,
                        allowed_from=("waiting_for_human_approval",),
                        final_report_artifact_id=None,
                        executor_cancelled=True,
                        completion_epilogue_state=None,
                        completion_epilogue_detail=None,
                    )
                except _FinalizationLost:
                    record = None
                return (True, "waiting_for_human_approval", record)

    async def reject_plan_and_terminalize(
        self,
        *,
        operation_id: UUID,
        _test_seam_after_locks=None,
        _test_seam_before_terminalize=None,
    ) -> PlanRejectResult:
        """Plan Reject Terminalization ADR SS8.2: the atomic Reject of a
        Plan-PEO of the Run's CURRENT approval boundary. ONE Postgres
        transaction:

          1. lock the `chat_runs` row FIRST, then every PEO of the boundary
             `ORDER BY local_seq` (`FOR UPDATE`) -- Run-first, so it
             serializes with `cancel_waiting_run`, `_terminalize` and the
             `set_active_managed_machine_plan` guard before any PEO row is
             touched;
          2. guard: Run `waiting_for_human_approval`, the PEO is a Plan-PEO of
             the current boundary and still `prepared`; otherwise NOTHING is
             mutated and the caller continues on the pre-existing Reject path
             (`not_applicable`);
          3. CAS `P: prepared -> rejected`;
          4. siblings `prepared|approved -> cancelled` (`decision` untouched);
             `executing` and every `executed_*|rejected|cancelled` row are
             left exactly as they are;
          5. `_terminalize(plan_rejected)` and the platform `system` message
             (fixed literal, chosen from the boundary state read under THESE
             locks) in the same transaction.

        Any exception rolls EVERYTHING back (PEO stay `prepared`, the Run
        stays `waiting`). Nothing outside the database is awaited here.
        """
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        SELECT run_id, message_id, tool_id, action
                        FROM pending_external_operations WHERE id = %s
                        """,
                        (operation_id,),
                    )
                    peo = await cursor.fetchone()
                    if peo is None or not is_plan_peo(peo["tool_id"], peo["action"]):
                        return PlanRejectResult(PLAN_REJECT_NOT_APPLICABLE)
                    run_id = peo["run_id"]
                    await cursor.execute(
                        """
                        SELECT status, chat_id, current_approval_boundary_message_id
                        FROM chat_runs WHERE id = %s FOR UPDATE
                        """,
                        (run_id,),
                    )
                    locked = await cursor.fetchone()
                    if (
                        locked is None
                        or locked["status"] != "waiting_for_human_approval"
                        or locked["current_approval_boundary_message_id"] != peo["message_id"]
                    ):
                        return PlanRejectResult(PLAN_REJECT_NOT_APPLICABLE)
                    boundary_message_id = peo["message_id"]
                    await cursor.execute(
                        """
                        SELECT id, state FROM pending_external_operations
                        WHERE run_id = %s AND message_id = %s
                        ORDER BY local_seq ASC
                        FOR UPDATE
                        """,
                        (run_id, boundary_message_id),
                    )
                    boundary_rows = await cursor.fetchall()
                    if _test_seam_after_locks is not None:
                        await _test_seam_after_locks()
                    own = next((row for row in boundary_rows if row["id"] == operation_id), None)
                    if own is None or own["state"] != "prepared":
                        return PlanRejectResult(PLAN_REJECT_NOT_APPLICABLE)
                    had_executing = any(row["state"] == "executing" for row in boundary_rows)

                    await cursor.execute(
                        """
                        UPDATE pending_external_operations
                        SET state = 'rejected', decision = 'rejected', decided_at = now()
                        WHERE id = %s AND state = 'prepared'
                        """,
                        (operation_id,),
                    )
                    if cursor.rowcount != 1:
                        raise _PlanRejectRollback()
                    await cursor.execute(
                        """
                        UPDATE pending_external_operations
                        SET state = 'cancelled', decided_at = now()
                        WHERE run_id = %s AND message_id = %s AND id <> %s
                          AND state IN ('prepared', 'approved')
                        """,
                        (run_id, boundary_message_id, operation_id),
                    )
                    if _test_seam_before_terminalize is not None:
                        await _test_seam_before_terminalize()
                    try:
                        record = await self._terminalize(
                            cursor,
                            run_id=run_id,
                            terminal_reason="plan_rejected",
                            message=None,
                            outcome=None,
                            outcome_summary=None,
                            error=None,
                            failure_reason=None,
                            allowed_from=("waiting_for_human_approval",),
                            final_report_artifact_id=None,
                            executor_cancelled=False,
                            completion_epilogue_state=None,
                            completion_epilogue_detail=None,
                        )
                    except _FinalizationLost:
                        raise _PlanRejectRollback() from None
                    await cursor.execute(
                        """
                        INSERT INTO messages
                            (id, chat_id, role, content, attachments, actionable, artifacts, tool_invocations)
                        VALUES (%s, %s, 'system', %s, %s, false, %s, %s)
                        """,
                        (
                            uuid4(),
                            locked["chat_id"],
                            PLAN_REJECTED_MESSAGE_WITH_EXECUTING if had_executing else PLAN_REJECTED_MESSAGE,
                            Jsonb([]),
                            Jsonb([]),
                            Jsonb([]),
                        ),
                    )
                    await cursor.execute(
                        "UPDATE chats SET updated_at = now() WHERE id = %s", (locked["chat_id"],)
                    )
                    return PlanRejectResult(
                        PLAN_REJECT_TERMINALIZED,
                        run=record,
                        boundary_message_id=boundary_message_id,
                        had_executing_sibling=had_executing,
                    )
        except _PlanRejectRollback as exc:
            # Unreachable under the held locks; if it ever happens the whole
            # transaction has rolled back, and falling through to the
            # pre-existing Reject path would reject the Plan-PEO WITHOUT
            # terminalizing the Run -- so surface it as a failure instead.
            raise RuntimeError("Plan Reject transaction aborted; nothing was changed.") from exc

    async def reconcile_interrupted_chat_runs(self) -> list[UUID]:
        """Diagnostics and Execution Event Persistence Foundation Phase 1
        (docs/decisions/diagnostics-execution-event-persistence-foundation-
        phase1-adr.md section 4.3): must be called exactly once,
        synchronously, during backend startup, after this store's own
        initialize() and before the application accepts any chat-related
        request -- callers must not rely on this method to create that
        ordering itself. Finalizes every `chat_runs` row a prior backend
        process left `'queued'`/`'running'` when it stopped existing; the
        underlying agent subprocess does not survive a backend restart
        either (see that ADR's section 2), so there is nothing left to
        resume. `failure_reason` is deliberately left untouched by this
        UPDATE -- it already reads `NULL` for every row this predicate can
        match (only the guarded failure disposition ever sets it, and only for an
        already-`'failed'` row), and reusing it here would be the first
        time it represented anything other than a self-reported executor
        error (see that ADR's section 4.3/Alternative G). Returns the ids
        of every row this call reconciled, so the caller can publish one
        `EventBus` event per row without a second query.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                # Agent Tool Continuation Lifecycle ADR SS5.9.3: carve out
                # every "marker non-NULL = the latest assistant message id
                # of its chat" row so it reaches
                # `_recover_interrupted_tool_continuations_after_backend_restart`
                # instead of being force-failed here -- structurally
                # identical to how PEO Enforcement carves out
                # `waiting_for_human_approval`. A NULL marker, or a stale
                # marker (!= latest assistant message), still goes through
                # this generic sweep unchanged (SS5.9.4 case 2 / the
                # existing sweep).
                # The candidate set is locked (`FOR UPDATE`) under the SAME
                # predicate as before, then each row is finalized through the
                # one authoritative `_terminalize` step in this transaction.
                await cursor.execute(
                    """
                    SELECT id FROM chat_runs
                    WHERE status IN ('queued', 'running')
                      AND terminal_reason IS NULL
                      AND NOT (
                        current_tool_continuation_message_id IS NOT NULL
                        AND current_tool_continuation_message_id = (
                            SELECT m.id FROM messages m
                            WHERE m.chat_id = chat_runs.chat_id AND m.role = 'assistant'
                            ORDER BY m.created_at DESC, m.id DESC
                            LIMIT 1
                        )
                      )
                      -- Role Completion Reporting Epilogue ADR SS6.12: a
                      -- `ready`/`claimed` row is handled by the dedicated
                      -- completion-epilogue restart-recovery pass, which
                      -- runs BEFORE this generic sweep -- carved out here
                      -- defensively so this sweep never force-fails a row
                      -- that pass just re-claimed and dispatched a live
                      -- background task for. `completion_epilogue_state
                      -- IS NULL` (every ordinary/historical row) must
                      -- still match this sweep -- `x IN (...)` on a NULL
                      -- column is SQL NULL, not false, so the NULL case is
                      -- named explicitly rather than relying on NOT(NULL).
                      AND (completion_epilogue_state IS NULL OR completion_epilogue_state NOT IN ('ready', 'claimed'))
                    ORDER BY created_at ASC, id ASC
                    FOR UPDATE
                    """
                )
                candidates = [row["id"] for row in await cursor.fetchall()]
                reconciled: list[UUID] = []
                for candidate_id in candidates:
                    try:
                        await self._terminalize(
                            cursor,
                            run_id=candidate_id,
                            terminal_reason="interrupted_by_restart",
                            message=None,
                            outcome=None,
                            outcome_summary=None,
                            error=CHAT_RUN_RECONCILIATION_ERROR_MESSAGE,
                            failure_reason=None,
                            allowed_from=("queued", "running"),
                            final_report_artifact_id=None,
                            executor_cancelled=False,
                            completion_epilogue_state=None,
                            completion_epilogue_detail=None,
                        )
                    except _FinalizationLost:
                        continue
                    reconciled.append(candidate_id)
                return reconciled

    async def list_tool_continuation_pending_runs(self) -> list[ChatRunRecord]:
        """Agent Tool Continuation Lifecycle ADR SS5.9.3: every `running`
        row whose `current_tool_continuation_message_id` is the latest
        assistant message id of its chat -- an Immediate Continuation
        Boundary was published but the loop did not reach a terminal state
        before the backend stopped. Driven entirely from durable Postgres
        state.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    SELECT {_chat_run_returning_columns()}
                    FROM chat_runs
                    WHERE status = 'running'
                      AND current_tool_continuation_message_id IS NOT NULL
                      AND current_tool_continuation_message_id = (
                          SELECT m.id FROM messages m
                          WHERE m.chat_id = chat_runs.chat_id AND m.role = 'assistant'
                          ORDER BY m.created_at DESC, m.id DESC
                          LIMIT 1
                      )
                    ORDER BY created_at ASC, id ASC
                    """
                )
                return [_chat_run_from_row(row) for row in await cursor.fetchall()]

    async def get_chat_run(self, run_id: UUID) -> ChatRunRecord | None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""
                    SELECT {_chat_run_returning_columns()}
                    FROM chat_runs
                    WHERE id = %s
                    """,
                    (run_id,),
                )
                row = await cursor.fetchone()
                return _chat_run_from_row(row) if row is not None else None

    async def update_chat_run_diagnostics(
        self,
        *,
        run_id: UUID,
        executor_started_at: datetime | None,
        executor_completed_at: datetime | None,
        executor_duration_ms: int | None,
        executor_timeout_seconds: int | None,
        executor_timed_out: bool,
        executor_exit_code: int | None,
        executor_error: str | None,
        stdout_tail: str,
        stderr_tail: str,
        git_status_before: str,
        git_diff_stat_before: str,
        git_changed_files_before: list[str],
        git_status_after: str,
        git_diff_stat_after: str,
        git_changed_files_after: list[str],
        working_tree_changed: bool,
        changed_after_failure: bool,
        # Chat Run Cancellation Foundation Phase 1 (state model only):
        # optional, defaults to None so the one existing call site
        # (main.py's _persist_codex_run_diagnostics) is unaffected and
        # keeps writing NULL, exactly as it already does today.
        executor_cancelled: bool | None = None,
        # Execution Continuity Foundation Phase 2 (docs/decisions/
        # execution-continuity-foundation-adr.md SS4.2/SS9): optional,
        # defaults to None so every non-Codex call site is unaffected.
        # Populated only by the Codex path (main.py's
        # _persist_codex_run_diagnostics), and only when CodexRunner
        # actually captured a native session id -- attempted on both the
        # successful-reply path and the structured-failure path, so
        # metadata from a native session Codex created just before a
        # later failure is not silently lost (ADR's "partial Codex
        # failure after session creation" scenario).
        native_session_id: str | None = None,
        native_session_provider: str | None = None,
        native_session_workspace_path: str | None = None,
    ) -> ChatRunRecord | None:
        return await self._update_chat_run(
            f"""
            UPDATE chat_runs
            SET executor_started_at = %s,
                executor_completed_at = %s,
                executor_duration_ms = %s,
                executor_timeout_seconds = %s,
                executor_timed_out = %s,
                executor_cancelled = %s,
                executor_exit_code = %s,
                executor_error = %s,
                stdout_tail = %s,
                stderr_tail = %s,
                git_status_before = %s,
                git_diff_stat_before = %s,
                git_changed_files_before = %s,
                git_status_after = %s,
                git_diff_stat_after = %s,
                git_changed_files_after = %s,
                working_tree_changed = %s,
                changed_after_failure = %s,
                native_session_id = %s,
                native_session_provider = %s,
                native_session_workspace_path = %s,
                updated_at = now()
            WHERE id = %s
            RETURNING {_chat_run_returning_columns()}
            """,
            (
                executor_started_at,
                executor_completed_at,
                executor_duration_ms,
                executor_timeout_seconds,
                executor_timed_out,
                executor_cancelled,
                executor_exit_code,
                executor_error,
                stdout_tail,
                stderr_tail,
                git_status_before,
                git_diff_stat_before,
                Jsonb(git_changed_files_before),
                git_status_after,
                git_diff_stat_after,
                Jsonb(git_changed_files_after),
                working_tree_changed,
                changed_after_failure,
                native_session_id,
                native_session_provider,
                native_session_workspace_path,
                run_id,
            ),
        )

    async def _update_chat_run(self, query: str, params: tuple[object, ...]) -> ChatRunRecord | None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, params)
                row = await cursor.fetchone()
                return _chat_run_from_row(row) if row is not None else None

    async def maybe_auto_title_chat(self, *, chat_id: UUID, first_user_message: str) -> None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT title_manually_edited, title_auto_generated
                    FROM chats
                    WHERE id = %s
                    """,
                    (chat_id,),
                )
                chat = await cursor.fetchone()
                if chat is None or chat["title_manually_edited"] or chat["title_auto_generated"]:
                    return

                await cursor.execute(
                    """
                    SELECT role
                    FROM messages
                    WHERE chat_id = %s
                    ORDER BY created_at ASC
                    """,
                    (chat_id,),
                )
                roles = [row["role"] for row in await cursor.fetchall()]
                if roles != ["user", "assistant"]:
                    return

                await cursor.execute(
                    """
                    UPDATE chats
                    SET title = %s,
                        title_auto_generated = true,
                        updated_at = now()
                    WHERE id = %s
                    """,
                    (_generate_chat_title(first_user_message), chat_id),
                )

    async def count_messages(self) -> int:
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute("SELECT count(*) FROM messages")
                row = await cursor.fetchone()
                return int(row[0]) if row is not None else 0

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


class AdrReviewEvidenceConflictError(Exception):
    """A different authoritative Review Evidence record already exists for
    this `review_artifact_id`; the existing record is unchanged."""


_ADR_REVIEW_EVIDENCE_COLUMNS = (
    "review_artifact_id, review_artifact_sha256, run_id, message_id, invocation_index, project_id, "
    "workspace_id, candidate_artifact_id, candidate_revision, candidate_sha256, verdict"
)


def _adr_review_evidence_from_row(row: dict[str, object]) -> AdrReviewEvidence:
    return AdrReviewEvidence(
        review_artifact_id=row["review_artifact_id"],
        review_artifact_sha256=row["review_artifact_sha256"],
        run_id=str(row["run_id"]),
        message_id=str(row["message_id"]),
        invocation_index=row["invocation_index"],
        project_id=row["project_id"],
        workspace_id=row["workspace_id"],
        candidate_artifact_id=row["candidate_artifact_id"],
        candidate_revision=row["candidate_revision"],
        candidate_sha256=row["candidate_sha256"],
        verdict=row["verdict"],
    )


def _completion_projection_fields(row: dict[str, object]) -> dict[str, object]:
    """Run Completion Contract ADR SS20.1: the additive projection fields of a
    history row, computed by the ONE backend `project_run_result` function."""
    from types import SimpleNamespace

    run_result, legacy = project_run_result(SimpleNamespace(**row))
    return {
        "terminal_reason": row["terminal_reason"],
        "run_result": run_result,
        "run_result_legacy": legacy,
        "final_report_artifact_id": row["final_report_artifact_id"],
        "completion_notification_state": row["completion_notification_state"],
        "completion_contract_version": row["completion_contract_version"],
    }


def _as_uuid_or_none(value: object) -> UUID | None:
    """Coerce a value to `uuid.UUID` for a psycopg parameter bound to a
    `uuid` column (comparison and INSERT alike). `None` passes through.
    """
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    return UUID(str(value))


def _replay_device_verification_events(
    events: list[dict], required: int, satisfied: int, outcome: str | None
) -> tuple[int, int, str | None]:
    """Agent Tool Continuation Lifecycle
    (docs/decisions/agent-tool-continuation-lifecycle-adr.md SS5.13a.3):
    the canonical ordered left-fold, starting from the durable
    `(required, satisfied, outcome)`. Each event is a plain dict so
    `chat_store` never imports `tool_invocation_execution`:
      {"kind": "evidence"}                  -> required += 1
      {"kind": "record", "outcome": <str>}  -> satisfied = required (NOW), outcome = <str>
    Reverse order therefore leaves verification OUTSTANDING; multiple
    `record` events are deterministic (last one wins, in order).
    """
    for event in events:
        if event.get("kind") == "evidence":
            required += 1
        elif event.get("kind") == "record":
            satisfied = required
            outcome = event.get("outcome")
    return required, satisfied, outcome


def _chat_run_from_row(row: dict[str, object]) -> ChatRunRecord:
    return ChatRunRecord(
        id=row["id"],
        request_id=row["request_id"],
        chat_id=row["chat_id"],
        execution_mode=row["execution_mode"],
        status=row["status"],
        assistant_message_id=row["assistant_message_id"],
        error=row["error"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        executor_started_at=row["executor_started_at"],
        executor_completed_at=row["executor_completed_at"],
        executor_duration_ms=row["executor_duration_ms"],
        executor_timeout_seconds=row["executor_timeout_seconds"],
        executor_timed_out=row["executor_timed_out"],
        executor_cancelled=row["executor_cancelled"],
        executor_exit_code=row["executor_exit_code"],
        executor_error=row["executor_error"],
        stdout_tail=row["stdout_tail"],
        stderr_tail=row["stderr_tail"],
        git_status_before=row["git_status_before"],
        git_diff_stat_before=row["git_diff_stat_before"],
        git_changed_files_before=row["git_changed_files_before"],
        git_status_after=row["git_status_after"],
        git_diff_stat_after=row["git_diff_stat_after"],
        git_changed_files_after=row["git_changed_files_after"],
        working_tree_changed=row["working_tree_changed"],
        changed_after_failure=row["changed_after_failure"],
        failure_reason=row["failure_reason"],
        outcome=row["outcome"],
        outcome_summary=row["outcome_summary"],
        executor_interrupted_by_restart=row["executor_interrupted_by_restart"],
        native_session_id=row["native_session_id"],
        native_session_provider=row["native_session_provider"],
        continuation_of_run_id=row["continuation_of_run_id"],
        native_session_workspace_path=row["native_session_workspace_path"],
        governance_provenance_version=row["governance_provenance_version"],
        effective_role=row["effective_role"],
        effective_role_contract_hash=row["effective_role_contract_hash"],
        effective_agents_md_hash=row["effective_agents_md_hash"],
        current_approval_boundary_message_id=row["current_approval_boundary_message_id"],
        managed_machine_policy_hash=row["managed_machine_policy_hash"],
        managed_machine_destination_kind=row["managed_machine_destination_kind"],
        managed_machine_destination_id=row["managed_machine_destination_id"],
        active_managed_machine_plan_operation_id=row["active_managed_machine_plan_operation_id"],
        active_managed_machine_plan_revision=row["active_managed_machine_plan_revision"],
        managed_machine_execute_step_sequence=row["managed_machine_execute_step_sequence"],
        managed_machine_execute_step_frontier_operation_id=row[
            "managed_machine_execute_step_frontier_operation_id"
        ],
        managed_machine_server_step_sequence=row["managed_machine_server_step_sequence"],
        managed_machine_server_step_frontier_operation_id=row[
            "managed_machine_server_step_frontier_operation_id"
        ],
        current_tool_continuation_message_id=row["current_tool_continuation_message_id"],
        tool_continuation_resume_dispatched=row["tool_continuation_resume_dispatched"],
        tool_continuation_turns_used=row["tool_continuation_turns_used"],
        tool_continuation_forced_final_used=row["tool_continuation_forced_final_used"],
        device_verification_required_generation=row["device_verification_required_generation"],
        device_verification_satisfied_generation=row["device_verification_satisfied_generation"],
        device_verification_outcome=row["device_verification_outcome"],
        completion_epilogue_state=row["completion_epilogue_state"],
        completion_epilogue_detail=row["completion_epilogue_detail"],
        completion_epilogue_claimed_at=row["completion_epilogue_claimed_at"],
        requested_model=row["requested_model"],
        requested_reasoning_effort=row["requested_reasoning_effort"],
        invoked_model=row["invoked_model"],
        invoked_reasoning_effort=row["invoked_reasoning_effort"],
        provider_confirmed_model=row["provider_confirmed_model"],
        provider_confirmed_reasoning_effort=row["provider_confirmed_reasoning_effort"],
        instruction_delivery_mode=row["instruction_delivery_mode"],
        execution_contract_hash=row["execution_contract_hash"],
        instruction_renderer_version=row["instruction_renderer_version"],
        stable_instruction_set_hash=row["stable_instruction_set_hash"],
        execution_path=row["execution_path"],
        native_context_epoch=row["native_context_epoch"],
        completion_contract_version=row["completion_contract_version"],
        terminal_reason=row["terminal_reason"],
        final_report_artifact_id=row["final_report_artifact_id"],
        completion_notification_state=row["completion_notification_state"],
        completion_notification_attempts=row["completion_notification_attempts"] or 0,
        completion_notification_detail=row["completion_notification_detail"],
        completion_notification_updated_at=row["completion_notification_updated_at"],
    )


def _chat_run_returning_columns() -> str:
    return """
        id,
        request_id,
        chat_id,
        execution_mode,
        status,
        assistant_message_id,
        error,
        created_at,
        started_at,
        completed_at,
        executor_started_at,
        executor_completed_at,
        executor_duration_ms,
        executor_timeout_seconds,
        executor_timed_out,
        executor_cancelled,
        executor_exit_code,
        executor_error,
        stdout_tail,
        stderr_tail,
        git_status_before,
        git_diff_stat_before,
        git_changed_files_before,
        git_status_after,
        git_diff_stat_after,
        git_changed_files_after,
        working_tree_changed,
        changed_after_failure,
        failure_reason,
        outcome,
        outcome_summary,
        executor_interrupted_by_restart,
        native_session_id,
        native_session_provider,
        continuation_of_run_id,
        native_session_workspace_path,
        governance_provenance_version,
        effective_role,
        effective_role_contract_hash,
        effective_agents_md_hash,
        current_approval_boundary_message_id,
        managed_machine_policy_hash,
        managed_machine_destination_kind,
        managed_machine_destination_id,
        active_managed_machine_plan_operation_id,
        active_managed_machine_plan_revision,
        managed_machine_execute_step_sequence,
        managed_machine_execute_step_frontier_operation_id,
        managed_machine_server_step_sequence,
        managed_machine_server_step_frontier_operation_id,
        current_tool_continuation_message_id,
        tool_continuation_resume_dispatched,
        tool_continuation_turns_used,
        tool_continuation_forced_final_used,
        device_verification_required_generation,
        device_verification_satisfied_generation,
        device_verification_outcome,
        completion_epilogue_state,
        completion_epilogue_detail,
        completion_epilogue_claimed_at,
        requested_model,
        requested_reasoning_effort,
        invoked_model,
        invoked_reasoning_effort,
        provider_confirmed_model,
        provider_confirmed_reasoning_effort,
        instruction_delivery_mode,
        execution_contract_hash,
        instruction_renderer_version,
        stable_instruction_set_hash,
        execution_path,
        native_context_epoch,
        completion_contract_version,
        terminal_reason,
        final_report_artifact_id,
        completion_notification_state,
        completion_notification_attempts,
        completion_notification_detail,
        completion_notification_updated_at
    """


def _instruction_identity_clause(
    alias: str,
    *,
    instruction_delivery_mode: str | None,
    execution_contract_hash: str | None,
    instruction_renderer_version: int | None,
    stable_instruction_set_hash: str | None,
) -> tuple[str, tuple[object, ...]]:
    """Session-Scoped Stable Instruction Delivery ADR SS5.4 (A): the SQL
    predicate restricting continuation candidates to rows whose delivery mode
    (and, for native mode, Execution Contract / renderer / SIS fingerprint)
    equals the new Run's. A NULL historical mode is `conversation_legacy`.
    """
    if instruction_delivery_mode is None:
        return "", ()
    clause = f"AND COALESCE({alias}instruction_delivery_mode, 'conversation_legacy') = %s"
    params: list[object] = [instruction_delivery_mode]
    if instruction_delivery_mode == "native_system":
        clause += f"""
                      AND {alias}execution_contract_hash IS NOT DISTINCT FROM %s
                      AND {alias}instruction_renderer_version IS NOT DISTINCT FROM %s
                      AND {alias}stable_instruction_set_hash IS NOT DISTINCT FROM %s
        """
        params += [execution_contract_hash, instruction_renderer_version, stable_instruction_set_hash]
    return clause, tuple(params)


def _execution_path_clause(alias: str, execution_path: str | None) -> tuple[str, tuple[object, ...]]:
    """Chat Console ADR SS17.6: `execution_path` is part of the continuation
    identity -- a candidate with another path is excluded entirely (a NULL
    historical path is `headless`), exactly like a SIS-incompatible one."""
    if execution_path is None:
        return "", ()
    return f"AND COALESCE({alias}execution_path, 'headless') = %s", (execution_path,)


def _native_context_epoch_clause(alias: str, native_context_epoch: int | None) -> tuple[str, tuple[object, ...]]:
    """Execution Continuity Foundation Amendment 1 SS15.3: `native_context_epoch`
    is part of the continuation identity -- a row from another epoch (NULL =
    0) is excluded entirely, exactly like a path-incompatible one. Applied to
    the outer candidate, the superseding child, the existence query and the
    fresh-start classification so they cannot disagree (lesson RC5.1)."""
    if native_context_epoch is None:
        return "", ()
    return f"AND COALESCE({alias}native_context_epoch, 0) = %s", (native_context_epoch,)


def _compromised_native_session_clause(alias: str) -> str:
    """Chat Console ADR Revision 2.6 SS12a.3 p. 9 (operator decision Q3): a
    `native_console` Run that ended in failure -- a transcript verification
    refusal, a cancellation, a deadline, or any other failure -- leaves its
    NATIVE SESSION compromised. Excluding only the failed Run is not enough
    (it is already not `completed`): an EARLIER completed Run of the same
    native session would remain a continuation leaf and the next Run would
    resume the compromised session. So a candidate is excluded when its
    `native_session_id` is that of a failed `native_console` Run of this Chat
    and provider -- either recorded on that failed Run itself, or the session
    of the parent the failed Run was invoked as a continuation of (a
    cancelled Run's diagnostics write clears its own `native_session_id`, so
    the persisted `continuation_of_run_id` link is the reliable evidence).
    The mark is derived, never stored; the CraftCore Chat history (messages,
    Runs) is not touched. `alias` is the candidate row's alias (`r.`); the clause is appended to BOTH continuation candidate lookups so
    they cannot disagree (lesson RC5.1)."""
    return f"""
                      AND NOT EXISTS (
                          SELECT 1
                          FROM chat_runs AS failed
                          WHERE failed.chat_id = {alias}chat_id
                            AND failed.status = 'failed'
                            AND failed.execution_path = 'native_console'
                            AND (
                                (
                                    failed.native_session_provider = {alias}native_session_provider
                                    AND failed.native_session_id = {alias}native_session_id
                                )
                                OR EXISTS (
                                    SELECT 1
                                    FROM chat_runs AS failed_parent
                                    WHERE failed_parent.id = failed.continuation_of_run_id
                                      AND failed_parent.native_session_provider = {alias}native_session_provider
                                      AND failed_parent.native_session_id = {alias}native_session_id
                                )
                            )
                      )
    """


def _generate_chat_title(message: str) -> str:
    text = message.lower()
    topics = [
        (("назван", "наимен", "title", "rename", "name", "чат", "chat"), "Chat Title Test", 2),
        (("vps", "docker", "deploy", "deployment", "развер", "сервер", "прилож"), "VPS Docker Deployment", 3),
        (("https", "tls", "ssl", "certificate", "сертификат"), "HTTPS Configuration", 1),
        (("bug", "fix", "broken", "error", "ошиб", "баг", "фикс", "слом"), "Bug Fix", 1),
        (("upload", "attachment", "file", "multipart", "влож", "файл"), "Attachment Uploads", 1),
        (("debug", "diagnostic", "log", "request id", "отлад", "диагност", "лог"), "Debugging Workflow", 1),
        (("ui", "button", "page", "design", "frontend", "интерфейс", "кноп", "страниц", "дизайн"), "Frontend UI", 1),
        (("plan", "workflow", "mode", "process", "план", "режим", "процесс"), "Workflow Plan", 1),
        (("doc", "agent", "rules", "readme", "документ", "агент", "правил"), "Project Documentation", 1),
        (("api", "backend", "endpoint", "server", "эндпоинт"), "Backend API", 1),
        (("database", "postgres", "schema", "data", "база", "данн"), "PostgreSQL Data", 1),
        (("history", "message", "истор", "сообщ"), "Message Review", 1),
    ]

    for keywords, title, minimum_matches in topics:
        matches = sum(1 for keyword in keywords if keyword in text)
        if matches >= minimum_matches and _is_valid_auto_title(title):
            return title

    translated_keywords = [
        (("назван", "наимен", "title"), "Title"),
        (("чат", "chat"), "Chat"),
        (("провер", "test"), "Test"),
        (("измен", "rename", "name"), "Rename"),
        (("сервер", "server"), "Server"),
        (("проект", "project"), "Project"),
        (("настро", "config", "setup"), "Setup"),
        (("развер", "deploy"), "Deployment"),
        (("прилож", "app", "application"), "App"),
        (("тест", "test"), "Testing"),
        (("пользоват", "user"), "User"),
        (("данн", "data"), "Data"),
    ]
    words: list[str] = []
    for keywords, word in translated_keywords:
        if any(keyword in text for keyword in keywords) and word not in words:
            words.append(word)

    if len(words) >= 2:
        title = " ".join(words[:4])
        if _is_valid_auto_title(title):
            return title

    latin_words = [
        word.capitalize()
        for word in re.findall(r"[a-zA-Z][a-zA-Z0-9-]{2,}", message)
        if word.lower() not in {"the", "and", "for", "with", "this", "that", "need", "please"}
    ]
    if latin_words:
        title = " ".join(latin_words[:4])
        if _is_valid_auto_title(title):
            return title

    return "Task Review"


def _is_valid_auto_title(title: str) -> bool:
    normalized = re.sub(r"\s+", " ", title.strip()).lower()
    invalid_titles = {
        "история чата",
        "новый чат",
        "new chat",
        "chat history",
        "conversation",
        "general chat",
        "untitled",
    }
    has_cyrillic = bool(re.search(r"[А-Яа-яЁё]", title))
    return bool(normalized) and normalized not in invalid_titles and not has_cyrillic


# Managed-Machine Governance and Device Connections
# (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
# Increment 6 (ADR SS13 item 6): a module-level ChatStore handle for the
# code paths that must read/update `chat_runs` from OUTSIDE the FastAPI
# request layer -- specifically the `device_ops` plan PEO executors and the
# `device_ops/execute_step` active-plan gate (managed_machine_tools.py /
# managed_machine_tool_execution.py), which receive only `(params, context)` and
# have no `chats` instance. ChatStore is fully stateless -- every method
# opens its own connection from the URL of the typed config it was composed
# with -- so this handle and `main.chats` are two independent Store instances
# bound (`store_composition.bind_all`) to the SAME database and share its
# rows; the guarded ALTERs run once, from `main.chats.initialize()` at
# startup. It is never used to initialise.
chat_store = StoreHandle(ChatStore)
