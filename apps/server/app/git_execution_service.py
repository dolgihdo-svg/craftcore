import logging
from datetime import datetime
from uuid import uuid4

from .event_bus import EventBus, default_event_bus
from .git_execution_history_store import (
    GIT_EXECUTION_HISTORY_MAX_LIMIT,
    GitExecutionHistoryStore,
    git_execution_history_store,
)
from .git_tool_execution import GIT_MUTATING_ACTIONS, GitToolAction, run_git_tool_action
from .models import GitExecutionHistoryListResponse, ToolExecutionResult


GIT_EXECUTION_SUBJECT_TYPE = "git_tool_execution"
logger = logging.getLogger("uvicorn.error")


class GitExecutionService:
    """Git-specific lifecycle orchestration around the existing executor."""

    def __init__(
        self,
        *,
        history_store: GitExecutionHistoryStore = git_execution_history_store,
        event_bus: EventBus = default_event_bus,
    ) -> None:
        self._history_store = history_store
        self._event_bus = event_bus

    async def run(
        self,
        *,
        action: GitToolAction,
        project_id: str,
        workspace_id: str,
        workspace_path: str,
        paths: list[str] | tuple[str, ...] | None = None,
        message: str | None = None,
    ) -> ToolExecutionResult:
        execution_id = str(uuid4())
        self._publish_best_effort(
            subject_id=execution_id,
            event_type="started",
            payload={
                "tool_id": "git",
                "action": action,
                "project_id": project_id,
                "workspace_id": workspace_id,
            },
        )
        result = await run_git_tool_action(
            action=action,
            project_id=project_id,
            workspace_id=workspace_id,
            workspace_path=workspace_path,
            paths=paths,
            message=message,
        )
        started_at = datetime.fromisoformat(result.started_at)
        finished_at = datetime.fromisoformat(result.finished_at)
        duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
        self._publish_best_effort(
            subject_id=execution_id,
            event_type="completed",
            payload={
                "tool_id": "git",
                "action": result.action,
                "project_id": result.project_id,
                "workspace_id": result.workspace_id,
                "status": result.status,
                "exit_code": result.exit_code,
                "output_truncated": result.truncated,
                "started_at": result.started_at,
                "finished_at": result.finished_at,
                "duration_ms": duration_ms,
            },
        )
        if action in GIT_MUTATING_ACTIONS:
            # The persistent read-only history table only models
            # status/log; a mutating action's durable audit is its Tool
            # Invocation ledger row, so no schema change is made here.
            return result
        try:
            await self._history_store.record_completed(
                execution_id=execution_id,
                action=result.action,
                project_id=result.project_id,
                workspace_id=result.workspace_id,
                status=result.status,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=duration_ms,
                exit_code=result.exit_code,
                output_truncated=result.truncated,
            )
        except Exception as exc:
            logger.error(
                "Git execution history write failed execution_id=%s stage=record_completed error_type=%s",
                execution_id,
                type(exc).__name__,
            )
        return result

    async def list_history(
        self,
        *,
        project_id: str,
        workspace_id: str,
        limit: int,
    ) -> GitExecutionHistoryListResponse:
        bounded_limit = max(1, min(limit, GIT_EXECUTION_HISTORY_MAX_LIMIT))
        return GitExecutionHistoryListResponse(
            executions=await self._history_store.list_completed(
                project_id=project_id,
                workspace_id=workspace_id,
                limit=bounded_limit,
            )
        )

    def _publish_best_effort(
        self,
        *,
        subject_id: str,
        event_type: str,
        payload: dict[str, object],
    ) -> None:
        try:
            self._event_bus.publish(
                subject_type=GIT_EXECUTION_SUBJECT_TYPE,
                subject_id=subject_id,
                event_type=event_type,
                payload=payload,
            )
        except Exception as exc:
            logger.error(
                "Git execution lifecycle event failed execution_id=%s event_type=%s error_type=%s",
                subject_id,
                event_type,
                type(exc).__name__,
            )


git_execution_service = GitExecutionService()
