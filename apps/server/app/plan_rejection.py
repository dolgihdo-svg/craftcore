"""Pure constants of Plan Reject Terminalization
(docs/decisions/plan-reject-terminalization-adr.md).

One definition of the "Plan-PEO" set (ADR SS7) shared by the Reject branch,
the `claim_continuation` fail-closed guard and the Device History branch, plus
the fixed operator-facing system-message literals (ADR SS11.1). No I/O.
"""

from __future__ import annotations

# ADR SS7: exactly the four managed-machine (tool_id, action) Plan pairs. Every
# other external-PEO keeps the pre-existing Reject behavior. Public Distribution
# ADR §5.7.1 seam S-3: the pairs are private-edition data
# (`managed_machine_tool_definitions`, loaded by an explicit, name-checked
# `except ModuleNotFoundError`). Where that module is absent the set is EMPTY,
# so `is_plan_peo` is always false, no Plan-PEO exists and the SQL condition below
# matches no row -- never a silent "everything is a Plan".
try:
    from .managed_machine_tool_definitions import PLAN_PEO_PAIRS
except ModuleNotFoundError as _definitions_error:
    if _definitions_error.name != f"{__package__}.managed_machine_tool_definitions":
        raise
    PLAN_PEO_PAIRS: frozenset[tuple[str, str]] = frozenset()


def is_plan_peo(tool_id: str | None, action: str | None) -> bool:
    return (tool_id, action) in PLAN_PEO_PAIRS


def plan_peo_pairs_sql_condition(alias: str) -> str:
    """SQL boolean over `<alias>.tool_id` / `<alias>.action` for the Plan
    pairs. Built only from the constant above (no caller-supplied text). With no
    pairs (no managed-machine Tools) it is the constant `FALSE`."""
    if not PLAN_PEO_PAIRS:
        return "FALSE"
    clauses = [
        f"({alias}.tool_id = '{tool_id}' AND {alias}.action = '{action}')"
        for tool_id, action in sorted(PLAN_PEO_PAIRS)
    ]
    return "(" + " OR ".join(clauses) + ")"


# ADR SS11.1: fixed literals, never interpolated with PEO/Run/agent data.
PLAN_REJECTED_MESSAGE = "План отклонён пользователем. Выполнение остановлено."
PLAN_REJECTED_MESSAGE_WITH_EXECUTING = (
    "План отклонён пользователем. Выполнение остановлено. "
    "Уже запущенные операции могут продолжать выполняться; их результаты фиксируются отдельно."
)

# ADR SS12.3: the fixed rejection signal (operator-approved text). A constant
# with no substitutions -- never built from PEO/Run/Chat data -- prepended to
# the next operator message only when a rejected Plan's native session is
# resumed. Informational only; it grants no authority (ADR SS12.6).
PLAN_REJECTION_SIGNAL = (
    "CraftCore platform notice: the operator rejected the Plan you proposed earlier "
    "in this session. Do not execute it and do not recreate it automatically. "
    "Follow the operator's new instructions in this message. Any new Plan requires "
    "the normal approval process."
)
PLAN_REJECTION_SIGNAL_MAX_BYTES = 1024
