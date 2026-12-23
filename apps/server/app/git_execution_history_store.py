from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from .models import GitExecutionHistoryRecord
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config


GIT_EXECUTION_HISTORY_MAX_LIMIT = 100


class GitExecutionHistoryStore:
    """Git-specific persistent registry of completed executions."""

    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS git_execution_history (
                    execution_id uuid PRIMARY KEY,
                    tool_id text NOT NULL CHECK (tool_id = 'git'),
                    action text NOT NULL CHECK (action IN ('status', 'log')),
                    project_id text NOT NULL,
                    workspace_id text NOT NULL,
                    status text NOT NULL CHECK (status IN ('ok', 'error', 'timeout')),
                    started_at timestamptz NOT NULL,
                    finished_at timestamptz NOT NULL,
                    duration_ms integer NOT NULL CHECK (duration_ms >= 0),
                    exit_code integer NULL,
                    output_truncated boolean NOT NULL
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS git_execution_history_workspace_finished_idx
                ON git_execution_history (project_id, workspace_id, finished_at DESC)
                """
            )

    async def record_completed(
        self,
        *,
        execution_id: str,
        action: str,
        project_id: str,
        workspace_id: str,
        status: str,
        started_at: datetime,
        finished_at: datetime,
        duration_ms: int,
        exit_code: int | None,
        output_truncated: bool,
    ) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                INSERT INTO git_execution_history (
                    execution_id, tool_id, action, project_id, workspace_id,
                    status, started_at, finished_at, duration_ms, exit_code,
                    output_truncated
                )
                VALUES (%s, 'git', %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    execution_id,
                    action,
                    project_id,
                    workspace_id,
                    status,
                    started_at,
                    finished_at,
                    duration_ms,
                    exit_code,
                    output_truncated,
                ),
            )

    async def list_completed(
        self,
        *,
        project_id: str,
        workspace_id: str,
        limit: int,
    ) -> list[GitExecutionHistoryRecord]:
        bounded_limit = max(1, min(limit, GIT_EXECUTION_HISTORY_MAX_LIMIT))
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT execution_id, tool_id, action, project_id,
                           workspace_id, status, started_at, finished_at,
                           duration_ms, exit_code, output_truncated
                    FROM git_execution_history
                    WHERE project_id = %s AND workspace_id = %s
                    ORDER BY finished_at DESC
                    LIMIT %s
                    """,
                    (project_id, workspace_id, bounded_limit),
                )
                rows = await cursor.fetchall()
        return [
            GitExecutionHistoryRecord(
                execution_id=str(row["execution_id"]),
                tool_id=row["tool_id"],
                action=row["action"],
                project_id=row["project_id"],
                workspace_id=row["workspace_id"],
                status=row["status"],
                started_at=row["started_at"].isoformat(),
                finished_at=row["finished_at"].isoformat(),
                duration_ms=row["duration_ms"],
                exit_code=row["exit_code"],
                output_truncated=row["output_truncated"],
            )
            for row in rows
        ]

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


git_execution_history_store = StoreHandle(GitExecutionHistoryStore)
