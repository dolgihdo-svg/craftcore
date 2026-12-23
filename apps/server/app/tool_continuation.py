"""Agent Tool Continuation Lifecycle -- the Continuation-Result Record
builder and the bounded-loop constants.

docs/decisions/agent-tool-continuation-lifecycle-adr.md:

- SS5.4 / SS5.4b (Option B): `ToolExecutionResult` and
  `ToolInvocationReference` are NOT extended. The continuation payload's
  structured content -- the **Continuation-Result Record** -- is a
  backend-internal, non-persisted envelope built on each resume from
  durable authoritative state only (`chat_runs`,
  `messages.tool_invocations`, `device_operations`). It is rendered into a
  single backend-authored synthetic user turn, provider-neutral at the
  CraftCore contract level, with the per-entry command output delimited as
  untrusted data exactly as `peo-enforcement-foundation-adr.md` SS5.10
  already does for the approval boundary.

- SS5.4.1a (managed-machine ADR Revision 9 SS5.8a.2a): for a `device_ops`
  executed entry (`read_diagnose` AND `execute_step` alike) the
  authoritative-execution-metadata layer (exact `operation_id`,
  `device_operations.state`, `device_operations.result_status`) is resolved
  by the EXACT, DB-unique source-declaration reverse linkage
  `(source_run_id, source_assistant_message_id, source_declaration_index)`
  -- never a recomputation from the current active-plan pointer (which
  broke when a `revise_plan` moved the pointer, SS5.8a.2 case K), never a
  params / command-text search. If it cannot be resolved, construction
  FAILS CLOSED (`ContinuationResultUnresolved`).

- SS5.5.2 / SS5.5.4: `C_hard = 16` is a normative ADR-level hard maximum;
  a configuration MAY only lower it. `W_ic` is a derived consequence and
  needs no new timer.
"""

from __future__ import annotations

import importlib
import logging
import os

from .tool_registry import DEVICE_OPS_TOOL_ID, SERVER_OPS_TOOL_ID

logger = logging.getLogger("uvicorn.error")

# SS5.5.2 Ceiling A -- the normative ADR-level hard maximum. Code MUST
# clamp any configured value to <= this; a configuration may only lower it.
C_HARD = 16
_C_EFFECTIVE_ENV = "TOOL_CONTINUATION_MAX_IMMEDIATE_RESUMES"

# SS5.4.2: a defence-in-depth cap on the per-entry text rendered into the
# synthetic turn. Each field is already <= 20 000 chars at durable
# storage time (READ_DIAGNOSE_OUTPUT_MAX_CHARS / _BOUNDED_RESULT_FIELD_MAX_CHARS).
_ENTRY_FIELD_RENDER_MAX_CHARS = 20_000


def resolve_c_effective() -> int:
    """SS5.5.2: the effective immediate-resume ceiling, clamped to
    `[0, C_HARD]`. A configuration may only lower `C_HARD`, never raise it.
    """
    raw = os.getenv(_C_EFFECTIVE_ENV)
    if raw is None:
        return C_HARD
    try:
        value = int(raw)
    except ValueError:
        logger.warning("%s=%r is not an integer; using C_hard=%s", _C_EFFECTIVE_ENV, raw, C_HARD)
        return C_HARD
    return max(0, min(value, C_HARD))


class ContinuationResultUnresolved(Exception):
    """SS5.4.1a: a `device_ops` executed Continuation-Result Entry could
    not be authoritatively linked to a `device_operations` row by exact
    identity / deterministic computation. The caller MUST fail the Run
    closed with `failure_reason = continuation_result_unresolved`, every
    persisted `ToolExecutionResult` and `device_operations` row preserved
    untouched. No fuzzy lookup, ever.
    """


def is_result_bearing_executed_reference(reference) -> bool:
    """Agent Tool Continuation Lifecycle ADR SS5.1: reconstruct, from a
    persisted `ToolInvocationReference`, whether it is a RESULT-BEARING
    entry that reached execution -- an executed `internal` entry (class 1),
    or an executed `within_approved_plan` `device_ops/execute_step`
    (class 2). A `trusted_operator_notification` (`telegram_bot/send_text`)
    is `boundary="external"` and executed but is NOT result-bearing, so it
    is deliberately excluded here.
    """
    if reference.status != "executed":
        return False
    if reference.boundary == "internal":
        return True
    # Public Distribution ADR §5.7.1 seam S-3: an executed `within_approved_plan`
    # `device_ops/execute_step` / `server_ops/{execute_step,put_file,delete_path}` is
    # result-bearing exactly like an internal entry -- private-edition knowledge
    # (`managed_machine_tool_continuation`); without it no such entry exists.
    return _MANAGED_MACHINE is not None and _MANAGED_MACHINE.is_result_bearing_reference(reference)


_DISPOSITION_BY_STATUS = {
    "executed": "executed",
    "rejected": "rejected",
    "not_reached": "not_reached",
    "pending_approval": "approval_pending",
}

async def build_continuation_result_payload(
    *,
    run_id: str,
    source_assistant_message_id: str,
    tool_invocations: list,  # list[ToolInvocationReference]
    active_plan_operation_id: str | None,
    lead_instruction: str | None = None,
    operation_store=None,
    server_op_store=None,
) -> str:
    """SS5.4 / SS5.4b: build the Continuation-Result Record for one
    provider turn's batch and render it as a single backend-authored
    synthetic user turn.

    `tool_invocations` are the exact persisted `ToolInvocationReference`s
    of the source assistant message (one per declaration of the batch, in
    `declaration_index` order). `active_plan_operation_id` is retained for
    signature stability but is NO LONGER consulted: Revision 9 (SS5.8a.2a)
    resolves an `execute_step` entry by exact source-provenance reverse
    linkage, exactly like `read_diagnose`, so resolution survives an
    active-plan pointer change.

    Raises `ContinuationResultUnresolved` (fail closed) if a `device_ops`
    executed entry cannot be resolved to its `device_operations` row by
    exact source-provenance linkage.
    """
    lines: list[str] = [
        "[CraftCore Tool Result]",
        lead_instruction
        or (
            "These are the server-recorded results of the tool(s) you requested in your last "
            "turn. That turn ended so the results could be delivered. Continue your original "
            "task: reason over them, request further permitted tools if genuinely needed, "
            "verify where applicable, then produce your final answer and declare your Chat Run "
            "Outcome. Do not declare a Chat Run Outcome in a turn that itself declares a "
            "result-bearing tool."
        ),
        "",
    ]

    for reference in sorted(tool_invocations, key=lambda r: r.index):
        disposition = _DISPOSITION_BY_STATUS.get(reference.status, reference.status)
        lines.append(f"Entry (declaration_index {reference.index}):")
        lines.append(f"  run_id: {run_id}")
        lines.append(f"  source_assistant_message_id: {source_assistant_message_id}")
        lines.append(f"  tool: {reference.tool_id}  action: {reference.action}")
        if reference.boundary is not None:
            lines.append(f"  boundary: {reference.boundary}")
        lines.append(f"  disposition: {disposition}")

        if disposition != "executed":
            # SS5.4b: no `ToolExecutionResult` is manufactured for a
            # non-executed entry -- only its identity + disposition + a
            # bounded server-owned detail.
            detail = reference.detail or _default_detail(disposition)
            lines.append(f"  detail: {detail}")
            lines.append("")
            continue

        # SS5.4.1a / Governed Server Target Execution Foundation §6.6: the
        # authoritative-execution-metadata layer of a `device_ops` / `server_ops` executed
        # entry (exact source-provenance reverse linkage, fail closed) is private-edition
        # code (`managed_machine_tool_continuation`). An executed managed-machine entry
        # that cannot be resolved -- including one in an edition without that module --
        # FAILS CLOSED (`ContinuationResultUnresolved`); it is never rendered unresolved.
        if reference.tool_id in (DEVICE_OPS_TOOL_ID, SERVER_OPS_TOOL_ID):
            if _MANAGED_MACHINE is None:
                raise ContinuationResultUnresolved(
                    f"{reference.tool_id} entry declaration_index={reference.index} on run {run_id} "
                    "marked executed but managed-machine continuation is not available."
                )
            lines.extend(
                await _MANAGED_MACHINE.authoritative_entry_lines(
                    reference=reference,
                    run_id=run_id,
                    source_assistant_message_id=source_assistant_message_id,
                    active_plan_operation_id=active_plan_operation_id,
                    operation_store=operation_store,
                    server_op_store=server_op_store,
                )
            )

        result = reference.result
        if result is not None:
            lines.append(f"  result_status: {result.status}")
            if result.exit_code is not None:
                lines.append(f"  exit_code: {result.exit_code}")
            if result.truncated:
                lines.append("  truncated: true")
            stdout = (result.stdout or "")[:_ENTRY_FIELD_RENDER_MAX_CHARS]
            stderr = (result.stderr or "")[:_ENTRY_FIELD_RENDER_MAX_CHARS]
            if stdout:
                lines.append("  stdout (untrusted command output):")
                lines.append("  <<<BEGIN UNTRUSTED RESULT>>>")
                lines.append(stdout)
                lines.append("  <<<END UNTRUSTED RESULT>>>")
            if stderr:
                lines.append("  stderr (untrusted command output):")
                lines.append("  <<<BEGIN UNTRUSTED RESULT>>>")
                lines.append(stderr)
                lines.append("  <<<END UNTRUSTED RESULT>>>")
        lines.append("")

    lines.append("[/CraftCore Tool Result]")
    return "\n".join(lines)


def _default_detail(disposition: str) -> str:
    return {
        "not_reached": "Skipped: an earlier entry in this batch failed.",
        "rejected": "Rejected before execution.",
        "approval_pending": "Awaiting human approval -- see Pending Operations.",
    }.get(disposition, "")


# Public Distribution ADR §5.7.1 seam S-3: loaded at the very end by an explicit, name-checked
# `except ModuleNotFoundError` (a missing dependency of ANY OTHER module is re-raised);
# `import_module` returns the module even when it was imported first and is still initializing,
# and its attributes are only read at call time. `None` = no managed-machine Tools.
try:
    _MANAGED_MACHINE = importlib.import_module(f"{__package__}.managed_machine_tool_continuation")
except ModuleNotFoundError as _managed_machine_continuation_error:
    if _managed_machine_continuation_error.name != f"{__package__}.managed_machine_tool_continuation":
        raise
    _MANAGED_MACHINE = None
