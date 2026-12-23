import logging
from datetime import datetime
from typing import Literal
from uuid import uuid4

from .event_bus import EventBus, default_event_bus
from .models import PostgresExecutionHistoryListResponse, ToolExecutionResult
from .postgres_execution_history_store import (
    POSTGRES_EXECUTION_HISTORY_MAX_LIMIT,
    PostgresExecutionHistoryStore,
    postgres_execution_history_store,
)
from .postgres_tool_execution import PostgresToolAction, run_postgres_tool_action


PostgresErrorCategory = Literal["timeout", "unavailable"]
POSTGRES_EXECUTION_SUBJECT_TYPE = "postgres_tool_execution"
logger = logging.getLogger("uvicorn.error")


class PostgresExecutionService:
    """PostgreSQL-specific lifecycle orchestration around the existing executor."""

    def __init__(
        self,
        *,
        history_store: PostgresExecutionHistoryStore = postgres_execution_history_store,
        event_bus: EventBus = default_event_bus,
    ) -> None:
        self._history_store = history_store
        self._event_bus = event_bus

    async def run(self, *, action: PostgresToolAction) -> ToolExecutionResult:
        execution_id = str(uuid4())
        self._publish_best_effort(
            subject_id=execution_id,
            event_type="started",
            payload={"tool_id": "postgres", "action": action},
        )
        result = await run_postgres_tool_action(action=action)
        started_at = datetime.fromisoformat(result.started_at)
        finished_at = datetime.fromisoformat(result.finished_at)
        duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
        error_category = _error_category(result)
        completed_payload: dict[str, object] = {
            "tool_id": "postgres",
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
                "PostgreSQL execution history write failed execution_id=%s stage=record_completed error_type=%s",
                execution_id,
                type(exc).__name__,
            )
        return result

    async def list_history(self, *, limit: int) -> PostgresExecutionHistoryListResponse:
        bounded_limit = max(1, min(limit, POSTGRES_EXECUTION_HISTORY_MAX_LIMIT))
        return PostgresExecutionHistoryListResponse(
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
                subject_type=POSTGRES_EXECUTION_SUBJECT_TYPE,
                subject_id=subject_id,
                event_type=event_type,
                payload=payload,
            )
        except Exception as exc:
            logger.error(
                "PostgreSQL execution lifecycle event failed execution_id=%s event_type=%s error_type=%s",
                subject_id,
                event_type,
                type(exc).__name__,
            )


def _error_category(result: ToolExecutionResult) -> PostgresErrorCategory | None:
    # Derived only from the exception branch that produced `status` -- never
    # from `stderr`, which embeds the raw, dynamic exception text and must
    # never be inspected or forwarded (see the Phase 1D ADR's Error Semantics).
    if result.status == "ok":
        return None
    if result.status == "timeout":
        return "timeout"
    return "unavailable"


postgres_execution_service = PostgresExecutionService()
