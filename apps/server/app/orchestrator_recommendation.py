"""User-invoked Orchestrator recommendation: prompt composition and
response shaping.

Per docs/decisions/user-invoked-orchestrator-foundation-phase1-adr.md
SS4.3/SS4.5: this module never persists anything, never mutates
Workspace-owned state, and never invokes an agent itself -- it only
assembles one fixed, platform-authored prompt from already-existing
read sources (the same endpoint set
project-intelligence-foundation-phase1-adr.md SS3.3/SS3.7 already
authorized) and bounds the agent's free-text reply for safe display.
The actual agent invocation happens in main.py, through the existing,
unmodified ChatExecutionRouter -- this module has no agent-specific
branching, mirroring codex_outcome_declaration.py's own shape (ADR
SS4.3).
"""

from __future__ import annotations

from dataclasses import dataclass

from .agent_interaction_history_store import AgentInteractionHistoryStore
from .artifact_store import ArtifactStore
from .chat_store import ChatStore
from .models import (
    AgentInteractionSessionHistoryRecord,
    ArtifactMetadata,
    ChatRunHistoryRecord,
    Project,
    WorkspaceUpdateProposalDecisionRecord,
)
from .project_store import ProjectStore
from .workspace_memory_store import WorkspaceMemoryStore
from .workspace_update_proposal_decision_store import WorkspaceUpdateProposalDecisionStore

# Bounded, not configurable -- keeps the composed prompt small and
# deterministic in size. Independent of any single source's own history
# endpoint limit (those remain unchanged, larger, agent-facing GET
# endpoints); these bounds apply only to what this module folds into one
# prompt.
_RECENT_CHAT_RUN_LIMIT = 5
_RECENT_AGENT_INTERACTION_LIMIT = 5
_RECENT_DECISION_LIMIT = 5
_RECENT_ARTIFACT_LIMIT = 5

# ADR Review Finding F5: bounded, but deliberately not the same value or
# discard-on-overflow behavior as codex_outcome_declaration.py's
# MAX_SUMMARY_LENGTH (150, discarded whole on overflow) -- this is a
# multi-sentence advisory paragraph, safely truncated for display instead
# of being discarded entirely.
ORCHESTRATOR_RECOMMENDATION_MAX_LENGTH = 4_000
_TRUNCATION_SUFFIX = " [truncated]"

# Fixed, platform-authored instruction (ADR SS4.4): never raw user-authored
# free text, never varies per agent or per request. Explicitly asks for
# analysis only, no tool/file/command use -- a prompt-level guarantee only
# (ADR SS9), not a sandbox boundary.
_ORCHESTRATOR_INSTRUCTION = (
    "You are being asked, once, for a short analysis of this project's "
    "current state -- not to make any change. Based only on the context "
    "above, write one concrete, project-specific recommendation (2-4 "
    "sentences) for what the user should do next in this project. Do not "
    "propose or make any change yourself: do not edit files, run "
    "commands, or use any tool. Reply with plain prose only -- no fenced "
    "code blocks and no structured declaration of any kind."
)


@dataclass(frozen=True)
class WorkspaceContextSources:
    """The five post-resolution reads `build_workspace_context_text()`
    itself inlined before Phase 7 (docs/decisions/
    craftcore-mcp-integration-phase7-canonical-project-context-tool-adr.md
    SS5.1), gathered by `gather_workspace_context_sources()`. Plain,
    already-successful values only -- `gather_workspace_context_sources()`
    itself is fail-fast (see its own docstring), so by the time this is
    constructed every read already succeeded.
    """

    memory_document_count: int
    artifact_records: list[ArtifactMetadata]
    chat_run_records: list[ChatRunHistoryRecord]
    agent_interaction_records: list[AgentInteractionSessionHistoryRecord]
    decision_records: list[WorkspaceUpdateProposalDecisionRecord]


# Independent Implementation Review (Phase 7 ADR SS5.1/Acceptance Criterion
# 3, Must Fix, closed): each of these five functions is the one place the
# corresponding store call is made -- both
# `gather_workspace_context_sources()` below (fail-fast, for
# `build_workspace_context_text()`) and `workspace_context.py`'s own
# `build_workspace_context()` (independently isolated per source, for the
# new canonical structured context) call these same five functions rather
# than each restating its own copy of the store call. Reusing them, not
# reimplementing them, is what keeps this a single shared data-gathering
# step instead of a second, independent context assembler.


async def _read_memory_document_count(*, workspace_memory_store: WorkspaceMemoryStore, workspace_path: str) -> int:
    return len(workspace_memory_store.list_documents(workspace_path))


async def _read_artifact_records(*, artifact_store: ArtifactStore, workspace_path: str) -> list[ArtifactMetadata]:
    return artifact_store.list_artifacts(workspace_path)


async def _read_chat_run_records(
    *, chat_store: ChatStore, project_id: str, workspace_id: str
) -> list[ChatRunHistoryRecord]:
    return await chat_store.list_chat_run_history(
        project_id=project_id,
        workspace_id=workspace_id,
        limit=_RECENT_CHAT_RUN_LIMIT,
    )


async def _read_agent_interaction_records(
    *, agent_interaction_history_store: AgentInteractionHistoryStore, project_id: str, workspace_id: str
) -> list[AgentInteractionSessionHistoryRecord]:
    return await agent_interaction_history_store.list_sessions(
        project_id=project_id,
        workspace_id=workspace_id,
        limit=_RECENT_AGENT_INTERACTION_LIMIT,
    )


async def _read_decision_records(
    *, decision_store: WorkspaceUpdateProposalDecisionStore, project_id: str, workspace_id: str
) -> list[WorkspaceUpdateProposalDecisionRecord]:
    return await decision_store.list_decisions(
        project_id=project_id,
        workspace_id=workspace_id,
        limit=_RECENT_DECISION_LIMIT,
    )


async def gather_workspace_context_sources(
    *,
    workspace_memory_store: WorkspaceMemoryStore,
    artifact_store: ArtifactStore,
    chat_store: ChatStore,
    agent_interaction_history_store: AgentInteractionHistoryStore,
    decision_store: WorkspaceUpdateProposalDecisionStore,
    workspace_path: str,
    project_id: str,
    workspace_id: str,
) -> WorkspaceContextSources:
    """The shared data-gathering step (ADR SS5.1/SS11), used by
    `build_workspace_context_text()`: the same five reads, in the same
    order, with the same store calls and the same bounds it always made --
    neither `artifact_store.list_artifacts()` nor
    `workspace_memory_store.list_documents()` gains a `limit` parameter
    here. The caller resolves the Workspace/Project first; this function
    takes the already-resolved `workspace_path` and never re-resolves
    anything itself.

    Fail-fast, exactly as the original inline code was before Phase 7's
    extraction (Independent Implementation Review, Must Fix, closed): each
    read is awaited in sequence with no surrounding `try`/`except`, so the
    first read that raises stops this function immediately -- no
    subsequent read is ever attempted, and the raised exception propagates
    unchanged to the caller. A caller needing per-source isolation instead
    (`workspace_context.py`'s own `build_workspace_context()`, for the new
    canonical structured context) does not call this function -- it calls
    the five `_read_*()` functions above directly, each independently
    wrapped, so the underlying reads are still reused rather than
    reimplemented.
    """
    memory_document_count = await _read_memory_document_count(
        workspace_memory_store=workspace_memory_store, workspace_path=workspace_path
    )
    artifact_records = await _read_artifact_records(artifact_store=artifact_store, workspace_path=workspace_path)
    chat_run_records = await _read_chat_run_records(
        chat_store=chat_store, project_id=project_id, workspace_id=workspace_id
    )
    agent_interaction_records = await _read_agent_interaction_records(
        agent_interaction_history_store=agent_interaction_history_store,
        project_id=project_id,
        workspace_id=workspace_id,
    )
    decision_records = await _read_decision_records(
        decision_store=decision_store, project_id=project_id, workspace_id=workspace_id
    )
    return WorkspaceContextSources(
        memory_document_count=memory_document_count,
        artifact_records=artifact_records,
        chat_run_records=chat_run_records,
        agent_interaction_records=agent_interaction_records,
        decision_records=decision_records,
    )


async def build_workspace_context_text(
    *,
    project_store: ProjectStore,
    workspace_memory_store: WorkspaceMemoryStore,
    artifact_store: ArtifactStore,
    chat_store: ChatStore,
    agent_interaction_history_store: AgentInteractionHistoryStore,
    decision_store: WorkspaceUpdateProposalDecisionStore,
    project_id: str,
    workspace_id: str,
) -> str | None:
    """The bounded Workspace context text shared by every one-shot,
    unpersisted agent call this codebase composes from a Workspace --
    originally this module's own private composition, extracted so
    Role-Aware Prompt Builder's Generate Prompt call (docs/decisions/
    role-aware-prompt-builder-product-capability-foundation-phase1-adr.md
    SS5.6) can reuse exactly the same read sources and bounds without a
    second, independently maintained context builder or a new aggregation
    endpoint. Returns None if the Workspace does not exist. Mirrors
    workspace_snapshot.py's build_workspace_snapshot() shape:
    dependency-injected stores, workspace resolved first, None on a
    missing Workspace/Project rather than raising.

    Phase 7 (docs/decisions/
    craftcore-mcp-integration-phase7-canonical-project-context-tool-adr.md
    SS5.1/SS11/Acceptance Criterion 3): the five-source data-gathering step
    below is now `gather_workspace_context_sources()`, whose five
    underlying reads are also reused (individually, isolated) by
    `workspace_context.py`'s own `GET /api/workspace-context` -- this
    function's own external behavior, including that it still fails fast
    in the same order on a source read failure, is unaffected by that
    extraction (Independent Implementation Review, Must Fix, closed).
    """
    workspace = project_store.get_workspace(project_id, workspace_id)
    if workspace is None:
        return None
    project = _find_project(project_store, project_id)
    if project is None:
        return None

    sources = await gather_workspace_context_sources(
        workspace_memory_store=workspace_memory_store,
        artifact_store=artifact_store,
        chat_store=chat_store,
        agent_interaction_history_store=agent_interaction_history_store,
        decision_store=decision_store,
        workspace_path=workspace.path,
        project_id=project_id,
        workspace_id=workspace_id,
    )

    return _compose_context_text(
        project=project,
        memory_document_count=sources.memory_document_count,
        artifact_records=sources.artifact_records,
        chat_run_records=sources.chat_run_records,
        agent_interaction_records=sources.agent_interaction_records,
        decision_records=sources.decision_records,
    )


async def build_orchestrator_recommendation_prompt(
    *,
    project_store: ProjectStore,
    workspace_memory_store: WorkspaceMemoryStore,
    artifact_store: ArtifactStore,
    chat_store: ChatStore,
    agent_interaction_history_store: AgentInteractionHistoryStore,
    decision_store: WorkspaceUpdateProposalDecisionStore,
    project_id: str,
    workspace_id: str,
) -> str | None:
    """Returns the fully composed prompt, or None if the Workspace does not
    exist. Unchanged behavior -- now a thin wrapper over
    build_workspace_context_text() plus this endpoint's own fixed
    instruction, see that function's docstring for why it was extracted.
    """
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
        return None
    return f"{context}\n\n{_ORCHESTRATOR_INSTRUCTION}"


def truncate_orchestrator_recommendation(text: str) -> str:
    """ADR Review Finding F5: bounded, safe-for-display truncation of the
    agent's free-text reply -- cuts the tail past the bound and marks it,
    never discards the whole reply the way MAX_SUMMARY_LENGTH overflow
    does for the unrelated, much shorter outcome_summary field.
    """
    if len(text) <= ORCHESTRATOR_RECOMMENDATION_MAX_LENGTH:
        return text
    cut = ORCHESTRATOR_RECOMMENDATION_MAX_LENGTH - len(_TRUNCATION_SUFFIX)
    return text[:cut] + _TRUNCATION_SUFFIX


def _find_project(project_store: ProjectStore, project_id: str) -> Project | None:
    for project in project_store.list_projects():
        if project.id == project_id:
            return project
    return None


def _compose_context_text(
    *,
    project: Project,
    memory_document_count: int,
    artifact_records: list[ArtifactMetadata],
    chat_run_records: list[ChatRunHistoryRecord],
    agent_interaction_records: list[AgentInteractionSessionHistoryRecord],
    decision_records: list[WorkspaceUpdateProposalDecisionRecord],
) -> str:
    # Deliberately excludes: Workspace Memory document *content* (metadata
    # count only, matching Snapshot's own boundary); raw internal
    # identifiers (run_id/session_id/chat_id/milestone id) -- the same
    # "never on this surface" boundary
    # project-intelligence-foundation-phase1-adr.md SS3.5 already fixes for
    # human-rendered output, applied here by analogy to text an agent will
    # read and may echo back into a user-facing reply; Tool Execution
    # History (that ADR's SS3.3 excludes it from Project Intelligence
    # Phase 1 entirely).
    lifecycle = project.lifecycle
    lines: list[str] = [f"Project: {project.name}"]

    goal = lifecycle.goal.strip()
    lines.append(f"Goal: {goal}" if goal else "Goal: not recorded.")

    # Project Plan Consistency Foundation Phase 1 ADR SS5.3/SS5.7: Current
    # Stage is now a reference to a Milestone id, never stored text --
    # resolved fresh against this same Project's own Milestones, exactly
    # like every other consumer of this field. An unresolved id (unset, or
    # a legacy value that never was a real id) renders identically to
    # "not recorded" -- the same non-fabricating fallback used below for
    # `goal`.
    current_stage_milestone = next(
        (milestone for milestone in lifecycle.milestones if milestone.id == lifecycle.current_stage_milestone_id),
        None,
    )
    stage = current_stage_milestone.title.strip() if current_stage_milestone else ""
    lines.append(f"Current stage: {stage}" if stage else "Current stage: not recorded.")

    # ADR SS5.5: `status` is now derived ("active"/"completed"), not
    # free text -- still rendered as plain opaque text here, unchanged in
    # mechanism from before.
    lines.append(f"Lifecycle status: {lifecycle.status}")

    if lifecycle.milestones:
        lines.append("Milestones:")
        for milestone in lifecycle.milestones:
            lines.append(f"  - [{milestone.status}] {milestone.title}")
    else:
        lines.append("Milestones: none recorded.")

    lines.append(f"Workspace Memory documents: {memory_document_count}")

    sorted_artifacts = sorted(artifact_records, key=lambda item: item.created_at, reverse=True)
    if sorted_artifacts:
        shown = sorted_artifacts[:_RECENT_ARTIFACT_LIMIT]
        lines.append(f"Recent Artifacts (showing {len(shown)} of {len(sorted_artifacts)}):")
        for artifact in shown:
            lines.append(f"  - {artifact.filename}")
    else:
        lines.append("Artifacts: none recorded.")

    if chat_run_records:
        lines.append(f"Recent Chat Runs (showing {len(chat_run_records)}):")
        for run in chat_run_records:
            detail = f"  - {run.agent_id}: {run.status}"
            # Run Completion Contract ADR SS20.2: `status=completed` alone
            # does not say the Run succeeded -- the backend's `run_result`
            # does. It is shown only when it adds information (a record from
            # before the contract, or one built without it, has none), and a
            # provider's outcome CLAIM is not repeated for a Run whose claim
            # the backend did not accept as a settled result.
            run_result = getattr(run, "run_result", None)
            if run_result is not None and run_result != run.status:
                detail += f", result={run_result}"
            claim_accepted = run_result not in ("turn_completed", "completed_unverified")
            if run.outcome and claim_accepted:
                detail += f", outcome={run.outcome}"
                if run.outcome_summary:
                    detail += f" ({run.outcome_summary})"
            elif run.error:
                detail += ", technical failure"
            lines.append(detail)
    else:
        lines.append("Chat Runs: none recorded.")

    if agent_interaction_records:
        lines.append(f"Recent Agent Interaction Sessions (showing {len(agent_interaction_records)}):")
        for session in agent_interaction_records:
            detail = f"  - {session.agent_id}: {session.status}"
            if session.stop_reason:
                detail += f" ({session.stop_reason})"
            lines.append(detail)
    else:
        lines.append("Agent Interaction Sessions: none recorded.")

    if decision_records:
        lines.append(f"Recent Workspace Update Proposal Decisions (showing {len(decision_records)}):")
        for decision in decision_records:
            lines.append(f"  - {decision.proposal_type}: {decision.decision}")
    else:
        lines.append("Workspace Update Proposal Decisions: none recorded.")

    return "\n".join(lines)
