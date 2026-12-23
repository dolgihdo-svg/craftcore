"""Shared chat execution timeout resolution (Chat Execution Timeout Policy).

Every chat agent runner (codex_runner.py, claude_runner.py,
gemini_runner.py, mimo_runner.py) wraps its subprocess call in
`asyncio.wait_for(process.communicate(), timeout=...)` and needs exactly
one number: how many seconds to allow before killing the process. Before
this module existed, each runner independently parsed its own env var
with its own hardcoded "180" fallback, so the four agents silently drifted
apart (Codex was bumped to 1800s via the deployed systemd unit; Claude,
Gemini, and Mimo were not) with no single place that showed this.

Resolution order, from most to least specific:

1. The agent-specific override env var (`agent_env_var`), if set --
   preserves backward compatibility with the existing, already-documented
   CODEX_TIMEOUT_SECONDS / CLAUDE_CHAT_TIMEOUT_SECONDS /
   GEMINI_CHAT_TIMEOUT_SECONDS / MIMO_CHAT_TIMEOUT_SECONDS. A deployment
   that already sets one of these keeps behaving exactly as before.
2. CHAT_EXECUTION_TIMEOUT_SECONDS, the shared default for all agents.
3. DEFAULT_CHAT_EXECUTION_TIMEOUT_SECONDS (1800) hardcoded fallback.
"""

import os

CHAT_EXECUTION_TIMEOUT_SECONDS_ENV = "CHAT_EXECUTION_TIMEOUT_SECONDS"
DEFAULT_CHAT_EXECUTION_TIMEOUT_SECONDS = 1800

# Chat-run outcome reason for the EventBus "failed" event payload (see
# main.py's _run_chat_codex_background). Kept here, next to the timeout
# resolution logic it names, rather than as a bare string literal
# scattered across main.py.
CHAT_RUN_FAILURE_REASON_TIMEOUT = "timeout"

# Chat Run Cancellation Foundation Phase 1: reason value for a
# user-initiated cancellation. Kept separate from
# CHAT_RUN_FAILURE_REASON_TIMEOUT (not named "..._FAILURE_...") because a
# cancelled run is not a failure -- see ChatExecutionCancelledError below
# and docs/decisions/chat-run-cancellation-foundation-phase1-adr.md
# section 8.4.
CHAT_RUN_CANCEL_REASON_USER_CANCELLED = "user_cancelled"

# Diagnostics and Execution Event Persistence Foundation Phase 1
# (docs/decisions/diagnostics-execution-event-persistence-foundation-
# phase1-adr.md section 4.6): reason value carried only in the EventBus
# payload of a chat_runs row reconciled at backend startup after being
# left 'queued'/'running' by a prior process that no longer exists. Kept
# here alongside CHAT_RUN_CANCEL_REASON_USER_CANCELLED for the identical
# reason -- scoped to the EventBus payload only, never written to the
# chat_runs.failure_reason database column (see that ADR's section 4.3).
CHAT_RUN_RECONCILIATION_REASON_BACKEND_RESTART = "backend_restart"

# Chat Run Executor Failure Lifecycle Consistency Foundation Phase 1
# (docs/decisions/chat-run-executor-failure-lifecycle-consistency-foundation-phase1-adr.md
# section 9): reason value for a structured executor-reported failure
# (CodexRunResult.error, Path A) or a directly-raised executor exception
# (Path B) -- both converge on this single reason so
# buildAgentHealth()/the Diagnostics Timeline bucket them as an ordinary
# failure, distinct from "timeout" and from cancellation's own dedicated
# event type.
CHAT_RUN_FAILURE_REASON_EXECUTOR_ERROR = "executor_error"

# Execution Continuity Foundation Phase 2 (docs/decisions/
# execution-continuity-foundation-adr.md section 4.6): reason value for a
# Codex continuation attempt whose mandatory identity/parent-linkage
# validation (section 4.4/4.5) failed before Codex was ever invoked. Kept
# distinct from CHAT_RUN_FAILURE_REASON_EXECUTOR_ERROR so a reader can
# tell "continuation was attempted and its validation failed" apart from
# an ordinary executor failure without parsing free text.
CHAT_RUN_FAILURE_REASON_CONTINUATION_VALIDATION_FAILED = "continuation_validation_failed"

# PEO Enforcement Foundation (docs/decisions/
# peo-enforcement-foundation-adr.md SS5.18/SS5.19/SS5.21): the failure
# reasons for a logical Run that reached a human-approval boundary but
# could not be resumed afterward. Each is deliberately distinct from an
# executor failure so history/UI can convey "the external operation(s)
# were processed; the agent could not continue" -- never "the operation
# was rolled back".
#   governance_context_changed        -- SS5.18: AGENTS.md / the role
#       contract / the provenance version / the effective role changed
#       during the pause; the Run fails closed, never resumes under
#       changed governance, never falls back to a fresh session.
#   native_session_unavailable        -- SS5.19: the provider reported the
#       session/thread cannot be resumed (Codex "no rollout found", Claude
#       "No conversation found", Qwen "no session found"), a
#       workspace-path mismatch, a resumed id != stored id, or a run that
#       reached a boundary with no captured resumable native session.
#   resume_failed                     -- SS5.19: the resume process started
#       but failed/timed out for another reason, or the backend restarted
#       mid-resume (SS5.6 windows E/F).
#   resume_interrupted_by_restart     -- SS5.19/SS5.21: optional finer
#       label for the restart-mid-resume case; resume_failed also covers
#       it.
#   inconsistent_boundary_state       -- SS5.4a/SS5.21: a waiting run
#       observed at startup violating the SS5.3 boundary invariant
#       (waiting with a NULL boundary pointer, no boundary PEO rows, or a
#       `cancelled` boundary PEO). Fail closed, never resumable.
CHAT_RUN_FAILURE_REASON_GOVERNANCE_CONTEXT_CHANGED = "governance_context_changed"
CHAT_RUN_FAILURE_REASON_NATIVE_SESSION_UNAVAILABLE = "native_session_unavailable"
CHAT_RUN_FAILURE_REASON_RESUME_FAILED = "resume_failed"
CHAT_RUN_FAILURE_REASON_RESUME_INTERRUPTED_BY_RESTART = "resume_interrupted_by_restart"
CHAT_RUN_FAILURE_REASON_INCONSISTENT_BOUNDARY_STATE = "inconsistent_boundary_state"

# Agent Tool Continuation Lifecycle (docs/decisions/
# agent-tool-continuation-lifecycle-adr.md SS5.8): the failure reasons for
# a logical Run whose bounded in-run tool-continuation loop could not
# complete. Each keeps every already-executed tool result truthfully
# recorded and never rolls back or misreports a real side effect.
#   managed_machine_context_changed  -- SS5.3: the Run's immutable
#       managed_machine_policy_hash or resolved destination (kind, id)
#       changed across the interlude; the resume fails closed.
#   tool_continuation_budget_exhausted   -- SS5.5.7/SS5.13a.4: Ceiling A /
#       repeat-guard ended the loop AND the SS5.13a.4 verification gate
#       blocked the forced-final, OR the reserved forced-final resume
#       itself failed. Not `completed`.
#   tool_continuation_deadline_exhausted -- SS5.5.4: the optional
#       cumulative-immediate-provider-time bound was reached first.
#   tool_continuation_publication_failed -- SS5.9.4 case 1 (LIVE only):
#       the SS5.9.1 publication transaction raised / its guard did not
#       match while the loop task is still alive and knows which tools
#       ran. Never a replay.
#   continuation_result_unresolved   -- SS5.4.1a: a device_ops executed
#       Continuation-Result Entry could not be authoritatively linked to
#       its device_operations row by exact identity. Never a fuzzy fallback.
CHAT_RUN_FAILURE_REASON_MANAGED_MACHINE_CONTEXT_CHANGED = "managed_machine_context_changed"
CHAT_RUN_FAILURE_REASON_TOOL_CONTINUATION_BUDGET_EXHAUSTED = "tool_continuation_budget_exhausted"
CHAT_RUN_FAILURE_REASON_TOOL_CONTINUATION_DEADLINE_EXHAUSTED = "tool_continuation_deadline_exhausted"
CHAT_RUN_FAILURE_REASON_TOOL_CONTINUATION_PUBLICATION_FAILED = "tool_continuation_publication_failed"
CHAT_RUN_FAILURE_REASON_CONTINUATION_RESULT_UNRESOLVED = "continuation_result_unresolved"

# Session-Scoped Stable Instruction Delivery (docs/decisions/
# session-scoped-stable-instruction-delivery-adr.md SS5.4/SS5.8): the two
# additive failure reasons for a Run whose Stable Instruction Set cannot be
# applied before the provider is invoked. `governance_context_changed`
# (above) stays the reason for a governance-component change and wins when
# governance and another identity component both changed. No new Run state.
#   instruction_delivery_unavailable      -- the SIS cannot be delivered at
#       all (materialization / hash verification / transport failed, or the
#       Run's recorded native path is unavailable or no longer qualified).
#   stable_instruction_identity_changed   -- an identity component other
#       than governance (the Execution Contract and/or the instruction
#       renderer version) changed while the Run's continuation was deferred.
CHAT_RUN_FAILURE_REASON_INSTRUCTION_DELIVERY_UNAVAILABLE = "instruction_delivery_unavailable"
CHAT_RUN_FAILURE_REASON_STABLE_INSTRUCTION_IDENTITY_CHANGED = "stable_instruction_identity_changed"


class ChatExecutionTimeoutError(Exception):
    """Raised when a runner reports executor_timed_out=True.

    Deliberately mirrors chat_execution.UnsupportedChatAgentError's own
    pattern (see its docstring): raising here, instead of formatting an
    error-shaped reply and continuing, lets this propagate to
    _run_chat_codex_background's existing except Exception clause, which
    already marks the chat run failed and publishes the EventBus "failed"
    event -- reused as-is, not duplicated. `.reason` lets that shared
    handler tag the event payload with reason="timeout" without having to
    special-case every other exception type.
    """

    reason = CHAT_RUN_FAILURE_REASON_TIMEOUT

    def __init__(self, message: str) -> None:
        super().__init__(message)


class ChatExecutionCancelledError(Exception):
    """Chat Run Cancellation Foundation Phase 1 (state model only).

    Same shape as ChatExecutionTimeoutError above -- a plain Exception
    carrying a fixed `.reason` -- so a future handler can tag a cancelled
    run's diagnostics/EventBus payload the same structured way the timeout
    path already does, without special-casing it. Per
    docs/decisions/chat-run-cancellation-foundation-phase1-adr.md section
    8.4, a cancelled run is deliberately not treated as the same outcome
    as a failure: `.reason` here is `user_cancelled`, and any future
    EventBus publish for it is expected to use its own
    `event_type="cancelled"`, not `event_type="failed"` -- unlike
    ChatExecutionTimeoutError, which does reuse "failed".

    Not raised or caught anywhere yet in this phase: there is no
    cancellation trigger (no cancel endpoint, no task cancellation call)
    for this to observe yet. Defined now so the exception shape, its
    `.reason` value, and the diagnostic/EventBus semantics it implies are
    fixed ahead of the endpoint that will actually raise it.
    """

    reason = CHAT_RUN_CANCEL_REASON_USER_CANCELLED

    def __init__(self, message: str = "Chat run cancelled by user.") -> None:
        super().__init__(message)


class ChatExecutorReportedError(Exception):
    """Chat Run Executor Failure Lifecycle Consistency Foundation Phase 1.

    Same shape as ChatExecutionTimeoutError above -- a plain Exception
    carrying a fixed `.reason` -- raised from
    _run_chat_codex_background_inner (main.py) for two structurally
    separate cases that must converge on one lifecycle outcome:

    - Path A: CodexRunResult.error is non-empty and the run did not
      time out (workspace missing, CLI not found, process failed to
      start, non-zero exit code, or a rate-limit/quota condition --
      all technical executor failures, per
      docs/decisions/chat-run-executor-failure-lifecycle-consistency-foundation-phase1-adr.md
      section 5.3, regardless of how friendly the resulting wording is).
    - Path B: chat_execution_router.run_prompt() itself raises an
      exception other than UnsupportedChatAgentError, timeout, or
      cancellation.

    Raising here, instead of formatting an error-shaped reply and
    continuing to the Finalizer's success tail, lets both cases reuse
    _run_chat_codex_background's existing except Exception clause
    (the guarded `fail_chat_run_guarded` Finalizer failure + EventBus "failed" event) exactly like
    ChatExecutionTimeoutError already does, instead of duplicating that
    logic a second time.
    """

    reason = CHAT_RUN_FAILURE_REASON_EXECUTOR_ERROR

    def __init__(self, message: str) -> None:
        super().__init__(message)


class ChatContinuationValidationError(ChatExecutorReportedError):
    """Execution Continuity Foundation Phase 2 (docs/decisions/
    execution-continuity-foundation-adr.md section 4.4/4.5/4.6).

    Raised from _run_chat_codex_background_inner (main.py) when a Codex
    Chat Run's continuation candidate fails the mandatory identity/parent-
    linkage validation, before Codex is ever invoked -- native resume
    must fail closed, never silently proceed as a fresh invocation and
    never silently resume anyway. Subclasses ChatExecutorReportedError
    purely to reuse its existing shape and _run_chat_codex_background's
    already-existing `isinstance(exc, ChatExecutorReportedError)` handling
    (the guarded `fail_chat_run_guarded` Finalizer failure + EventBus "failed" event) unchanged; only `.reason`
    differs, giving this failure its own structured failure_reason
    distinguishable from an ordinary executor failure.
    """

    reason = CHAT_RUN_FAILURE_REASON_CONTINUATION_VALIDATION_FAILED

    def __init__(self, message: str) -> None:
        super().__init__(message)


class ChatInstructionDeliveryError(ChatExecutorReportedError):
    """Session-Scoped Stable Instruction Delivery ADR SS5.8: raised from the
    initial-turn path when the SIS could not be delivered before the provider
    was invoked. Reuses ChatExecutorReportedError's guarded Finalizer failure + EventBus
    handling; `.reason` is set per instance to the specific vocabulary value.
    """

    def __init__(self, message: str, *, reason: str = CHAT_RUN_FAILURE_REASON_INSTRUCTION_DELIVERY_UNAVAILABLE) -> None:
        super().__init__(message)
        self.reason = reason


class ChatApprovalPauseUnavailableError(ChatExecutorReportedError):
    """PEO Enforcement Foundation (docs/decisions/
    peo-enforcement-foundation-adr.md SS5.13/SS5.19): raised from
    _run_chat_codex_background_inner when the agent declared an
    approval-gated `external` operation but the turn produced no captured,
    resumable native session (Codex thread / Claude session / Qwen
    recorded session). Such a Run MUST NOT enter
    `waiting_for_human_approval` -- it would be impossible to resume the
    agent after Approve/Reject. Subclasses ChatExecutorReportedError to
    reuse the existing guarded Finalizer failure + EventBus "failed" handling; only
    `.reason` differs.
    """

    reason = CHAT_RUN_FAILURE_REASON_NATIVE_SESSION_UNAVAILABLE

    def __init__(self, message: str) -> None:
        super().__init__(message)


def resolve_chat_execution_timeout_seconds(agent_env_var: str) -> int:
    """Resolve one agent runner's chat execution timeout, in seconds.

    `agent_env_var` is that agent's own override variable name (e.g.
    "CODEX_TIMEOUT_SECONDS") -- checked first, then the shared
    CHAT_EXECUTION_TIMEOUT_SECONDS, then the hardcoded 1800 default.
    """
    agent_value = os.getenv(agent_env_var)
    if agent_value is not None:
        return int(agent_value)

    shared_value = os.getenv(CHAT_EXECUTION_TIMEOUT_SECONDS_ENV)
    if shared_value is not None:
        return int(shared_value)

    return DEFAULT_CHAT_EXECUTION_TIMEOUT_SECONDS
