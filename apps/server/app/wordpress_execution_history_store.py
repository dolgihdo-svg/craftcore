from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from .models import WordPressExecutionHistoryRecord
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config


WORDPRESS_EXECUTION_HISTORY_MAX_LIMIT = 100


class WordPressExecutionHistoryStore:
    """WordPress-specific persistent registry of completed executions."""

    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS wordpress_execution_history (
                    execution_id uuid PRIMARY KEY,
                    tool_id text NOT NULL CHECK (tool_id = 'wordpress'),
                    action text NOT NULL CHECK (action IN ('site_info', 'list_posts')),
                    status text NOT NULL CHECK (status IN ('ok', 'error', 'timeout')),
                    started_at timestamptz NOT NULL,
                    finished_at timestamptz NOT NULL,
                    duration_ms integer NOT NULL CHECK (duration_ms >= 0),
                    output_truncated boolean NOT NULL,
                    error_category text NULL CHECK (
                        error_category IN ('configuration', 'timeout', 'tls', 'unavailable')
                    )
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS wordpress_execution_history_finished_idx
                ON wordpress_execution_history (finished_at DESC)
                """
            )

    async def record_completed(
        self,
        *,
        execution_id: str,
        action: str,
        status: str,
        started_at: datetime,
        finished_at: datetime,
        duration_ms: int,
        output_truncated: bool,
        error_category: str | None,
    ) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                INSERT INTO wordpress_execution_history (
                    execution_id, tool_id, action, status, started_at,
                    finished_at, duration_ms, output_truncated, error_category
                )
                VALUES (%s, 'wordpress', %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    execution_id,
                    action,
                    status,
                    started_at,
                    finished_at,
                    duration_ms,
                    output_truncated,
                    error_category,
                ),
            )

    async def list_completed(self, *, limit: int) -> list[WordPressExecutionHistoryRecord]:
        bounded_limit = max(1, min(limit, WORDPRESS_EXECUTION_HISTORY_MAX_LIMIT))
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT execution_id, tool_id, action, status, started_at,
                           finished_at, duration_ms, output_truncated,
                           error_category
                    FROM wordpress_execution_history
                    ORDER BY finished_at DESC
                    LIMIT %s
                    """,
                    (bounded_limit,),
                )
                rows = await cursor.fetchall()
        return [
            WordPressExecutionHistoryRecord(
                execution_id=str(row["execution_id"]),
                tool_id=row["tool_id"],
                action=row["action"],
                status=row["status"],
                started_at=row["started_at"].isoformat(),
                finished_at=row["finished_at"].isoformat(),
                duration_ms=row["duration_ms"],
                output_truncated=row["output_truncated"],
                error_category=row["error_category"],
            )
            for row in rows
        ]

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


wordpress_execution_history_store = StoreHandle(WordPressExecutionHistoryStore)
