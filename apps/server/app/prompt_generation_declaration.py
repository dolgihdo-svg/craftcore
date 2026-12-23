"""Structured missing-prerequisite declaration for Generate Prompt
(docs/decisions/role-aware-prompt-builder-product-capability-foundation-
phase1-adr.md SS5.7): mirrors codex_outcome_declaration.py's exact fenced-
block shape -- structural detection independent of semantic validation, a
malformed or ambiguous block never silently becomes a usable draft. This
module has no agent-specific mechanics; it operates only on reply text.

Unlike chatrunoutcome (which coexists with an always-shown reply), this
declaration is mutually exclusive with a draft: the same generation call
either produces a draft (no fenced block at all) or refuses with exactly
one well-formed block naming the missing prerequisite (SS5.7: "never a
partial, hedged, or best-effort draft produced anyway"). Any other shape
-- more than one block, a malformed block, or an empty reply -- resolves
to neither, so the caller fails closed instead of guessing.
"""

from __future__ import annotations

import re

_BEGIN = "BEGIN PROMPT GENERATION RESULT"
_END = "END PROMPT GENERATION RESULT"
_BLOCK_PATTERN = re.compile(r"```promptgenerationresult[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)

_STATUS_LINE = "status: missing_prerequisite"
_REASON_PREFIX = "missing_prerequisite: "


def augment_prompt(prompt: str) -> str:
    instruction = (
        "If, and only if, a specific prerequisite the role's own contract "
        "requires is missing from the intent/context above, do not write a "
        "draft at all. Instead reply with exactly:\n"
        "```promptgenerationresult\n"
        f"{_BEGIN}\n"
        f"{_STATUS_LINE}\n"
        f"{_REASON_PREFIX}<the exact missing prerequisite, one line>\n"
        f"{_END}\n"
        "```\n"
        "and nothing else -- no draft text alongside it. Otherwise, reply "
        "with the draft prompt text only: plain text ready to copy "
        "directly, no fenced code block, no commentary before or after "
        "it, and no declaration of any kind."
    )
    return f"{prompt}\n\n{instruction}"


def parse_prompt_generation_reply(reply: str) -> tuple[str | None, str | None]:
    """Returns (draft_text, missing_prerequisite) -- at most one is set.

    No fenced block: the stripped reply is the draft (None if empty).
    Exactly one well-formed block: draft_text is None, missing_prerequisite
    is the declared reason.
    More than one block, or a present-but-malformed block: both None --
    the caller must treat this as a technical failure, never as a usable
    draft and never as a guessed refusal reason.
    """
    matches = list(_BLOCK_PATTERN.finditer(reply))
    if not matches:
        draft = reply.strip()
        return (draft, None) if draft else (None, None)

    if len(matches) > 1:
        return None, None

    missing_prerequisite = _parse_block_body(matches[0].group(1))
    if missing_prerequisite is None:
        return None, None
    return None, missing_prerequisite


def _parse_block_body(body: str) -> str | None:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) < 2 or lines[0] != _BEGIN or lines[-1] != _END:
        return None

    entries = [line for line in lines[1:-1] if line.strip() != ""]
    if len(entries) != 2:
        return None

    status_line, reason_line = entries
    if status_line != _STATUS_LINE:
        return None
    if not reason_line.startswith(_REASON_PREFIX):
        return None

    reason = reason_line[len(_REASON_PREFIX) :].strip()
    return reason or None
