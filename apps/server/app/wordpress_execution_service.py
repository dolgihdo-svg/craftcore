import logging
from datetime import datetime
from typing import Literal
from uuid import uuid4

from .event_bus import EventBus, default_event_bus
from .models import WordPressExecutionHistoryListResponse, ToolExecutionResult
from .wordpress_execution_history_store import (
    WORDPRESS_EXECUTION_HISTORY_MAX_LIMIT,
    WordPressExecutionHistoryStore,
    wordpress_execution_history_store,
)
from .wordpress_tool_execution import WordPressToolAction, run_wordpress_tool_action


WordPressErrorCategory = Literal["configuration", "timeout", "tls", "unavailable"]
WORDPRESS_EXECUTION_SUBJECT_TYPE = "wordpress_tool_execution"
logger = logging.getLogger("uvicorn.error")


class WordPressExecutionService:
    """WordPress-specific lifecycle orchestration around the existing executor."""

    def __init__(
        self,
        *,
        history_store: WordPressExecutionHistoryStore = wordpress_execution_history_store,
        event_bus: EventBus = default_event_bus,
    ) -> None:
        self._history_store = history_store
        self._event_bus = event_bus

    async def run(self, *, action: WordPressToolAction) -> ToolExecutionResult:
        execution_id = str(uuid4())
        self._publish_best_effort(
            subject_id=execution_id,
            event_type="started",
            payload={"tool_id": "wordpress", "action": action},
        )
        result = await run_wordpress_tool_action(action=action)
        started_at = datetime.fromisoformat(result.started_at)
        finished_at = datetime.fromisoformat(result.finished_at)
        duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
        error_category = _error_category(result)
        completed_payload: dict[str, object] = {
            "tool_id": "wordpress",
            "action": result.action,
            "status": result.status,
            "output_truncated": result.truncated,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
            "duration_ms": duration_ms,
        }
        if error_category is not None:
            completed_payload["error_category"] = error_category
        self._publish_best_effort(
            subject_id=execution_id,
            event_type="completed",
            payload=completed_payload,
        )
        try:
            await self._history_store.record_completed(
                execution_id=execution_id,
                action=result.action,
                status=result.status,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=duration_ms,
                output_truncated=result.truncated,
                error_category=error_category,
            )
        except Exception as exc:
            logger.error(
                "WordPress execution history write failed execution_id=%s stage=record_completed error_type=%s",
                execution_id,
                type(exc).__name__,
            )
        return result

    async def list_history(self, *, limit: int) -> WordPressExecutionHistoryListResponse:
        bounded_limit = max(1, min(limit, WORDPRESS_EXECUTION_HISTORY_MAX_LIMIT))
        return WordPressExecutionHistoryListResponse(
            executions=await self._history_store.list_completed(limit=bounded_limit)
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
                subject_type=WORDPRESS_EXECUTION_SUBJECT_TYPE,
                subject_id=subject_id,
                event_type=event_type,
                payload=payload,
            )
        except Exception as exc:
            logger.error(
                "WordPress execution lifecycle event failed execution_id=%s event_type=%s error_type=%s",
                subject_id,
                event_type,
                type(exc).__name__,
            )


def _error_category(result: ToolExecutionResult) -> WordPressErrorCategory | None:
    if result.status == "ok":
        return None
    if result.status == "timeout":
        return "timeout"
    if result.stderr == "WordPress integration is not configured on the server.":
        return "configuration"
    if result.stderr == "WordPress TLS validation failed.":
        return "tls"
    return "unavailable"


wordpress_execution_service = WordPressExecutionService()
