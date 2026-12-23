"""Reconciled Turn Text: the safe, provider-neutral, event-local declaration
extraction and prose-reconciliation contract fixed by
docs/decisions/role-completion-reporting-epilogue-adr.md SS6.4/SS6.10.

A provider turn's reply is represented as an ORDERED list of Normalized
Provider Text Events (SS6.4.1) -- the smallest complete message unit the
provider's own native protocol already demarcates as one finished message
(for Codex: one `item.completed`/`agent_message` `--json` JSONL event; for a
provider whose native output already resolves to a single assembled text
field per turn -- Claude Code's `result`, Gemini CLI's `response` -- that
field IS the one event of a singleton list). The existing declaration
parsers (`codex_artifact_producer.parse_declarations`,
`tool_invocation_declaration.parse_tool_invocation_declarations`,
`codex_outcome_declaration.parse_outcome_declaration`) are never modified --
this module only calls each of them once per event and then combines the
already-independently-parsed results, so no declaration fence can ever be
synthesized across an event boundary (SS6.4.2, Revision 1 Finding 1).

Prose reconciliation runs only AFTER event-local declaration extraction: the
final human-readable text is the in-order concatenation of each event's own
already-declaration-stripped remainder (SS6.4.3).

SS6.10 fixes three distinguishable, non-confusable text states for a
provider turn's reply, used to fix the "symptom A" placeholder bug
(a declaration-only reply must never be persisted as "<Provider> completed
without a response."):

  - "has_text"           -- the reconciled prose is non-empty.
  - "declarations_only"  -- at least one event carried non-empty raw text,
                             but ALL of it was consumed by valid structural
                             declarations, leaving no prose.
  - "truly_empty"        -- every event's raw text was itself empty (the
                             provider emitted no text event at all for this
                             turn).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence

from .codex_artifact_producer import MAX_DECLARED_ARTIFACTS, parse_declarations
from .codex_outcome_declaration import (
    _BLOCK_PATTERN as _OUTCOME_BLOCK_PATTERN,
    parse_outcome_declaration,
)
from .tool_invocation_declaration import (
    ToolInvocationDeclaration,
    _BLOCK_PATTERN as _TOOL_INVOCATION_BLOCK_PATTERN,
    parse_tool_invocation_declarations,
)

ReconciledTurnTextStatus = Literal["has_text", "declarations_only", "truly_empty"]


@dataclass(frozen=True)
class ReconciledTurnText:
    text: str
    status: ReconciledTurnTextStatus
    produced_artifact_declarations: list[str]
    tool_invocation_declarations: list[ToolInvocationDeclaration]
    outcome: str | None
    outcome_summary: str | None


def build_reconciled_turn_text(events: Sequence[str]) -> ReconciledTurnText:
    """SS6.4/SS6.10: build the Reconciled Turn Text for one provider turn
    from its ordered list of Normalized Provider Text Events.

    `events` MAY contain empty strings (a normalized event carrying no
    text) -- they contribute nothing and never affect ordering of the
    others. An empty `events` sequence is equivalent to a single empty
    event.
    """
    normalized_events = [event or "" for event in events]

    if not any(event.strip() for event in normalized_events):
        return ReconciledTurnText(
            text="",
            status="truly_empty",
            produced_artifact_declarations=[],
            tool_invocation_declarations=[],
            outcome=None,
            outcome_summary=None,
        )

    produced_seen: set[str] = set()
    produced_artifacts: list[str] = []
    prose_parts: list[str] = []

    # SS6.4.2: cross-event multiplicity for `toolinvocation`/`chatrunoutcome`
    # is counted by STRUCTURAL block presence (fence open+close), not by
    # whether the block happened to parse into valid declarations -- a
    # malformed-but-present block in a second event still makes the whole
    # turn's toolinvocation/outcome multiplicity indeterminate, exactly
    # mirroring the existing single-string "more than one matched block ->
    # malformed" discipline, now counted across this turn's events.
    tool_invocation_events: list[int] = []
    tool_invocation_by_event: dict[int, list[ToolInvocationDeclaration]] = {}
    outcome_events: list[int] = []
    outcome_by_event: dict[int, tuple[str | None, str | None]] = {}

    for index, raw_event in enumerate(normalized_events):
        text = raw_event

        # producedartifact: parsed independently per event; the union of
        # every event's own already-valid declarations is deduplicated by
        # first occurrence and capped at MAX_DECLARED_ARTIFACTS, applied
        # across events (SS6.4.2) -- codex_artifact_producer.parse_declarations
        # itself is not modified and keeps applying its own per-event cap
        # and per-event dedup unchanged.
        text, event_artifacts = parse_declarations(text)
        for filename in event_artifacts:
            if filename in produced_seen:
                continue
            if len(produced_artifacts) >= MAX_DECLARED_ARTIFACTS:
                continue
            produced_seen.add(filename)
            produced_artifacts.append(filename)

        tool_invocation_block_present = bool(_TOOL_INVOCATION_BLOCK_PATTERN.search(text))
        text, event_tool_invocations = parse_tool_invocation_declarations(text)
        if tool_invocation_block_present:
            tool_invocation_events.append(index)
            tool_invocation_by_event[index] = event_tool_invocations

        outcome_block_present = bool(_OUTCOME_BLOCK_PATTERN.search(text))
        text, event_outcome, event_outcome_summary = parse_outcome_declaration(text)
        if outcome_block_present:
            outcome_events.append(index)
            outcome_by_event[index] = (event_outcome, event_outcome_summary)

        prose_parts.append(text)

    if len(tool_invocation_events) == 1:
        tool_invocations = tool_invocation_by_event[tool_invocation_events[0]]
    else:
        # Zero -> naturally none declared. More than one -> SS6.4.2
        # multiplicity rule: the whole turn's toolinvocation declaration is
        # malformed -- none of them execute.
        tool_invocations = []

    if len(outcome_events) == 1:
        outcome, outcome_summary = outcome_by_event[outcome_events[0]]
    else:
        outcome, outcome_summary = None, None

    reconciled_text = "\n\n".join(part for part in prose_parts if part).strip()

    if reconciled_text:
        status: ReconciledTurnTextStatus = "has_text"
    else:
        # At least one event had non-blank raw text (checked above, so this
        # is not "truly_empty"), but every event's own remainder ended up
        # empty -- SS6.10 case 2.
        status = "declarations_only"

    return ReconciledTurnText(
        text=reconciled_text,
        status=status,
        produced_artifact_declarations=produced_artifacts,
        tool_invocation_declarations=tool_invocations,
        outcome=outcome,
        outcome_summary=outcome_summary,
    )


def describe_declarations_only(
    provider_name: str,
    reconciled: ReconciledTurnText,
    produced_artifact_filenames: Sequence[str],
) -> str:
    """SS6.10 case 2: a non-fabricated, purely declaration-derived
    human-readable stand-in for a turn whose entire raw text was consumed
    by valid structural declarations. Never invents prose the model did not
    itself produce -- every fragment below is read directly off an already
    -parsed declaration.
    """
    parts: list[str] = []
    if produced_artifact_filenames:
        parts.append(
            "created " + ", ".join(produced_artifact_filenames)
            if len(produced_artifact_filenames) == 1
            else f"created {len(produced_artifact_filenames)} files: "
            + ", ".join(produced_artifact_filenames)
        )
    if reconciled.tool_invocation_declarations:
        tool_names = ", ".join(
            f"{declaration.tool_id}/{declaration.action}"
            for declaration in reconciled.tool_invocation_declarations
        )
        parts.append(f"requested: {tool_names}")
    if reconciled.outcome:
        parts.append(f"outcome: {reconciled.outcome}")

    if not parts:
        return f"{provider_name} responded with a structured declaration only (no additional text)."
    return f"{provider_name} responded with a structured declaration only -- " + "; ".join(parts) + "."
