import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal

import psycopg
from psycopg.rows import dict_row

from .models import ToolExecutionResult
from .store_composition import composed_database_config, database_url_from_config


PostgresToolAction = Literal["overview", "tables"]

OVERVIEW_SQL = """
SELECT version() AS version,
       current_database() AS database_name,
       pg_size_pretty(pg_database_size(current_database())) AS database_size,
       now() AS server_time
"""

TABLES_SQL = """
SELECT schemaname, relname AS table_name, n_live_tup AS approx_row_count
FROM pg_stat_user_tables
ORDER BY relname
"""

DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_OUTPUT_LIMIT = 12_000


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def run_postgres_tool_action(
    *,
    action: PostgresToolAction,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    output_limit: int = DEFAULT_OUTPUT_LIMIT,
) -> ToolExecutionResult:
    started_at = utc_now_iso()
    # The platform database comes ONLY from the explicit composition
    # (`store_composition.composed_database_config()`): no environment lookup,
    # no default, no caller-supplied URL. Before composition this raises
    # `DatabaseNotComposedError` -- loud, never "database unavailable".
    resolved_database_url = database_url_from_config(composed_database_config())
    try:
        payload = await asyncio.wait_for(
            _execute_postgres_action(action=action, database_url=resolved_database_url),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        return _result(
            action=action,
            status="timeout",
            stdout="",
            stderr="PostgreSQL tool execution timed out.",
            truncated=False,
            started_at=started_at,
        )
    except (psycopg.Error, OSError) as exc:
        stderr, stderr_truncated = _truncate_text(f"Could not run PostgreSQL {action}: {exc}", output_limit)
        return _result(
            action=action,
            status="error",
            stdout="",
            stderr=stderr,
            truncated=stderr_truncated,
            started_at=started_at,
        )

    stdout, stdout_truncated = _truncate_text(json.dumps(payload, indent=2, default=_json_default), output_limit)
    return _result(
        action=action,
        status="ok",
        stdout=stdout,
        stderr="",
        truncated=stdout_truncated,
        started_at=started_at,
    )


async def _execute_postgres_action(*, action: PostgresToolAction, database_url: str) -> dict[str, object]:
    sql = OVERVIEW_SQL if action == "overview" else TABLES_SQL
    async with await psycopg.AsyncConnection.connect(database_url) as connection:
        async with connection.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql)
            if action == "overview":
                row = await cursor.fetchone()
                return {"overview": dict(row) if row is not None else {}}
            rows = await cursor.fetchall()
            return {"tables": [dict(row) for row in rows]}


def _result(
    *,
    action: PostgresToolAction,
    status: Literal["ok", "error", "timeout"],
    stdout: str,
    stderr: str,
    truncated: bool,
    started_at: str,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id="postgres",
        action=action,
        project_id="",
        workspace_id="",
        status=status,
        exit_code=None,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
        started_at=started_at,
        finished_at=utc_now_iso(),
    )


def _truncate_text(value: str, limit: int) -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    return value[:limit], True


def _json_default(value: object) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return str(value)
