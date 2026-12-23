"""Shared Tool Invocation Request declaration protocol.

Implements the structural contract fixed by
docs/decisions/agent-tool-invocation-foundation-adr.md SS5.2: a new, third,
independent, backend-parsed fenced-block declaration, added to the same
family as codex_outcome_declaration.py's chatrunoutcome block and each
agent's own producedartifact block. This module has no agent-specific
mechanics -- it operates only on prompt text and reply text -- so it is
reused unchanged by every one of the five real chat agents: Codex
(codex_runner.py), Claude Code (claude_runner.py), MiMo Code
(mimo_runner.py), Gemini CLI (gemini_runner.py), and Qwen Code CLI
(qwen_code_runner.py).

Structural detection (fence pair present, JSON body well-formed) is
independent from per-entry semantic/schema validation, which happens one
layer up in tool_invocation_execution.py against the Tool Registry and each
Tool Invocation Action's own params schema (ADR SS5.3) -- this module never
imports tool_registry.py or any Tool Execution module, and never rejects a
declaration for naming an unknown tool_id/action; it only enforces the
declaration block's own shape.

A declared entry's position in the JSON array (1-based) is its "small local
sequence id" (ADR SS5.2) -- there is no separate agent-declared seq field to
get wrong, out of order, duplicated, or skipped.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

logger = logging.getLogger("ai_platform.tool_invocation_declaration")

MAX_DECLARED_TOOL_INVOCATIONS = 10

# A declared `params` field value is one of these JSON primitives, a flat
# array whose every element is one of these primitives, OR (Governed Remote
# Cleanup Foundation ADR SS4.2) a flat array whose every element is a
# ONE-LEVEL flat object -- every key a string, every value one of these same
# primitives (e.g. `proposed_deletions`: [{"path": ..., "kind": ...,
# "recursive": ..., "reason": ...}]). A bare (non-array) params value is
# never an object, and an array element's own object may never itself hold a
# nested object or a nested array -- deeper nesting is always rejected (see
# `_parse_entry` / `_is_flat_object`).
_DECLARATION_PRIMITIVE_TYPES: tuple[type, ...] = (str, int, float, bool, type(None))


def _is_declaration_primitive(value: object) -> bool:
    return isinstance(value, _DECLARATION_PRIMITIVE_TYPES)


def _is_flat_object(value: object) -> bool:
    """Governed Remote Cleanup Foundation ADR SS4.2: the narrow, additive
    extension to the declaration wire format -- a flat, ONE-LEVEL object
    permitted only as an element of a params array (never as a bare params
    value). Every key must be a string; every value must itself be a
    declaration primitive (str/int/float/bool/None) -- never another object,
    never an array. This keeps the extension exactly one level deep: an
    object nested inside this object's own values, or an array nested inside
    it, both fail this check and are rejected by the caller.
    """
    if not isinstance(value, dict):
        return False
    for key, inner in value.items():
        if not isinstance(key, str):
            return False
        if not _is_declaration_primitive(inner):
            return False
    return True


_BEGIN = "BEGIN TOOL INVOCATION DECLARATION"
_END = "END TOOL INVOCATION DECLARATION"
_BLOCK_PATTERN = re.compile(r"```toolinvocation[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class ToolInvocationDeclaration:
    """One structurally well-formed declared entry.

    `index` is the entry's 1-based position within the declared batch --
    the only identifier a later entry's `"$<index>.artifact_id"`
    correlation reference (ADR SS5.2) may point at. Telegram MTProto
    Outbound Delivery Phase 1 (docs/decisions/
    telegram-mtproto-outbound-delivery-phase1-adr.md SS5.6) generalizes
    this to also permit `"$<index>.telegram_user_id"`, pointing at an
    earlier `lookup_recipient` entry's own "found_unique" result -- the
    actual pattern lives in tool_invocation_execution.py's
    _CORRELATION_PATTERN, not here; this module only enforces the
    structural shape (a string value), never the specific field name.
    """

    index: int
    tool_id: str
    action: str
    params: dict[str, object]


def instruction_text(*, tool_result_continuation: bool = True) -> str:
    """The static, code-version-stable Tool Invocation declaration contract.
    Shared by the legacy `augment_prompt()` below and by the Stable
    Instruction Set renderer (stable_instruction_set.py) so both deliver the
    exact same bytes.
    """
    # Agent Tool Continuation Lifecycle
    # (docs/decisions/agent-tool-continuation-lifecycle-adr.md SS5.1/SS5.11
    # / Increment 6): on a provider that supports the lifecycle (Codex,
    # Claude Code, Qwen Code) a declared result-bearing tool (any internal
    # tool, or an approved-plan step) also ends the turn and the agent is
    # resumed with the recorded result(s). SS5.15.1 item 3: on a provider
    # that does not support it yet (Gemini CLI, MiMo Code) the injected
    # text MUST NOT promise post-tool reasoning, so the agent never emits a
    # dangling "I will now determine..." as its final answer.
    if tool_result_continuation:
        continuation_clause = (
            "Declaring a result-bearing tool -- ANY internal-boundary tool, or an approved-plan "
            "execution step -- also ends this turn. You will be automatically resumed in this same "
            "task, in this same conversation, with the server-recorded result of every such tool. "
            "Reason over the result(s), request further permitted tools if genuinely needed, verify "
            "where applicable, and only then produce your final answer. Do not declare a final Chat "
            "Run Outcome in a turn that declares a result-bearing tool -- declare the Outcome only "
            "in the terminating turn, after you have seen the result(s)."
        )
    else:
        continuation_clause = (
            "On this agent, a declared internal-boundary tool's result is recorded and shown but is "
            "NOT returned to you for further reasoning within this same task. Do not end your reply "
            "with a statement that you will next inspect or act on a tool result you have not yet "
            "seen; either complete what you can now or ask a plain clarifying question."
        )
    instruction = (
        "If, and only if, carrying out this exact message requires invoking a registered Tool Action, "
        "declare an ordered list of Tool Invocation Requests using exactly:\n"
        "```toolinvocation\n"
        f"{_BEGIN}\n"
        "[\n"
        '  {"tool_id": "<tool id>", "action": "<action>", "params": {}}\n'
        "]\n"
        f"{_END}\n"
        "```\n"
        "The value must be a single JSON array, in the order the actions should run. Each entry's position in the "
        "array (first, second, ...) is its sequence number. `params` must be a flat JSON object: each field value "
        "is a JSON primitive (string, number, boolean, null), a flat array of JSON primitives (for a field the "
        "action's schema defines as a list, e.g. an ordered list of planned actions), a flat array of ONE-LEVEL "
        "flat objects (for a field the action's schema defines as a list of structured entries, e.g. "
        '`proposed_deletions": [{"path": "...", "kind": "...", "recursive": true, "reason": "..."}]` -- every key a '
        "string, every value itself one of the same primitives, never another object or array inside it), or -- "
        "where applicable -- the same-batch correlation reference below. A params field's own value is never a bare "
        "nested object, an object inside an array element may never itself hold a nested object or nested array, "
        "and no field ever holds a raw command string, argv, URL, HTTP method, or free-form text standing in for a "
        'structured parameter. The only non-literal scalar value a params field may hold is a same-batch reference '
        'of the exact form "$<n>.artifact_id", resolving to the artifact_id produced by an earlier, '
        "already-completed entry in this same declared list. "
        "Declare an invocation only when the current user message unambiguously authorizes that specific action. "
        "When it is not clear whether an action is authorized, either omit that uncertain entry (declaring only the "
        "unambiguous part, or nothing at all) or ask a plain clarifying question in your ordinary reply text instead "
        "of declaring it -- never guess. Omit the block entirely when no Tool Action is needed.\n"
        # PEO Enforcement Foundation (docs/decisions/
        # peo-enforcement-foundation-adr.md SS5.27): tell the agent an
        # approval-gated entry ends the turn and that it will be resumed
        # with the operator's decision and the operation result(s).
        # Telegram Bot Completion Notification ADR SS5.15: keyed to actions
        # that actually require approval, not to `boundary` alone --
        # `telegram_bot/send_text` is `external` but does not pause.
        "Declaring an entry whose action requires human approval ends this turn. Every `external`-boundary "
        "action requires approval EXCEPT `telegram_bot/send_text`, which is a trusted informational "
        "notification: it executes immediately, delivers one short message to the fixed operator-owned "
        "destination, creates no Pending External Operation, and does not pause the turn. Never use it to "
        "announce that a task is finished -- the platform delivers the completion notification itself. Declare at most one "
        "`telegram_bot/send_text` entry per turn -- a turn declaring more than one is rejected in its entirety, "
        "so do not add a redundant one. "
        "For an approval-gated entry, the operator will Approve or Reject each requested operation, and you will "
        "then be automatically resumed in this same task -- same conversation -- with the operator's decision and "
        "the result of every operation. "
        "When you request approval in a turn, do not also declare a final Chat Run Outcome in that turn: declare the "
        "Outcome only in the terminating turn, after you have seen the operation result(s) and finished the task.\n"
        f"{continuation_clause}"
    )
    return instruction


def augment_prompt(prompt: str, *, tool_result_continuation: bool = True) -> str:
    instruction = instruction_text(tool_result_continuation=tool_result_continuation)
    return f"{prompt}\n\n{instruction}"


def parse_tool_invocation_declarations(reply: str) -> tuple[str, list[ToolInvocationDeclaration]]:
    """Returns (cleaned_reply, declarations).

    Mirrors codex_outcome_declaration.py's own structural-match discipline:
    zero matches -> no declarations; exactly one structurally matched block
    is parsed; more than one is malformed in its entirety (the parser must
    not guess which one is authoritative) -- every matched block is still
    stripped from the visible reply either way.

    PEO Enforcement Foundation (docs/decisions/
    peo-enforcement-foundation-adr.md SS5.2/SS5.4a) -- Browser Verification
    correction: a *declaration-only* reply (the agent emits only the
    ```toolinvocation``` block, with no human-readable prose) is a fully
    valid Tool Invocation turn. The declarations are the point of that
    turn, so they MUST reach process_tool_invocation_batch even though
    stripping the block leaves the visible reply empty. Only when the
    block produced NO valid declaration (a malformed block) is the
    original, unstripped reply preserved instead -- so a genuinely empty
    outcome still shows the user what the agent tried, mirroring
    codex_outcome_declaration.py.
    """
    matches = list(_BLOCK_PATTERN.finditer(reply))

    declarations: list[ToolInvocationDeclaration] = []
    if len(matches) == 1:
        declarations = _parse_block_body(matches[0].group(1))
    elif len(matches) > 1:
        logger.info("Tool invocation declaration malformed reason=multiple_blocks count=%s", len(matches))

    cleaned = _BLOCK_PATTERN.sub("", reply).strip()
    if matches and not cleaned and not declarations:
        # A block was present but produced no valid declaration, and
        # stripping it leaves the visible reply empty -- preserve the
        # original reply so the turn is not a blank message (mirrors
        # codex_outcome_declaration.py). NOT reached when the block DID
        # yield valid declarations: a declaration-only reply is a
        # legitimate tool-invocation turn and its declarations must not be
        # discarded just because there is no prose alongside them.
        return reply, []

    return cleaned, declarations


def _parse_block_body(body: str) -> list[ToolInvocationDeclaration]:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) < 2 or lines[0] != _BEGIN or lines[-1] != _END:
        logger.info("Tool invocation declaration malformed reason=missing_markers")
        return []

    payload = "\n".join(lines[1:-1]).strip()
    if not payload:
        return []

    try:
        raw = json.loads(payload)
    except json.JSONDecodeError:
        logger.info("Tool invocation declaration malformed reason=invalid_json")
        return []

    if not isinstance(raw, list):
        logger.info("Tool invocation declaration malformed reason=not_array")
        return []

    declarations: list[ToolInvocationDeclaration] = []
    for position, entry in enumerate(raw, start=1):
        if len(declarations) >= MAX_DECLARED_TOOL_INVOCATIONS:
            logger.warning("Tool invocation declaration rejected reason=count_limit")
            break
        parsed_entry = _parse_entry(entry, index=position)
        if parsed_entry is None:
            logger.warning("Tool invocation declaration entry rejected reason=malformed_entry index=%s", position)
            continue
        declarations.append(parsed_entry)

    return declarations


def _parse_entry(entry: object, *, index: int) -> ToolInvocationDeclaration | None:
    if not isinstance(entry, dict):
        return None
    if set(entry.keys()) - {"tool_id", "action", "params"}:
        return None

    tool_id = entry.get("tool_id")
    action = entry.get("action")
    params = entry.get("params", {})

    if not isinstance(tool_id, str) or not tool_id:
        return None
    if not isinstance(action, str) or not action:
        return None
    if not isinstance(params, dict):
        return None
    for key, value in params.items():
        if not isinstance(key, str):
            return None
        if isinstance(value, dict):
            # A bare params value is never a JSON object -- a structured
            # object is permitted only as an ARRAY element (below), never as
            # a top-level field value. Rejected structurally here, before
            # any tool/action-specific schema validation runs.
            return None
        if isinstance(value, list):
            # A flat array of JSON primitives IS permitted -- a structured
            # Plan's `planned_actions` / `will_affect` / `will_not_affect` /
            # `risks` / `capability_scope` / `evidence`
            # (managed-machine-governance-and-device-connections-adr.md
            # SS5.21) validate against their per-action schema (ADR SS5.3),
            # not a scalars-only rule.
            if all(_is_declaration_primitive(element) for element in value):
                continue
            # Governed Remote Cleanup Foundation ADR SS4.2: a params array
            # MAY ALSO be a flat list of ONE-LEVEL, primitive-valued objects
            # -- e.g. `proposed_deletions`: [{"path": ..., "kind": ...,
            # "recursive": ..., "reason": ...}]. Every element must
            # independently be a flat object (`_is_flat_object`); a list
            # mixing primitives and objects, an array holding a
            # non-flat/deeper-nested object, or a nested array is still
            # rejected structurally here -- this extension is exactly one
            # level deep, never arbitrary/deep JSON nesting.
            if all(_is_flat_object(element) for element in value):
                continue
            return None
        # A scalar JSON primitive literal, or the one permitted
        # correlation-reference string (ADR SS5.2), passes through to
        # per-action schema validation.

    return ToolInvocationDeclaration(index=index, tool_id=tool_id, action=action, params=dict(params))
