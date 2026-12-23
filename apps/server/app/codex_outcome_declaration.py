"""Shared Chat Run Outcome declaration protocol.

Implements the exact contract fixed by
docs/decisions/chat-run-outcome-foundation-phase1-adr.md SS3.3-SS3.5: a
backend-parsed fenced block, structurally distinct from, and independent of,
codex_artifact_producer.py's/claude_artifact_producer.py's own ProducedArtifact
declaration. Outcome is a project-meaning self-report; it is never coupled to
Artifact Producer semantics and artifact creation is never a prerequisite for
it. This module has no agent-specific mechanics -- it operates only on prompt
text and reply text -- so it is reused unchanged by every caller that
declares Outcome support: Codex (codex_runner.py), Claude Code
(claude_runner.py), per
docs/decisions/chat-run-outcome-foundation-phase2-claude-code-parity-adr.md
SS3.2, MiMo Code (mimo_runner.py), per
docs/decisions/chat-run-outcome-foundation-phase3-mimo-code-parity-adr.md
SS8, Gemini CLI (gemini_runner.py), per
docs/decisions/chat-run-outcome-foundation-phase4-gemini-cli-parity-adr.md
SS3.6, and Qwen Code CLI (qwen_code_runner.py), per
docs/decisions/chat-run-outcome-foundation-phase5-qwen-code-cli-parity-adr.md
SS3.6.
"""

from __future__ import annotations

import re

MAX_SUMMARY_LENGTH = 150

_BEGIN = "BEGIN CHAT RUN OUTCOME DECLARATION"
_END = "END CHAT RUN OUTCOME DECLARATION"
_BLOCK_PATTERN = re.compile(r"```chatrunoutcome[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)

ALLOWED_OUTCOMES = frozenset(
    {
        "resolved",
        "no_changes_required",
        "clarification_required",
        "confirmation_required",
        "blocked",
    }
)


def instruction_text() -> str:
    """The static lifecycle/Outcome instruction text (shared with the Stable
    Instruction Set renderer; see tool_invocation_declaration.instruction_text).

    Run Completion Contract ADR SS5.5: this is now the Platform Completion
    Contract -- the single code-owned source, defined in
    `platform_completion_contract` and consumed here by BOTH delivery
    channels (the SIS Execution Contract and the common prompt chain). The
    import is function-local only because that module imports this module's
    declaration-format constants.
    """
    from . import platform_completion_contract

    return platform_completion_contract.instruction_text()


def augment_prompt(prompt: str) -> str:
    return f"{prompt}\n\n{instruction_text()}"


def parse_outcome_declaration(reply: str) -> tuple[str, str | None, str | None]:
    """Returns (cleaned_reply, outcome, outcome_summary).

    Structural detection (fence pair present) is independent of semantic
    validation (body content correctness) -- ADR SS3.4/SS8. A structurally
    matched block is always removed from the visible reply, even when its
    body is semantically invalid; an unterminated (no closing fence) block
    is never structurally matched and is therefore never removed.
    """
    matches = list(_BLOCK_PATTERN.finditer(reply))

    outcome: str | None = None
    outcome_summary: str | None = None
    if len(matches) == 1:
        outcome, outcome_summary = _parse_block_body(matches[0].group(1))
    # Zero matches: no declaration, outcome stays None. More than one
    # structurally matched block: malformed in its entirety (ADR SS3.4/
    # SS3.5) -- the parser must not guess which one is authoritative, so
    # outcome/outcome_summary stay None even though every matched block is
    # still stripped below.

    cleaned = _BLOCK_PATTERN.sub("", reply).strip()

    if matches and not cleaned:
        # Empty visible reply after removal (ADR SS3.4): the removal does
        # not happen -- preserve the original, unstripped reply and discard
        # any parsed outcome/summary.
        return reply, None, None

    return cleaned, outcome, outcome_summary


def parse_declaration_only_reply(reply: str) -> tuple[str | None, str | None]:
    """Returns (outcome, outcome_summary) for a reply that is exactly ONE
    structurally matched declaration block and nothing else, validated by the
    same `_parse_block_body` as `parse_outcome_declaration`.

    Run Completion Contract ADR SS13: the Completion Declaration Turn asks
    for the declaration alone, so its reply legitimately has no prose.
    `parse_outcome_declaration` keeps such a reply unstripped and discards its
    outcome (ADR SS3.4 protects a NORMAL turn from an empty visible reply), so
    the declaration-turn caller -- whose report text is the candidate turn's
    own (SS11.2) -- reads the declaration through this entry instead. A reply
    with any prose, with several blocks, or with no block yields no outcome.
    """
    matches = list(_BLOCK_PATTERN.finditer(reply))
    if len(matches) != 1 or _BLOCK_PATTERN.sub("", reply).strip():
        return None, None
    return _parse_block_body(matches[0].group(1))


def _parse_block_body(body: str) -> tuple[str | None, str | None]:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) < 2 or lines[0] != _BEGIN or lines[-1] != _END:
        return None, None

    # Blank lines inside the body carry no meaning and are not "extra
    # non-empty lines" under the ADR's malformed-trigger definition -- they
    # are dropped before field-position validation, not treated as a
    # violation.
    entries = [line for line in lines[1:-1] if line.strip() != ""]
    if len(entries) < 1 or len(entries) > 2:
        return None, None

    outcome_line = entries[0]
    if not outcome_line.startswith("outcome: "):
        return None, None
    value = outcome_line[len("outcome: ") :]
    if value not in ALLOWED_OUTCOMES:
        return None, None

    summary: str | None = None
    if len(entries) == 2:
        summary_line = entries[1]
        if not summary_line.startswith("summary: "):
            return None, None
        summary = _normalize_summary(summary_line[len("summary: ") :])

    return value, summary


def _normalize_summary(raw: str) -> str | None:
    trimmed = raw.strip()
    if not trimmed:
        return None
    if len(trimmed) > MAX_SUMMARY_LENGTH:
        # Discarded, not truncated (ADR SS3.3): an over-length summary
        # degrades to "no summary" without invalidating `outcome`.
        return None
    return trimmed
