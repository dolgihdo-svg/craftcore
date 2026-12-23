"""Read-only Workspace Context Snapshot aggregation.

The snapshot is a computed view over existing Workspace/project state. It
does not persist anything, trigger agents, publish events, or read file
bytes. It only calls existing list/read APIs and returns safe metadata.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

from .artifact_store import ArtifactStore
from .models import ArtifactReference, Project, TerminalSession, WorkspaceSnapshotResponse
from .project_store import ProjectStore
from .workspace_memory_store import WorkspaceMemoryStore


class TerminalSessionLister(Protocol):
    def list(self) -> list[TerminalSession]:
        ...


def build_workspace_snapshot(
    *,
    project_id: str,
    workspace_id: str,
    project_store: ProjectStore,
    workspace_memory_store: WorkspaceMemoryStore,
    artifact_store: ArtifactStore,
    terminal_sessions: TerminalSessionLister,
) -> WorkspaceSnapshotResponse | None:
    workspace = project_store.get_workspace(project_id, workspace_id)
    if workspace is None:
        return None

    project = _find_project(project_store, project_id)
    if project is None:
        return None

    memory_documents = workspace_memory_store.list_documents(workspace.path)
    artifact_references = [
        ArtifactReference(id=artifact.id, filename=artifact.filename, mime_type=artifact.mime_type, size=artifact.size)
        for artifact in sorted(artifact_store.list_artifacts(workspace.path), key=lambda item: item.created_at, reverse=True)
    ]
    active_runtime_sessions = [
        session
        for session in terminal_sessions.list()
        if session.project_id == project_id and session.workspace_id == workspace_id and session.status != "terminated"
    ]

    return WorkspaceSnapshotResponse(
        generated_at=datetime.now(UTC).isoformat(),
        project_id=project.id,
        workspace_id=workspace.id,
        project_name=project.name,
        workspace_name=workspace.name,
        lifecycle=project.lifecycle,
        memory_document_count=len(memory_documents),
        memory_documents=memory_documents,
        artifact_count=len(artifact_references),
        artifacts=artifact_references,
        active_runtime_sessions=active_runtime_sessions,
    )


def _find_project(project_store: ProjectStore, project_id: str) -> Project | None:
    for project in project_store.list_projects():
        if project.id == project_id:
            return project
    return None
