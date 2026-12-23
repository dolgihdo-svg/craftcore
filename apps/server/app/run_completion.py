"""Pure (no I/O, no store, no provider) building blocks of the Run Completion
Contract (docs/decisions/run-completion-contract-adr.md): the typed terminal
reason vocabulary, the Completion Declaration Policy table, the single
Outcome interpretation, the `run_result` projection and the deterministic
report/Chat-content helpers.

The Finalizer itself (orchestration over the store, the Artifact store and
the lifecycle events) lives in `main.py`; the transactional terminal
primitive lives in `chat_store.ChatStore.finalize_chat_run`. This module
holds only what must have exactly one definition so every terminal path, the
store CHECK constraints, the API projection and the tests agree.

Nothing here reads a role, governance data or `AGENTS.md` (ADR SS5.1, SS30
item 20): applicability of the contract is `completion_contract_version`
alone.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Literal

# ---------------------------------------------------------------------------
# Contract version (ADR SS21.1)
# ---------------------------------------------------------------------------

# `NULL` on every historical row, forever. `1` is the P1-P3 `terminal_reason`
# -only mode (never written by this implementation, which delivers the whole
# contract in one stage); `2` is the full mode (Platform Completion Contract,
# backend-owned report and notification).
COMPLETION_CONTRACT_VERSION = 2

# ---------------------------------------------------------------------------
# Terminal reason vocabulary (ADR SS8.2)
# ---------------------------------------------------------------------------

TERMINAL_REASONS_SUCCESS = ("resolved", "no_changes_required")
TERMINAL_REASONS_END_WITHOUT_SUCCESS = (
    "clarification_requested",
    "confirmation_requested",
    "blocked_reported",
    "turn_completed",
    # Backend-only (plan-reject-terminalization ADR SS8.3): the operator
    # rejected a Plan-PEO; never declared by an agent, never a success.
    "plan_rejected",
)
# Failure reasons that preserve the specificity of the pre-existing
# `failure_reason` vocabulary (chat_execution_timeout.CHAT_RUN_FAILURE_REASON_*
# plus the three cause facts that already had their own diagnostic flag).
TERMINAL_REASONS_FAILURE_LEGACY_VOCABULARY = (
    "executor_error",
    "timeout",
    "cancelled",
    "interrupted_by_restart",
    "resume_failed",
    "resume_interrupted_by_restart",
    "native_session_unavailable",
    "continuation_validation_failed",
    "governance_context_changed",
    "managed_machine_context_changed",
    "instruction_delivery_unavailable",
    "stable_instruction_identity_changed",
    "inconsistent_boundary_state",
    "tool_continuation_budget_exhausted",
    "tool_continuation_deadline_exhausted",
    "tool_continuation_publication_failed",
    "continuation_result_unresolved",
    "approval_pause_unavailable",
)
TERMINAL_REASONS_FAILURE_NEW = (
    "completion_declaration_missing",
    "final_report_persist_failed",
    "settlement_failed",
    "internal_error",
)
TERMINAL_REASONS_FAILURE = TERMINAL_REASONS_FAILURE_LEGACY_VOCABULARY + TERMINAL_REASONS_FAILURE_NEW
TERMINAL_REASONS_COMPLETED = TERMINAL_REASONS_SUCCESS + TERMINAL_REASONS_END_WITHOUT_SUCCESS
ALL_TERMINAL_REASONS = TERMINAL_REASONS_COMPLETED + TERMINAL_REASONS_FAILURE

# The `failure_reason` mirror (ADR SS8.4) is written equal to `terminal_reason`
# only for the values that already lived in the pre-existing vocabulary AND
# were historically written to that column. `timeout`, `cancelled` and
# `interrupted_by_restart` keep their dedicated boolean diagnostics
# (`executor_timed_out`, `executor_cancelled`,
# `executor_interrupted_by_restart`); the four new reasons have no legacy
# counterpart. In all those cases `failure_reason` stays NULL, exactly as the
# historical writers left it.
_FAILURE_REASON_NOT_MIRRORED = frozenset(
    {"timeout", "cancelled", "interrupted_by_restart", *TERMINAL_REASONS_FAILURE_NEW}
)

CLARIFICATION_REQUESTED = "clarification_requested"
CONFIRMATION_REQUESTED = "confirmation_requested"
BLOCKED_REPORTED = "blocked_reported"
TURN_COMPLETED = "turn_completed"
PLAN_REJECTED = "plan_rejected"
COMPLETION_DECLARATION_MISSING = "completion_declaration_missing"
FINAL_REPORT_PERSIST_FAILED = "final_report_persist_failed"
SETTLEMENT_FAILED = "settlement_failed"
INTERNAL_ERROR = "internal_error"

# Outcome value -> typed terminal reason (ADR SS6). Only the five values the
# existing `chat_runs_outcome_check` constraint allows.
_OUTCOME_TERMINAL_REASON: dict[str, str] = {
    "resolved": "resolved",
    "no_changes_required": "no_changes_required",
    "clarification_required": CLARIFICATION_REQUESTED,
    "confirmation_required": CONFIRMATION_REQUESTED,
    "blocked": BLOCKED_REPORTED,
}


def is_success_terminal_reason(terminal_reason: str | None) -> bool:
    """The ONE authoritative predicate for "genuinely successfully settled"
    (ADR SS9). Consumers must use this (or `run_result == "succeeded"`),
    never `status == "completed"` alone."""
    return terminal_reason in TERMINAL_REASONS_SUCCESS


def terminal_status_for_reason(terminal_reason: str) -> str:
    """`completed` for the success / normal-end groups, `failed` for every
    failure (ADR SS8.3 item 3)."""
    return "completed" if terminal_reason in TERMINAL_REASONS_COMPLETED else "failed"


def failure_reason_mirror(terminal_reason: str) -> str | None:
    """ADR SS8.4: the derived `failure_reason` mirror for a failed Run."""
    if terminal_reason in TERMINAL_REASONS_FAILURE and terminal_reason not in _FAILURE_REASON_NOT_MIRRORED:
        return terminal_reason
    return None


def terminal_reason_for_failure(
    *,
    failure_reason: str | None = None,
    executor_cancelled: bool = False,
    executor_timed_out: bool = False,
    executor_interrupted_by_restart: bool = False,
) -> str:
    """Typed terminal reason of a failed Run from the facts a failure path
    already holds. Cause facts win over a free-form reason; anything
    unclassifiable is `internal_error` (ADR SS8.2)."""
    if executor_cancelled:
        return "cancelled"
    if executor_timed_out:
        return "timeout"
    if executor_interrupted_by_restart:
        return "interrupted_by_restart"
    if failure_reason in TERMINAL_REASONS_FAILURE:
        return str(failure_reason)
    return INTERNAL_ERROR


# ---------------------------------------------------------------------------
# Completion notification (ADR SS14)
# ---------------------------------------------------------------------------

# Backend constant; never built from Run/Chat/agent data (ADR SS14.1).
COMPLETION_NOTIFICATION_TEXT = "Агент закончил работу!"
COMPLETION_NOTIFICATION_MAX_ATTEMPTS = 3

NOTIFICATION_PENDING = "pending"
NOTIFICATION_INITIATING = "initiating"
NOTIFICATION_SENT = "sent"
NOTIFICATION_FAILED = "failed"
NOTIFICATION_UNKNOWN = "unknown"
NOTIFICATION_STATES = (
    NOTIFICATION_PENDING,
    NOTIFICATION_INITIATING,
    NOTIFICATION_SENT,
    NOTIFICATION_FAILED,
    NOTIFICATION_UNKNOWN,
)

# Fixed machine detail vocabulary (ADR SS14.6): no secrets, no response
# bodies, no notification text.
NOTIFICATION_DETAIL_NOT_CONFIGURED = "not_configured"
NOTIFICATION_DETAIL_API_REJECTED = "api_rejected"
NOTIFICATION_DETAIL_NOT_SENT = "not_sent"
NOTIFICATION_DETAIL_RETRIES_EXHAUSTED = "retries_exhausted"
NOTIFICATION_DETAIL_AMBIGUOUS_TIMEOUT = "ambiguous_timeout"
NOTIFICATION_DETAIL_AMBIGUOUS_RESULT = "ambiguous_result"
NOTIFICATION_DETAIL_INTERRUPTED_BY_RESTART = "interrupted_by_restart"
NOTIFICATION_DETAIL_UNEXPECTED_ERROR = "unexpected_error"

# ---------------------------------------------------------------------------
# Chat representation thresholds (ADR SS12) -- defaults, named constants.
# ---------------------------------------------------------------------------

COMPLETION_CHAT_INLINE_MAX_CHARS = 2000
COMPLETION_CHAT_EXCERPT_CHARS = 1500

_RUN_REPORT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "run-final-report.craftcore.internal")


def final_report_artifact_id(run_id: uuid.UUID | str) -> str:
    """ADR SS11.1: the deterministic canonical id of a Run's final report,
    derived from `run_id` alone (no database read)."""
    return str(uuid.uuid5(_RUN_REPORT_NAMESPACE, f"run-final-report:{uuid.UUID(str(run_id))}"))


def final_report_display_filename(run_id: uuid.UUID | str) -> str:
    return f"run-report-{str(uuid.UUID(str(run_id)))[:8]}.md"


_TRUNCATION_MARK = "…"


def build_success_chat_content(reply: str, *, report_filename: str) -> str:
    """ADR SS12: the whole reply when short; otherwise a bounded excerpt cut
    at a word boundary, an explicit truncation mark and a pointer to the
    canonical report Artifact. `actionable` is computed by the caller on the
    FULL reply before this."""
    if len(reply) <= COMPLETION_CHAT_INLINE_MAX_CHARS:
        return reply
    excerpt = reply[:COMPLETION_CHAT_EXCERPT_CHARS]
    # Cut at the last whitespace so a word is never split, unless the
    # excerpt is one unbroken token.
    cut = max(excerpt.rfind(" "), excerpt.rfind("\n"), excerpt.rfind("\t"))
    if cut > 0:
        excerpt = excerpt[:cut]
    return (
        f"{excerpt.rstrip()}{_TRUNCATION_MARK}\n\n"
        f"[The reply was truncated in the Chat; the full final report is in the attached Artifact "
        f"{report_filename}.]"
    )


# ---------------------------------------------------------------------------
# Completion Declaration Policy (ADR SS5.5.5, SS5.6)
# ---------------------------------------------------------------------------

POLICY_STRICT = "strict"
POLICY_TRANSITIONAL = "transitional"

DELIVERY_NATIVE_SYSTEM = "native_system"
DELIVERY_CONVERSATION_LEGACY = "conversation_legacy"

# Exit criterion reference carried by every `transitional` entry (ADR SS5.6.3,
# SS30 item 19); the measured declaration rate (E3) is an observational metric
# and NOT part of it (SS5.6.3.2).
_EXIT_CRITERION_E1_V1 = (
    "ADR run-completion-contract SS5.6.4: E1 + V1 when provider access allows (no declaration turn: "
    "no native continuation); promotion also needs an explicit operator decision"
)
_EXIT_CRITERION_CLI_QUALIFICATION = (
    "ADR run-completion-contract SS5.5.5: CLI qualification for native SIS or an explicit operator decision"
)


@dataclass(frozen=True)
class CompletionDeclarationPolicyEntry:
    policy: str
    # `None` for `strict`; every `transitional` entry carries its exit
    # criterion and is thereby marked as transitional (SS5.5.5, T29).
    transitional_exit_criterion: str | None = None

    @property
    def is_strict(self) -> bool:
        return self.policy == POLICY_STRICT


# Code-owned table keyed by (provider agent id, instruction delivery mode).
# MiMo and Aider are deliberately absent (SS5.6.6): they fall to the default.
COMPLETION_DECLARATION_POLICY_TABLE: dict[tuple[str, str], CompletionDeclarationPolicyEntry] = {
    ("claude_code", DELIVERY_NATIVE_SYSTEM): CompletionDeclarationPolicyEntry(POLICY_STRICT),
    ("claude_code", DELIVERY_CONVERSATION_LEGACY): CompletionDeclarationPolicyEntry(
        POLICY_TRANSITIONAL, _EXIT_CRITERION_CLI_QUALIFICATION
    ),
    ("codex", DELIVERY_CONVERSATION_LEGACY): CompletionDeclarationPolicyEntry(POLICY_STRICT),
    ("qwen_code", DELIVERY_CONVERSATION_LEGACY): CompletionDeclarationPolicyEntry(POLICY_STRICT),
    # SIS ADR SS19: Codex `native_console` and Qwen `native_system` carry the same
    # Platform Completion Contract inside the SIS (Execution Contract), so their
    # declaration policy stays as strict as in `conversation_legacy`.
    ("codex", DELIVERY_NATIVE_SYSTEM): CompletionDeclarationPolicyEntry(POLICY_STRICT),
    ("qwen_code", DELIVERY_NATIVE_SYSTEM): CompletionDeclarationPolicyEntry(POLICY_STRICT),
    ("gemini_cli", DELIVERY_CONVERSATION_LEGACY): CompletionDeclarationPolicyEntry(
        POLICY_TRANSITIONAL, _EXIT_CRITERION_E1_V1
    ),
}

# Unknown pair: success is never inferred without evidence (SS5.5.5).
DEFAULT_COMPLETION_DECLARATION_POLICY = CompletionDeclarationPolicyEntry(
    POLICY_TRANSITIONAL, "ADR run-completion-contract SS5.5.5: unknown pair, transitional by default"
)


def normalize_delivery_mode(instruction_delivery_mode: str | None) -> str:
    """`NULL` (historical / non-Claude) is `conversation_legacy` (SIS ADR)."""
    return instruction_delivery_mode or DELIVERY_CONVERSATION_LEGACY


def completion_declaration_policy(
    provider_agent_id: str | None, instruction_delivery_mode: str | None
) -> CompletionDeclarationPolicyEntry:
    """The policy of a (provider, delivery mode) pair, computed from the
    table at finalization time -- never from a role or governance data."""
    return COMPLETION_DECLARATION_POLICY_TABLE.get(
        (provider_agent_id or "", normalize_delivery_mode(instruction_delivery_mode)),
        DEFAULT_COMPLETION_DECLARATION_POLICY,
    )


# ---------------------------------------------------------------------------
# Single Outcome interpretation (ADR SS6, SS13)
# ---------------------------------------------------------------------------

DISPOSITION_SETTLE_SUCCESS = "settle_success"
DISPOSITION_END_WITHOUT_SUCCESS = "end_without_success"
DISPOSITION_DECLARATION_TURN = "declaration_turn"
DISPOSITION_FAIL = "fail"

# Fixed `completion_epilogue_detail` tokens for what a declaration turn was
# asked to obtain (ADR SS13.1) and why one did not happen.
DETAIL_MISSING_OUTCOME = "missing_outcome"
DETAIL_MISSING_REPORT = "missing_report"
DETAIL_NATIVE_CONTINUITY_UNAVAILABLE = "native_continuity_unavailable"
DETAIL_FORCED_FINAL = "forced_final"


@dataclass(frozen=True)
class TurnDecision:
    action: Literal["settle_success", "end_without_success", "declaration_turn", "fail"]
    terminal_reason: str | None = None
    # Comma-joined fixed tokens (DETAIL_*) for the missing declarations.
    missing_detail: str | None = None


def report_text_is_usable(report_status: str | None, reply: str) -> bool:
    """ADR SS11.2: a report exists only for a `has_text` reconciled turn; a
    runner that does not write `reconciled_text_status` (Qwen, R3) falls back
    to `bool(reply.strip())`."""
    if report_status is not None:
        return report_status == "has_text"
    return bool(reply and reply.strip())


def decide_terminating_turn(
    *,
    outcome: str | None,
    report_ok: bool,
    policy: CompletionDeclarationPolicyEntry,
    forced_final: bool = False,
    is_declaration_turn: bool = False,
    declaration_turn_possible: bool = False,
) -> TurnDecision:
    """The one interpretation of a TERMINATING provider turn's declarations
    (ADR SS6, SS18.3). The caller has already filtered failure/timeout/
    cancellation, PEO boundaries and result-bearing continuation, in that
    priority order (SS6): this function is reached only for a genuinely
    terminating `completed`-branch turn, and a provider declaration alone
    never makes anything successful -- the decision also needs the report
    text and the pair policy.
    """
    reason = _OUTCOME_TERMINAL_REASON.get(outcome) if outcome is not None else None

    if reason is not None and reason not in TERMINAL_REASONS_SUCCESS:
        # clarification / confirmation / blocked: an honest non-success end,
        # regardless of policy or text. No completion effects.
        return TurnDecision(DISPOSITION_END_WITHOUT_SUCCESS, reason)

    if reason in TERMINAL_REASONS_SUCCESS and report_ok:
        return TurnDecision(DISPOSITION_SETTLE_SUCCESS, reason)

    # A declaration (or its report text) is missing / malformed.
    missing: list[str] = []
    if reason is None:
        missing.append(DETAIL_MISSING_OUTCOME)
    if not report_ok:
        missing.append(DETAIL_MISSING_REPORT)
    detail = ",".join(missing)

    if not policy.is_strict:
        return TurnDecision(DISPOSITION_END_WITHOUT_SUCCESS, TURN_COMPLETED, detail)

    if is_declaration_turn:
        return TurnDecision(DISPOSITION_FAIL, COMPLETION_DECLARATION_MISSING, detail)
    if forced_final:
        return TurnDecision(
            DISPOSITION_FAIL, COMPLETION_DECLARATION_MISSING, f"{detail},{DETAIL_FORCED_FINAL}"
        )
    if not declaration_turn_possible:
        return TurnDecision(
            DISPOSITION_FAIL,
            COMPLETION_DECLARATION_MISSING,
            f"{detail},{DETAIL_NATIVE_CONTINUITY_UNAVAILABLE}",
        )
    return TurnDecision(DISPOSITION_DECLARATION_TURN, None, detail)


# ---------------------------------------------------------------------------
# run_result projection (ADR SS5.3, SS21.2)
# ---------------------------------------------------------------------------

RUN_RESULT_QUEUED = "queued"
RUN_RESULT_RUNNING = "running"
RUN_RESULT_WAITING_FOR_APPROVAL = "waiting_for_approval"
RUN_RESULT_SUCCEEDED = "succeeded"
RUN_RESULT_AWAITING_USER = "awaiting_user"
RUN_RESULT_BLOCKED = "blocked"
RUN_RESULT_TURN_COMPLETED = "turn_completed"
RUN_RESULT_PLAN_REJECTED = "plan_rejected"
RUN_RESULT_CANCELLED = "cancelled"
RUN_RESULT_TIMED_OUT = "timed_out"
RUN_RESULT_INTERRUPTED = "interrupted"
RUN_RESULT_FAILED = "failed"
# Legacy-only (ADR SS21.2): a historical `completed` Run that declared
# success but whose completion epilogue was incomplete/unknown.
RUN_RESULT_COMPLETED_UNVERIFIED = "completed_unverified"

RUN_RESULTS = (
    RUN_RESULT_QUEUED,
    RUN_RESULT_RUNNING,
    RUN_RESULT_WAITING_FOR_APPROVAL,
    RUN_RESULT_SUCCEEDED,
    RUN_RESULT_AWAITING_USER,
    RUN_RESULT_BLOCKED,
    RUN_RESULT_TURN_COMPLETED,
    RUN_RESULT_PLAN_REJECTED,
    RUN_RESULT_CANCELLED,
    RUN_RESULT_TIMED_OUT,
    RUN_RESULT_INTERRUPTED,
    RUN_RESULT_FAILED,
    RUN_RESULT_COMPLETED_UNVERIFIED,
)

_TERMINAL_REASON_RUN_RESULT: dict[str, str] = {
    "resolved": RUN_RESULT_SUCCEEDED,
    "no_changes_required": RUN_RESULT_SUCCEEDED,
    CLARIFICATION_REQUESTED: RUN_RESULT_AWAITING_USER,
    CONFIRMATION_REQUESTED: RUN_RESULT_AWAITING_USER,
    BLOCKED_REPORTED: RUN_RESULT_BLOCKED,
    TURN_COMPLETED: RUN_RESULT_TURN_COMPLETED,
    PLAN_REJECTED: RUN_RESULT_PLAN_REJECTED,
    "cancelled": RUN_RESULT_CANCELLED,
    "timeout": RUN_RESULT_TIMED_OUT,
    "interrupted_by_restart": RUN_RESULT_INTERRUPTED,
    "resume_interrupted_by_restart": RUN_RESULT_INTERRUPTED,
}


def project_run_result(run: Any) -> tuple[str, bool]:
    """The single backend function computing `run_result` (and whether the
    row is legacy) from a Run record's own fields. Pure projection -- it
    never writes. Consumers must not re-derive these semantics."""
    status = getattr(run, "status", None)
    terminal_reason = getattr(run, "terminal_reason", None)

    if status == "queued":
        return RUN_RESULT_QUEUED, False
    if status == "running":
        return RUN_RESULT_RUNNING, False
    if status == "waiting_for_human_approval":
        return RUN_RESULT_WAITING_FOR_APPROVAL, False

    if terminal_reason is not None:
        return _TERMINAL_REASON_RUN_RESULT.get(terminal_reason, RUN_RESULT_FAILED), False

    # Legacy row (no typed terminal reason): ADR SS21.2, computed not stored.
    if status == "failed":
        if getattr(run, "executor_cancelled", None):
            return RUN_RESULT_CANCELLED, True
        if getattr(run, "executor_timed_out", None):
            return RUN_RESULT_TIMED_OUT, True
        if getattr(run, "executor_interrupted_by_restart", None) or (
            getattr(run, "failure_reason", None) == "resume_interrupted_by_restart"
        ):
            return RUN_RESULT_INTERRUPTED, True
        return RUN_RESULT_FAILED, True
    if status == "completed":
        outcome = getattr(run, "outcome", None)
        epilogue = getattr(run, "completion_epilogue_state", None)
        if outcome in ("clarification_required", "confirmation_required"):
            return RUN_RESULT_AWAITING_USER, True
        if outcome == "blocked":
            return RUN_RESULT_BLOCKED, True
        if outcome in ("resolved", "no_changes_required"):
            if epilogue in ("incomplete", "unknown_outcome"):
                return RUN_RESULT_COMPLETED_UNVERIFIED, True
            return RUN_RESULT_SUCCEEDED, True
        return RUN_RESULT_TURN_COMPLETED, True
    # Unknown status value: be explicit rather than guess.
    return RUN_RESULT_FAILED, True


_SAFE_DETAIL = re.compile(r"[^a-z0-9_:,\- ]")


def bounded_detail(text: str | None, *, limit: int = 160) -> str | None:
    """Machine-formed, length-bounded detail (never agent text): keeps only a
    conservative character set so it can never carry secrets or prose."""
    if not text:
        return None
    return _SAFE_DETAIL.sub("", text.lower())[:limit] or None
