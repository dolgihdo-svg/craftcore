"""Read-only Canonical Workspace Context aggregation (Phase 7).

docs/decisions/craftcore-mcp-integration-phase7-canonical-project-context-tool-adr.md:
the bounded, structured Workspace Context `GET /api/workspace-context` and
the MCP Tool `get_project_context` (craftcore_mcp_adapter/server.py) both
expose to a Tool-only external client. Reuses
orchestrator_recommendation.py's own five single-source `_read_*()`
functions -- the same five reads `build_workspace_context_text()` already
made -- rather than a second, independently maintained assembler (ADR
SS5.1/SS8). Adds one sixth source, Pending External Operations, read
directly via the existing `PendingExternalOperationStore.list_pending()`
call `GET /api/tool-invocations/pending` already uses.

Each of the six sources is independently fault-isolated here, using
workspace_activity_timeline.py's own `_classify_source_error()` rule,
unmodified (ADR SS5.3) -- one failing source populates one `source_errors`
entry and the response still returns every other source's data, never
aborting the whole request with an unhandled exception.

Independent Implementation Review (Must Fix, closed): this module
deliberately does NOT call orchestrator_recommendation.py's
`gather_workspace_context_sources()` -- that function is fail-fast (it
stops at the first failing source, for `build_workspace_context_text()`'s
own pre-Phase-7 all-or-nothing contract) and would lose this endpoint's own
partial-context data on any single source failure. Instead, this module
calls the five underlying `_read_*()` functions directly, each
independently wrapped below -- the same single read implementations, reused
rather than reimplemented, just composed differently for this caller's own
partial/capture-all semantics.

Project/Workspace resolution (and, by extension, `lifecycle`) is a
mandatory precondition of the whole response, not one of the six
independently-isolated sources -- its only failure mode is this module
returning `None`, which the caller turns into a `404` (ADR SS5.1), exactly
like every other Workspace-scoped endpoint (build_workspace_snapshot,
build_workspace_activity_timeline).
"""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import TypeVar

from .agent_interaction_history_store import AgentInteractionHistoryStore
from .artifact_store import ArtifactStore
from .chat_store import ChatStore
from .models import (
    PendingExternalOperationSummary,
    Project,
    WorkspaceContextResponse,
    WorkspaceContextSourceError,
    WorkspaceContextSourceType,
)
from .orchestrator_recommendation import (
    _RECENT_ARTIFACT_LIMIT,
    _read_agent_interaction_records,
    _read_artifact_records,
    _read_chat_run_records,
    _read_decision_records,
    _read_memory_document_count,
)
from .pending_external_operation_store import (
    PENDING_EXTERNAL_OPERATION_LIST_MAX_LIMIT,
    PendingExternalOperationStore,
)
from .project_store import ProjectStore
from .workspace_activity_timeline import _classify_source_error
from .workspace_memory_store import WorkspaceMemoryStore
from .workspace_update_proposal_decision_store import WorkspaceUpdateProposalDecisionStore

_T = TypeVar("_T")


async def build_workspace_context(
    *,
    project_id: str,
    workspace_id: str,
    project_store: ProjectStore,
    workspace_memory_store: WorkspaceMemoryStore,
    artifact_store: ArtifactStore,
    chat_store: ChatStore,
    agent_interaction_history_store: AgentInteractionHistoryStore,
    decision_store: WorkspaceUpdateProposalDecisionStore,
    pending_external_operation_store: PendingExternalOperationStore,
) -> WorkspaceContextResponse | None:
    """Resolve the Workspace/Project first and return None on an
    unresolvable Workspace -- the caller (`GET /api/workspace-context` in
    main.py) turns that into a 404 before touching any of the six sources
    below, matching every other Workspace-scoped endpoint's
    resolve-before-touch shape.
    """
    workspace = project_store.get_workspace(project_id, workspace_id)
    if workspace is None:
        return None
    project = _find_project(project_store, project_id)
    if project is None:
        return None

    source_errors: list[WorkspaceContextSourceError] = []

    memory_document_count = await _isolated(
        "memory_documents",
        _read_memory_document_count(workspace_memory_store=workspace_memory_store, workspace_path=workspace.path),
        source_errors,
        default=0,
    )
    artifact_records = await _isolated(
        "artifacts",
        _read_artifact_records(artifact_store=artifact_store, workspace_path=workspace.path),
        source_errors,
        default=[],
    )
    chat_run_records = await _isolated(
        "chat_runs",
        _read_chat_run_records(chat_store=chat_store, project_id=project_id, workspace_id=workspace_id),
        source_errors,
        default=[],
    )
    agent_interaction_records = await _isolated(
        "agent_interaction_sessions",
        _read_agent_interaction_records(
            agent_interaction_history_store=agent_interaction_history_store,
            project_id=project_id,
            workspace_id=workspace_id,
        ),
        source_errors,
        default=[],
    )
    decision_records = await _isolated(
        "workspace_update_proposal_decisions",
        _read_decision_records(decision_store=decision_store, project_id=project_id, workspace_id=workspace_id),
        source_errors,
        default=[],
    )

    # Same deterministic projection _compose_context_text() already applies
    # today (sort by created_at descending, take the first five) -- applied
    # independently here, in this endpoint's own serialization, not by a
    # Store-level limit (ADR SS5.1/SS5.3: artifact_store.list_artifacts()
    # itself stays a full, unfiltered manifest read).
    recent_artifacts = sorted(artifact_records, key=lambda item: item.created_at, reverse=True)[:_RECENT_ARTIFACT_LIMIT]

    pending_operations = await _read_pending_external_operations(
        pending_external_operation_store,
        project_id=project_id,
        workspace_id=workspace_id,
        source_errors=source_errors,
    )

    return WorkspaceContextResponse(
        generated_at=datetime.now(UTC).isoformat(),
        project_id=project.id,
        workspace_id=workspace.id,
        project_name=project.name,
        workspace_name=workspace.name,
        lifecycle=project.lifecycle,
        memory_document_count=memory_document_count,
        recent_artifacts=recent_artifacts,
        recent_chat_runs=chat_run_records,
        recent_agent_interaction_sessions=agent_interaction_records,
        recent_workspace_update_proposal_decisions=decision_records,
        pending_external_operations=pending_operations,
        source_errors=source_errors,
    )


async def _isolated(
    source: WorkspaceContextSourceType,
    awaitable: Awaitable[_T],
    source_errors: list[WorkspaceContextSourceError],
    *,
    default: _T,
) -> _T:
    """Awaits one of orchestrator_recommendation.py's single-source
    `_read_*()` reads, isolated: a failure populates exactly one
    `source_errors` entry (classified via
    workspace_activity_timeline.py's own `_classify_source_error()`,
    unmodified) and this source's own field falls back to `default` --
    every other, independently-called source is unaffected, unlike
    `gather_workspace_context_sources()`'s own fail-fast contract.
    """
    try:
        return await awaitable
    except Exception as exc:  # noqa: BLE001 -- isolated per-source, classified above.
        source_errors.append(WorkspaceContextSourceError(source=source, category=_classify_source_error(exc)))
        return default


async def _read_pending_external_operations(
    store: PendingExternalOperationStore,
    *,
    project_id: str,
    workspace_id: str,
    source_errors: list[WorkspaceContextSourceError],
) -> list[PendingExternalOperationSummary]:
    try:
        records = await store.list_pending(
            project_id=project_id,
            workspace_id=workspace_id,
            limit=PENDING_EXTERNAL_OPERATION_LIST_MAX_LIMIT,
        )
    except Exception as exc:  # noqa: BLE001 -- isolated per-source, classified below.
        source_errors.append(
            WorkspaceContextSourceError(source="pending_external_operations", category=_classify_source_error(exc))
        )
        return []
    return [
        PendingExternalOperationSummary(
            id=record.id,
            chat_id=record.chat_id,
            agent_id=record.agent_id,
            tool_id=record.tool_id,
            action=record.action,
            resolved_destination=record.resolved_destination,
            state=record.state,
            created_at=record.created_at,
        )
        for record in records
    ]


def _find_project(project_store: ProjectStore, project_id: str) -> Project | None:
    for project in project_store.list_projects():
        if project.id == project_id:
            return project
    return None
