from dataclasses import replace

from fastapi import HTTPException

from .agent_execution import AgentExecutionRegistry, RuntimeLaunchRequest, default_execution_registry
from .models import Project, TerminalSession
from .project_store import ProjectStore

__all__ = ["RuntimeLaunchRequest", "resolve_launch_request"]


def resolve_launch_request(
    session: TerminalSession,
    *,
    project_store: ProjectStore,
    execution_registry: AgentExecutionRegistry = default_execution_registry,
) -> RuntimeLaunchRequest:
    """Resolve a session's own project/workspace and agent/provider into a launch intent.

    workspace_path always comes from the session's own project_id/workspace_id,
    and command always comes from the execution registry keyed by the
    session's own agent_id/provider_id; neither is ever accepted from a caller.
    """
    workspace_path = _resolve_workspace_path(project_store, session.project_id, session.workspace_id)
    unresolved = RuntimeLaunchRequest(
        session_id=session.session_id,
        project_id=session.project_id,
        workspace_id=session.workspace_id,
        agent_id=session.agent_id,
        provider_id=session.provider_id,
        workspace_path=workspace_path,
        command=[],
    )
    command = execution_registry.build_command(unresolved)
    return replace(unresolved, command=command)


def _resolve_workspace_path(project_store: ProjectStore, project_id: str, workspace_id: str) -> str:
    project = _find_project(project_store.list_projects(), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    workspace = next((item for item in project.workspaces if item.id == workspace_id), None)
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found.")
    return workspace.path


def _find_project(projects: list[Project], project_id: str) -> Project | None:
    return next((project for project in projects if project.id == project_id), None)
