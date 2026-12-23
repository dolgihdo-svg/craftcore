import multiprocessing
import time
from datetime import datetime
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from .models import TerminalExecutionHistoryRecord
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config


TERMINAL_EXECUTION_HISTORY_MAX_LIMIT = 100
HISTORY_CONNECT_TIMEOUT_SECONDS = 3
HISTORY_OPERATION_OPTIONS = "-c lock_timeout=3000 -c statement_timeout=5000"
HISTORY_OPERATION_BOUND_SECONDS = 10.0
HISTORY_CLOSE_RESERVE_SECONDS = 2.0


class TerminalExecutionHistoryStore:
    """Persistent, Terminal Runtime-specific registry of completed executions."""

    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    def initialize(self) -> None:
        with psycopg.connect(self._database_url) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS terminal_execution_history (
                    execution_id uuid PRIMARY KEY,
                    session_id text NOT NULL UNIQUE,
                    project_id text NOT NULL,
                    workspace_id text NOT NULL,
                    agent_id text NOT NULL,
                    provider_id text NOT NULL,
                    started_at timestamptz NOT NULL,
                    completed_at timestamptz NOT NULL,
                    duration_ms integer NOT NULL CHECK (duration_ms >= 0),
                    completion_reason text NOT NULL CHECK (
                        completion_reason IN ('explicit_stop', 'max_lifetime_expiry', 'process_exit')
                    ),
                    exit_code integer NULL
                )
                """
            )
            for column in (
                "peak_rss_bytes bigint NULL",
                "peak_cpu_core_basis_points integer NULL",
                "cpu_capacity_basis_points integer NULL",
                "triggered_metric text NULL",
                "triggered_value bigint NULL",
                "configured_threshold bigint NULL",
                "sigterm_sent boolean NULL",
                "group_was_absent boolean NULL",
                "sigkill_attempted boolean NULL",
                "final_group_alive boolean NULL",
                "cleanup_confirmed boolean NULL",
                "termination_error_category text NULL",
            ):
                connection.execute(f"ALTER TABLE terminal_execution_history ADD COLUMN IF NOT EXISTS {column}")
            partial_count = connection.execute(
                """
                SELECT count(*) FROM terminal_execution_history
                WHERE (sigterm_sent IS NOT NULL OR group_was_absent IS NOT NULL
                    OR sigkill_attempted IS NOT NULL OR final_group_alive IS NOT NULL
                    OR cleanup_confirmed IS NOT NULL OR termination_error_category IS NOT NULL)
                  AND NOT (sigterm_sent IS NOT NULL AND group_was_absent IS NOT NULL
                    AND sigkill_attempted IS NOT NULL AND cleanup_confirmed IS NOT NULL)
                """
            ).fetchone()[0]
            if partial_count:
                raise RuntimeError(
                    "terminal_execution_history_termination_result_shape_ck preflight failed "
                    f"row_count={partial_count}"
                )
            connection.execute(
                "ALTER TABLE terminal_execution_history DROP CONSTRAINT IF EXISTS "
                "terminal_execution_history_completion_reason_check"
            )
            _replace_constraints(connection)
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS terminal_execution_history_workspace_completed_idx
                ON terminal_execution_history (project_id, workspace_id, completed_at DESC)
                """
            )

    def record_completed(self, **record: object) -> None:
        """Write history behind a killable process boundary."""
        _run_history_process(self._database_url, record)

    def _record_completed_direct(self, **record: object) -> None:
        """Write one record synchronously from THIS Store's own database."""
        _write_completed_history_record(self._database_url, **record)

    def list_completed(
        self,
        *,
        project_id: str,
        workspace_id: str,
        limit: int,
    ) -> list[TerminalExecutionHistoryRecord]:
        bounded_limit = max(1, min(limit, TERMINAL_EXECUTION_HISTORY_MAX_LIMIT))
        with psycopg.connect(self._database_url, row_factory=dict_row) as connection:
            rows = connection.execute(
                """
                SELECT execution_id, session_id, project_id, workspace_id,
                       agent_id, provider_id, started_at, completed_at,
                       duration_ms, completion_reason, exit_code,
                       peak_rss_bytes, peak_cpu_core_basis_points, cpu_capacity_basis_points,
                       triggered_metric, triggered_value, configured_threshold,
                       sigterm_sent, group_was_absent, sigkill_attempted,
                       final_group_alive, cleanup_confirmed, termination_error_category
                FROM terminal_execution_history
                WHERE project_id = %s AND workspace_id = %s
                ORDER BY completed_at DESC
                LIMIT %s
                """,
                (project_id, workspace_id, bounded_limit),
            ).fetchall()
        return [
            TerminalExecutionHistoryRecord(
                execution_id=str(row["execution_id"]),
                session_id=row["session_id"],
                project_id=row["project_id"],
                workspace_id=row["workspace_id"],
                agent_id=row["agent_id"],
                provider_id=row["provider_id"],
                started_at=row["started_at"].isoformat(),
                completed_at=row["completed_at"].isoformat(),
                duration_ms=row["duration_ms"],
                completion_reason=row["completion_reason"],
                exit_code=row["exit_code"],
                peak_rss_bytes=row["peak_rss_bytes"],
                peak_cpu_core_basis_points=row["peak_cpu_core_basis_points"],
                cpu_capacity_basis_points=row["cpu_capacity_basis_points"],
                triggered_metric=row["triggered_metric"],
                triggered_value=row["triggered_value"],
                configured_threshold=row["configured_threshold"],
                sigterm_sent=row["sigterm_sent"],
                group_was_absent=row["group_was_absent"],
                sigkill_attempted=row["sigkill_attempted"],
                final_group_alive=row["final_group_alive"],
                cleanup_confirmed=row["cleanup_confirmed"],
                termination_error_category=row["termination_error_category"],
            )
            for row in rows
        ]


terminal_execution_history_store = StoreHandle(TerminalExecutionHistoryStore)


def _write_completed_history_record(
    database_url: str,
    *,
    session_id: str,
    project_id: str,
    workspace_id: str,
    agent_id: str,
    provider_id: str,
    started_at: datetime,
    completed_at: datetime,
    completion_reason: str,
    exit_code: int | None,
    peak_rss_bytes: int | None = None,
    peak_cpu_core_basis_points: int | None = None,
    cpu_capacity_basis_points: int | None = None,
    triggered_metric: str | None = None,
    triggered_value: int | None = None,
    configured_threshold: int | None = None,
    sigterm_sent: bool | None = None,
    group_was_absent: bool | None = None,
    sigkill_attempted: bool | None = None,
    final_group_alive: bool | None = None,
    cleanup_confirmed: bool | None = None,
    termination_error_category: str | None = None,
) -> None:
    duration_ms = max(0, int((completed_at - started_at).total_seconds() * 1000))
    connection = psycopg.connect(
        database_url,
        connect_timeout=HISTORY_CONNECT_TIMEOUT_SECONDS,
        tcp_user_timeout=5000,
        options=HISTORY_OPERATION_OPTIONS,
    )
    try:
        connection.autocommit = True
        connection.execute(
            """
                INSERT INTO terminal_execution_history (
                    execution_id, session_id, project_id, workspace_id,
                    agent_id, provider_id, started_at, completed_at,
                    duration_ms, completion_reason, exit_code,
                    peak_rss_bytes, peak_cpu_core_basis_points, cpu_capacity_basis_points,
                    triggered_metric, triggered_value, configured_threshold,
                    sigterm_sent, group_was_absent, sigkill_attempted,
                    final_group_alive, cleanup_confirmed, termination_error_category
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (session_id) DO NOTHING
                """,
                (
                    uuid4(), session_id, project_id, workspace_id,
                    agent_id, provider_id, started_at, completed_at,
                    duration_ms, completion_reason, exit_code,
                    peak_rss_bytes, peak_cpu_core_basis_points, cpu_capacity_basis_points,
                    triggered_metric, triggered_value, configured_threshold,
                    sigterm_sent, group_was_absent, sigkill_attempted,
                    final_group_alive, cleanup_confirmed, termination_error_category,
                ),
        )
    finally:
        connection.close()


def _record_completed_worker(database_url: str, record: dict[str, object], result_pipe) -> None:
    try:
        # The child builds NO Store and reads NO environment: it receives the
        # already-composed parent's URL as a plain spawn argument and calls the
        # module-level write above (Phase A config objects are not transferable).
        _write_completed_history_record(database_url, **record)
        result_pipe.send(("ok", None))
    except BaseException as exc:
        try:
            result_pipe.send(("error", type(exc).__name__))
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        result_pipe.close()


def _run_history_process(
    database_url: str,
    record: dict[str, object],
    *,
    operation_bound: float = HISTORY_OPERATION_BOUND_SECONDS,
    close_reserve: float = HISTORY_CLOSE_RESERVE_SECONDS,
    target=None,
) -> None:
    deadline = time.monotonic() + operation_bound
    worker_target = _record_completed_worker if target is None else target
    context = multiprocessing.get_context("spawn")
    parent_pipe = None
    child_pipe = None
    worker = None
    try:
        parent_pipe, child_pipe = context.Pipe(duplex=False)
        worker = context.Process(
            target=worker_target,
            args=(database_url, record, child_pipe),
            daemon=False,
        )
        worker.start()
        child_pipe.close()
        child_pipe = None
        worker.join(max(0.0, deadline - time.monotonic() - close_reserve))
        if worker.is_alive():
            worker.terminate()
            worker.join(max(0.0, min(close_reserve / 2, deadline - time.monotonic())))
        if worker.is_alive():
            worker.kill()
            worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            raise TimeoutError("terminal history helper did not exit after SIGKILL")
        if not parent_pipe.poll():
            if worker.exitcode == 0:
                raise RuntimeError("terminal history helper returned no result")
            raise TimeoutError("terminal history operation exceeded bounded deadline")
        try:
            status, detail = parent_pipe.recv()
        except EOFError as exc:
            raise TimeoutError("terminal history operation exceeded bounded deadline") from exc
        if status != "ok":
            raise RuntimeError(f"terminal history write failed: {detail}")
    finally:
        if child_pipe is not None:
            child_pipe.close()
        if parent_pipe is not None:
            parent_pipe.close()
        if worker is not None:
            if worker.is_alive():
                worker.kill()
                worker.join(max(0.0, deadline - time.monotonic()))
            if not worker.is_alive():
                worker.close()


def _replace_constraints(connection: psycopg.Connection) -> None:
    constraints = {
        "terminal_execution_history_completion_reason_ck": "completion_reason IN ('explicit_stop', 'max_lifetime_expiry', 'process_exit', 'resource_limit', 'backend_shutdown')",
        "terminal_execution_history_peak_rss_nonnegative_ck": "peak_rss_bytes IS NULL OR peak_rss_bytes >= 0",
        "terminal_execution_history_cpu_nonnegative_ck": "peak_cpu_core_basis_points IS NULL OR peak_cpu_core_basis_points >= 0",
        "terminal_execution_history_cpu_capacity_ck": "cpu_capacity_basis_points IS NULL OR cpu_capacity_basis_points > 0",
        "terminal_execution_history_cpu_pair_ck": "(peak_cpu_core_basis_points IS NULL AND cpu_capacity_basis_points IS NULL) OR (peak_cpu_core_basis_points IS NOT NULL AND cpu_capacity_basis_points IS NOT NULL)",
        "terminal_execution_history_cpu_range_ck": "peak_cpu_core_basis_points IS NULL OR peak_cpu_core_basis_points <= cpu_capacity_basis_points",
        "terminal_execution_history_trigger_metric_ck": "triggered_metric IS NULL OR triggered_metric = 'rss_bytes'",
        "terminal_execution_history_termination_result_shape_ck": "(sigterm_sent IS NULL AND group_was_absent IS NULL AND sigkill_attempted IS NULL AND final_group_alive IS NULL AND cleanup_confirmed IS NULL AND termination_error_category IS NULL) OR (sigterm_sent IS NOT NULL AND group_was_absent IS NOT NULL AND sigkill_attempted IS NOT NULL AND cleanup_confirmed IS NOT NULL)",
        "terminal_execution_history_resource_trigger_ck": "(completion_reason = 'resource_limit' AND triggered_metric IS NOT NULL AND triggered_metric = 'rss_bytes' AND triggered_value IS NOT NULL AND triggered_value >= 0 AND configured_threshold IS NOT NULL AND configured_threshold > 0 AND triggered_value >= configured_threshold) OR (completion_reason <> 'resource_limit' AND triggered_metric IS NULL AND triggered_value IS NULL AND configured_threshold IS NULL)",
        "terminal_execution_history_new_reason_result_ck": "completion_reason NOT IN ('resource_limit', 'backend_shutdown') OR (sigterm_sent IS NOT NULL AND group_was_absent IS NOT NULL AND sigkill_attempted IS NOT NULL AND cleanup_confirmed IS NOT NULL AND (final_group_alive IS NOT NULL OR termination_error_category IN ('liveness_unknown', 'final_poll_timeout')))",
        "terminal_execution_history_cleanup_liveness_ck": "sigterm_sent IS NULL OR ((cleanup_confirmed IS TRUE AND final_group_alive IS FALSE) OR (cleanup_confirmed IS FALSE AND (final_group_alive IS TRUE OR final_group_alive IS NULL)))",
        "terminal_execution_history_group_absent_ck": "group_was_absent IS NOT TRUE OR (sigterm_sent IS FALSE AND sigkill_attempted IS FALSE AND final_group_alive IS FALSE AND cleanup_confirmed IS TRUE)",
        "terminal_execution_history_incomplete_error_ck": "cleanup_confirmed IS NOT FALSE OR termination_error_category IS NOT NULL",
        "terminal_execution_history_signal_order_ck": "sigkill_attempted IS NOT TRUE OR sigterm_sent IS TRUE",
        "terminal_execution_history_no_signal_absence_ck": "sigterm_sent IS NULL OR NOT (sigterm_sent IS FALSE AND sigkill_attempted IS FALSE AND final_group_alive IS FALSE) OR group_was_absent IS TRUE",
        "terminal_execution_history_termination_error_ck": "termination_error_category IS NULL OR termination_error_category IN ('stale_generation', 'signal_permission', 'term_wait_timeout', 'kill_wait_timeout', 'final_poll_timeout', 'liveness_unknown', 'drain_timeout')",
    }
    for name, expression in constraints.items():
        connection.execute(f"ALTER TABLE terminal_execution_history DROP CONSTRAINT IF EXISTS {name}")
        connection.execute(f"ALTER TABLE terminal_execution_history ADD CONSTRAINT {name} CHECK ({expression})")
