"""Role-Aware Prompt Builder -- Generate Prompt: prompt composition for
the one-shot, unpersisted draft-generation call (docs/decisions/
role-aware-prompt-builder-product-capability-foundation-phase2-adr.md).

Reuses build_workspace_context_text() (orchestrator_recommendation.py) for
bounded Workspace context and platform_role_store.py for the
platform-owned target role contract (Phase 2 SS5.6) -- no new
context-aggregation endpoint. This module has no agent-specific branching:
generated content is agent-neutral (Phase 1 SS5.9, unchanged).
"""

from __future__ import annotations

from .agent_interaction_history_store import AgentInteractionHistoryStore
from .artifact_store import ArtifactStore
from .chat_store import ChatStore
from .orchestrator_recommendation import build_workspace_context_text
from .platform_role_store import PlatformRoleStore
from .project_store import ProjectStore
from .prompt_generation_declaration import augment_prompt
from .workspace_memory_store import WorkspaceMemoryStore
from .workspace_update_proposal_decision_store import WorkspaceUpdateProposalDecisionStore

# ADR SS5.6/SS5.7: "non-empty, past a minimal length" -- a deterministic,
# non-agent check performed before any agent call. The exact threshold is
# an implementation detail the ADR does not fix.
MIN_USER_INTENT_LENGTH = 8


class RoleNotAvailableError(Exception):
    """The requested target role does not resolve against the platform
    Roles Library (ADR SS5.7's second/third deterministic-refusal case)
    -- caller turns this into a missing_prerequisite response, never a
    partial draft.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def build_prompt_generation_prompt(
    *,
    project_store: ProjectStore,
    workspace_memory_store: WorkspaceMemoryStore,
    artifact_store: ArtifactStore,
    chat_store: ChatStore,
    agent_interaction_history_store: AgentInteractionHistoryStore,
    decision_store: WorkspaceUpdateProposalDecisionStore,
    platform_role_store: PlatformRoleStore,
    project_id: str,
    workspace_id: str,
    workspace_path: str,
    target_role: str,
    user_intent: str,
) -> str:
    """Composes the one prompt sent to the selected agent.

    Raises RoleNotAvailableError if target_role does not resolve against
    the platform Roles Library (SS5.6). workspace_path is used only for
    build_workspace_context_text()'s bounded Workspace context below,
    never for role resolution. The caller is responsible for the
    empty/too-short user_intent check and for confirming the Workspace
    itself exists before calling this -- both need no role resolution or
    context read at all.
    """
    resolved = await platform_role_store.get_role_by_name(target_role)
    if resolved is None:
        raise RoleNotAvailableError(
            f'No role contract named "{target_role}" was found in the '
            "platform Roles Library."
        )
    canonical_role_name, contract = resolved

    context = await build_workspace_context_text(
        project_store=project_store,
        workspace_memory_store=workspace_memory_store,
        artifact_store=artifact_store,
        chat_store=chat_store,
        agent_interaction_history_store=agent_interaction_history_store,
        decision_store=decision_store,
        project_id=project_id,
        workspace_id=workspace_id,
    )
    if context is None:
        # The caller already confirmed the Workspace exists; reaching here
        # would mean it disappeared between that check and this call.
        raise RuntimeError("Workspace context could not be built.")

    base_prompt = (
        f"{context}\n\n"
        f"Task intent: {user_intent}\n\n"
        "You are constructing one draft prompt that will invoke the "
        f'"{canonical_role_name}" role in this repository for the task '
        "intent above. The authoritative contract for that role follows; "
        "read it and use it, together with the intent and context above, "
        "to decide whether they are actually sufficient to begin that "
        "role's work -- never restate or summarize this contract's own "
        "content in the draft itself.\n\n"
        f"--- Role contract ({canonical_role_name}) ---\n"
        f"{contract}\n"
        "--- End role contract ---"
    )
    return augment_prompt(base_prompt)
