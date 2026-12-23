from datetime import datetime
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from .models import (
    AgentInteractionDecisionHistoryRecord,
    AgentInteractionSessionHistoryRecord,
)
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config


AGENT_INTERACTION_SESSION_HISTORY_MAX_LIMIT = 100
AGENT_INTERACTION_DECISION_HISTORY_MAX_LIMIT = 100


class AgentInteractionHistoryStore:
    """Codex Agent Interaction Session-specific persistent registry.

    Two narrow tables, no shared/generic table, no foreign key between
    them -- see
    docs/decisions/execution-history-foundation-phase1f-agent-interaction-session-adr.md:
    `agent_interaction_session_history` holds one final lifecycle
    snapshot per completed session (written once, at finalize);
    `agent_interaction_decision_history` holds one durable row per
    resolved approval decision (written independently of session
    finalization, so a decision made in a session that later crashes
    before finalizing still survives).
    """

    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_interaction_session_history (
                    execution_id uuid PRIMARY KEY,
                    session_id text NOT NULL UNIQUE,
                    project_id text NOT NULL,
                    workspace_id text NOT NULL,
                    agent_id text NOT NULL,
                    status text NOT NULL CHECK (status IN ('completed', 'failed', 'cancelled')),
                    stop_reason text NULL,
                    error text NULL,
                    started_at timestamptz NOT NULL,
                    completed_at timestamptz NOT NULL,
                    duration_ms integer NOT NULL CHECK (duration_ms >= 0)
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS agent_interaction_session_history_workspace_completed_idx
                ON agent_interaction_session_history (project_id, workspace_id, completed_at DESC)
                """
            )
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_interaction_decision_history (
                    decision_id uuid PRIMARY KEY,
                    session_id text NOT NULL,
                    request_id text NOT NULL,
                    project_id text NOT NULL,
                    workspace_id text NOT NULL,
                    agent_id text NOT NULL,
                    command text NULL,
                    cwd text NULL,
                    reason text NULL,
                    decision text NOT NULL CHECK (decision IN ('allowed_once', 'allowed_for_session', 'rejected')),
                    decided_at timestamptz NOT NULL,
                    UNIQUE (session_id, request_id)
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS agent_interaction_decision_history_workspace_decided_idx
                ON agent_interaction_decision_history (project_id, workspace_id, decided_at DESC)
                """
            )

    async def record_session_completed(
        self,
        *,
        session_id: str,
        project_id: str,
        workspace_id: str,
        agent_id: str,
        status: str,
        stop_reason: str | None,
        error: str | None,
        started_at: datetime,
        completed_at: datetime,
    ) -> None:
        duration_ms = max(0, int((completed_at - started_at).total_seconds() * 1000))
        async with await self._connect() as connection:
            await connection.execute(
                """
                INSERT INTO agent_interaction_session_history (
                    execution_id, session_id, project_id, workspace_id,
                    agent_id, status, stop_reason, error, started_at,
                    completed_at, duration_ms
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (session_id) DO NOTHING
                """,
                (
                    uuid4(), session_id, project_id, workspace_id,
                    agent_id, status, stop_reason, error, started_at,
                    completed_at, duration_ms,
                ),
            )

    async def record_decision(
        self,
        *,
        session_id: str,
        request_id: str,
        project_id: str,
        workspace_id: str,
        agent_id: str,
        command: str | None,
        cwd: str | None,
        reason: str | None,
        decision: str,
        decided_at: datetime,
    ) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                INSERT INTO agent_interaction_decision_history (
                    decision_id, session_id, request_id, project_id,
                    workspace_id, agent_id, command, cwd, reason,
                    decision, decided_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (session_id, request_id) DO NOTHING
                """,
                (
                    uuid4(), session_id, request_id, project_id,
                    workspace_id, agent_id, command, cwd, reason,
                    decision, decided_at,
                ),
            )

    async def list_sessions(
        self,
        *,
        project_id: str,
        workspace_id: str,
        limit: int,
    ) -> list[AgentInteractionSessionHistoryRecord]:
        bounded_limit = max(1, min(limit, AGENT_INTERACTION_SESSION_HISTORY_MAX_LIMIT))
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT execution_id, session_id, project_id, workspace_id,
                           agent_id, status, stop_reason, error, started_at,
                           completed_at, duration_ms
                    FROM agent_interaction_session_history
                    WHERE project_id = %s AND workspace_id = %s
                    ORDER BY completed_at DESC
                    LIMIT %s
                    """,
                    (project_id, workspace_id, bounded_limit),
                )
                rows = await cursor.fetchall()
        return [
            AgentInteractionSessionHistoryRecord(
                execution_id=str(row["execution_id"]),
                session_id=row["session_id"],
                project_id=row["project_id"],
                workspace_id=row["workspace_id"],
                agent_id=row["agent_id"],
                status=row["status"],
                stop_reason=row["stop_reason"],
                error=row["error"],
                started_at=row["started_at"].isoformat(),
                completed_at=row["completed_at"].isoformat(),
                duration_ms=row["duration_ms"],
            )
            for row in rows
        ]

    async def list_decisions(
        self,
        *,
        project_id: str,
        workspace_id: str,
        session_id: str,
        limit: int,
    ) -> list[AgentInteractionDecisionHistoryRecord]:
        bounded_limit = max(1, min(limit, AGENT_INTERACTION_DECISION_HISTORY_MAX_LIMIT))
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT decision_id, session_id, request_id, project_id,
                           workspace_id, agent_id, command, cwd, reason,
                           decision, decided_at
                    FROM agent_interaction_decision_history
                    WHERE project_id = %s AND workspace_id = %s AND session_id = %s
                    ORDER BY decided_at DESC
                    LIMIT %s
                    """,
                    (project_id, workspace_id, session_id, bounded_limit),
                )
                rows = await cursor.fetchall()
        return [
            AgentInteractionDecisionHistoryRecord(
                decision_id=str(row["decision_id"]),
                session_id=row["session_id"],
                request_id=row["request_id"],
                project_id=row["project_id"],
                workspace_id=row["workspace_id"],
                agent_id=row["agent_id"],
                command=row["command"],
                cwd=row["cwd"],
                reason=row["reason"],
                decision=row["decision"],
                decided_at=row["decided_at"].isoformat(),
            )
            for row in rows
        ]

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


agent_interaction_history_store = StoreHandle(AgentInteractionHistoryStore)
