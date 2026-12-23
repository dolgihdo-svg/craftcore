"""Platform Completion Contract (PCC): the ONE code-owned source of the
minimal, role-independent lifecycle instructions every Chat Run receives
(docs/decisions/run-completion-contract-adr.md SS5.5).

PCC is NOT a role, does not depend on AGENTS.md, governance or any role, and
is not a second declaration mechanism: it extends the existing
`chatrunoutcome` declaration (parser: `codex_outcome_declaration`) with the
lifecycle semantics the backend interprets (ADR SS6). It deliberately does
NOT instruct the agent to send any completion notification -- delivery is
backend-owned (ADR SS14); this is a restriction on the agent, not an
instruction to send.

It is consumed by exactly two delivery channels, both through
`codex_outcome_declaration.instruction_text()` (so there is no per-runner or
per-provider copy, ADR SS5.5.5):

- the Stable Instruction Set renderer (`render_execution_contract`, Claude
  `native_system` delivery), where it is part of the Execution Contract and
  therefore of `execution_contract_hash`;
- the common prompt chain (`codex_outcome_declaration.augment_prompt`, used by
  the Claude legacy, Codex, Qwen and Gemini runners).

Size budget (ADR SS5.5.2): target 1-1.5 KiB, hard upper bound 3 KiB.
"""

from __future__ import annotations

from .codex_outcome_declaration import _BEGIN, _END

# Upper bound fixed by ADR SS5.5.2; asserted by a test.
PLATFORM_COMPLETION_CONTRACT_MAX_BYTES = 3 * 1024


def instruction_text() -> str:
    return (
        "[Platform Completion Contract]\n"
        "This lifecycle contract applies to every Chat Run, whatever role or project instructions "
        "you also follow; those may add requirements to the content of your report but never "
        "override the declarations below.\n"
        "1. End your final, terminating reply with exactly one outcome declaration, using exactly:\n"
        "```chatrunoutcome\n"
        f"{_BEGIN}\n"
        "outcome: <resolved|no_changes_required|clarification_required|confirmation_required|blocked>\n"
        "summary: <optional one-line summary>\n"
        f"{_END}\n"
        "```\n"
        "Use exactly one of the five values, case-sensitive, on the `outcome:` line; the `summary:` "
        "line may be omitted. Declare at most one such block.\n"
        "- resolved: the request is fully completed.\n"
        "- no_changes_required: you checked and no changes are needed.\n"
        "- clarification_required: you need information from the user before you can continue.\n"
        "- confirmation_required: you need the user's confirmation (this is not a platform approval).\n"
        "- blocked: you cannot continue because of an obstacle you cannot resolve yourself; this is "
        "not a question to the user.\n"
        "2. Never declare `resolved` or `no_changes_required` while a question to the user is "
        "pending, or while you still wait for tool results, a platform approval or user input.\n"
        "3. Your final terminating reply IS the final report: a self-contained account of what you "
        "did, what you found and the result. The platform stores it as the permanent report, so do "
        "not repeat it in another form.\n"
        "4. The platform itself creates the final report Artifact and delivers any completion "
        "notification. Do not create a separate completion Artifact and do not send a completion "
        "notification yourself.\n"
        "[/Platform Completion Contract]"
    )
