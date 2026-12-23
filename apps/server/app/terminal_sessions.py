from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException, Query

from .models import (
    DiagnosticsEvent,
    Project,
    TerminalProviderCapability,
    TerminalExecutionHistoryListResponse,
    TerminalSession,
    TerminalSessionCreateRequest,
    TerminalSessionListResponse,
    TerminalSessionResponse,
    TerminalSessionStartRequest,
)
from .agent_execution import AgentExecutionRegistry, default_execution_registry
from .agent_registry import get_agent
from .agent_status import resolve_agent_status
from .event_bus import default_event_bus
from .project_store import ProjectStore
from .runtime_command_guard import detect_dangerous_terminal_input
from .product_run_confinement import (
    ProductRunConfinementError,
    confine_provider_launch,
    runtime_confinement_provider,
)
from .terminal_launch_resolver import resolve_launch_request
from .terminal_output_stream import terminal_output_stream
from .terminal_process_registry import TerminalProcessRegistry
from .pty_process import ProcessGroupSnapshot, ProcessMeasurementError, TerminationResult
from .terminal_runtime import DIAGNOSTIC_AGENT_ID, build_terminal_capabilities
from .terminal_session_events import (
    TERMINAL_SESSION_EVENT_CREATED,
    TERMINAL_SESSION_EVENT_DANGEROUS_COMMAND_DETECTED,
    TERMINAL_SESSION_EVENT_INTERRUPTED,
    TERMINAL_SESSION_EVENT_RESUMED,
    TERMINAL_SESSION_EVENT_RESOURCE_CLEANUP_INCOMPLETE,
    TERMINAL_SESSION_EVENT_RESOURCE_CPU_CRITICAL,
    TERMINAL_SESSION_EVENT_RESOURCE_CRITICAL,
    TERMINAL_SESSION_EVENT_RESOURCE_ESCALATED,
    TERMINAL_SESSION_EVENT_RESOURCE_MEASUREMENT_FAILED,
    TERMINAL_SESSION_EVENT_RESOURCE_PERSISTENCE_FAILED,
    TERMINAL_SESSION_EVENT_RESOURCE_SHUTDOWN_WORKER_TIMEOUT,
    TERMINAL_SESSION_EVENT_RESOURCE_TERMINATION,
    TERMINAL_SESSION_EVENT_RESOURCE_WARNING,
    TERMINAL_SESSION_EVENT_STARTED,
    TERMINAL_SESSION_EVENT_TERMINATED,
)
from .terminal_execution_history_store import (
    TERMINAL_EXECUTION_HISTORY_MAX_LIMIT,
    TerminalExecutionHistoryStore,
    terminal_execution_history_store,
)
from .vault_secret_store import (
    DEEPSEEK_API_KEY,
    GEMINI_API_KEY,
    VaultSecretUnavailableError,
    get_standard_secret_definition,
    resolve_standard_secret,
)

logger = logging.getLogger("uvicorn.error")

# Secure Credentials Vault Foundation Phase 1 ADR Revision 3 (§5.14.3): the
# ONE code source of which registered Standard Secrets an interactive
# Runtime terminal consumes, keyed by the `confine_provider_launch` provider
# key (`product_run_confinement.runtime_confinement_provider`). Each entry is
# `(standard_key, legacy_env_var)`: exactly the registry secrets whose legacy
# variable name is in `_PROVIDER_AUTH_ALLOWLIST[provider]` today -- that
# allowlist is deliberately unchanged, and a test pins this mapping to it.
# Runtime `qwen`/`codex`/`claude`/`mimo` and the diagnostic PTY are not
# consumers (§5.3 boundaries) and are absent on purpose.
RUNTIME_PROVIDER_STANDARD_SECRETS: dict[str, tuple[tuple[str, str], ...]] = {
    "gemini": ((GEMINI_API_KEY, "GEMINI_API_KEY"),),
    "aider": (
        (DEEPSEEK_API_KEY, "DEEPSEEK_API_KEY"),
        (GEMINI_API_KEY, "GEMINI_API_KEY"),
    ),
}

# Fixed, secret-free 503 texts (§5.14.4 item 4, §5.14.5 B-broken).
RUNTIME_LAUNCH_ENV_NOT_RESOLVED_DETAIL = (
    "Runtime launch credentials for this provider were not resolved; the terminal was not started."
)

TERMINAL_SESSION_CREATED = "created"
TERMINAL_SESSION_RUNNING = "running"
TERMINAL_SESSION_TERMINATED = "terminated"
# Execution Safety State Foundation Phase 1A
# (docs/decisions/execution-safety-state-foundation-phase1-adr.md):
# supervision-only state. The PTY process itself is never touched by this
# transition -- it only changes who is allowed to consider the session
# supervised. Not a terminal outcome, not a historical record.
TERMINAL_SESSION_INTERRUPTED = "interrupted"

# Runtime Sessions Concurrency and Live System Panel Foundation Phase 1 ADR
# SS5-SS6: hard ceiling of 2 concurrent live interactive Terminal Runtime
# sessions, counted instance-wide -- across all projects, workspaces,
# agents, and browser tabs/clients. A session consumes one of the two slots
# while its status is one of these three; TERMINAL_SESSION_TERMINATED does
# not. created is included deliberately (metadata-only, no OS process yet)
# to close the race where two near-simultaneous create() calls could both
# pass a count check before either reaches running. interrupted is included
# because it is supervision-only (SS4 above) -- the underlying PTY process
# is still alive and still consuming real host resources.
MAX_LIVE_TERMINAL_SESSIONS = 2
_SLOT_CONSUMING_STATUSES = frozenset(
    {TERMINAL_SESSION_CREATED, TERMINAL_SESSION_RUNNING, TERMINAL_SESSION_INTERRUPTED}
)

# Console session absolute max lifetime: a hard ceiling on how long a
# session may run from its own start() call, regardless of how active or
# idle it is in the meantime. This is deliberately NOT an inactivity
# timeout — user input, terminal output, resize, and Chat/Console view
# switching must never reset or extend it (see _schedule_max_lifetime_expiry
# below, which reads this exactly once at schedule time). Default is 300
# minutes; before this, no code anywhere enforced any Console session
# duration limit at all (see docs/project-map.md).
RUNTIME_SESSION_TIMEOUT_SECONDS_ENV = "RUNTIME_SESSION_TIMEOUT_SECONDS"
DEFAULT_RUNTIME_SESSION_TIMEOUT_SECONDS = 18000
RUNTIME_SESSION_TIMEOUT_SECONDS = int(
    os.getenv(RUNTIME_SESSION_TIMEOUT_SECONDS_ENV, str(DEFAULT_RUNTIME_SESSION_TIMEOUT_SECONDS))
)

RESOURCE_WATCHDOG_ENABLED_ENV = "RUNTIME_RESOURCE_WATCHDOG_ENABLED"
RESOURCE_SAMPLE_SECONDS_ENV = "RUNTIME_RESOURCE_SAMPLE_SECONDS"
RESOURCE_RSS_WARNING_BYTES_ENV = "RUNTIME_RESOURCE_RSS_WARNING_BYTES"
RESOURCE_RSS_CRITICAL_BYTES_ENV = "RUNTIME_RESOURCE_RSS_CRITICAL_BYTES"
RESOURCE_RSS_CONFIRM_SAMPLES_ENV = "RUNTIME_RESOURCE_RSS_CONFIRM_SAMPLES"
RESOURCE_CPU_WARNING_ENV = "RUNTIME_RESOURCE_CPU_WARNING_CORE_BASIS_POINTS"
RESOURCE_CPU_CRITICAL_ENV = "RUNTIME_RESOURCE_CPU_CRITICAL_CORE_BASIS_POINTS"
RESOURCE_CPU_CONFIRM_SAMPLES_ENV = "RUNTIME_RESOURCE_CPU_CONFIRM_SAMPLES"


@dataclass(frozen=True)
class RuntimeResourcePolicy:
    enabled: bool = True
    sample_seconds: int = 5
    rss_warning_bytes: int = 805306368
    rss_critical_bytes: int = 1073741824
    rss_confirm_samples: int = 6
    cpu_warning_basis_points: int = 4000
    cpu_critical_basis_points: int = 6000
    cpu_confirm_samples: int = 12
    cpu_count: int | None = None


@dataclass
class ResourceWatchState:
    previous_snapshot: ProcessGroupSnapshot | None = None
    rss_critical_count: int = 0
    cpu_critical_count: int = 0
    rss_warning_episode: bool = False
    cpu_warning_episode: bool = False
    cpu_critical_episode: bool = False
    measurement_failure_episode: bool = False
    peak_rss_bytes: int = 0
    peak_cpu_basis_points: int | None = None
    policy_baseline_established: bool = False


@dataclass
class CompletionClaim:
    token: str
    generation: str | None
    reason: str
    owner_thread: int
    ownership_upper_bound_ticks: int | None
    shutdown_epoch: int
    event: threading.Event = field(default_factory=threading.Event)
    result: "TerminalSession | None" = None


def load_runtime_resource_policy(environ: dict[str, str] | None = None) -> RuntimeResourcePolicy:
    values = os.environ if environ is None else environ
    enabled_raw = values.get(RESOURCE_WATCHDOG_ENABLED_ENV, "true").strip().lower()
    booleans = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}
    enabled = booleans.get(enabled_raw)
    if enabled is False:
        logger.info("Runtime resource watchdog disabled by configuration")
        return RuntimeResourcePolicy(enabled=False)
    if enabled is None:
        logger.warning("Invalid runtime resource watchdog enable value; using safe enabled defaults")
        return _default_resource_policy()
    defaults = _default_resource_policy()
    try:
        policy = RuntimeResourcePolicy(
            enabled=True,
            sample_seconds=_bounded_int(values, RESOURCE_SAMPLE_SECONDS_ENV, defaults.sample_seconds, 1, 60),
            rss_warning_bytes=_bounded_int(
                values, RESOURCE_RSS_WARNING_BYTES_ENV, defaults.rss_warning_bytes, 1, 34359738368
            ),
            rss_critical_bytes=_bounded_int(
                values, RESOURCE_RSS_CRITICAL_BYTES_ENV, defaults.rss_critical_bytes, 1, 34359738368
            ),
            rss_confirm_samples=_bounded_int(
                values, RESOURCE_RSS_CONFIRM_SAMPLES_ENV, defaults.rss_confirm_samples, 1, 120
            ),
            cpu_warning_basis_points=_bounded_int(
                values, RESOURCE_CPU_WARNING_ENV, defaults.cpu_warning_basis_points, 1, 1000000
            ),
            cpu_critical_basis_points=_bounded_int(
                values, RESOURCE_CPU_CRITICAL_ENV, defaults.cpu_critical_basis_points, 1, 1000000
            ),
            cpu_confirm_samples=_bounded_int(
                values, RESOURCE_CPU_CONFIRM_SAMPLES_ENV, defaults.cpu_confirm_samples, 1, 120
            ),
            cpu_count=defaults.cpu_count,
        )
        if policy.rss_warning_bytes >= policy.rss_critical_bytes:
            raise ValueError("rss threshold order")
        if policy.cpu_warning_basis_points >= policy.cpu_critical_basis_points:
            raise ValueError("cpu threshold order")
        if policy.cpu_count is not None and policy.cpu_critical_basis_points > policy.cpu_count * 10000:
            raise ValueError("cpu threshold exceeds capacity")
        return policy
    except (TypeError, ValueError):
        logger.warning("Invalid runtime resource watchdog settings; using complete safe enabled defaults")
        return defaults


def _default_resource_policy() -> RuntimeResourcePolicy:
    cpu_count = os.cpu_count()
    if not isinstance(cpu_count, int) or cpu_count <= 0:
        logger.warning("Runtime CPU diagnostics disabled because online CPU count is unavailable")
        cpu_count = None
    return RuntimeResourcePolicy(cpu_count=cpu_count)


def _bounded_int(values: dict[str, str], key: str, default: int, minimum: int, maximum: int) -> int:
    raw = values.get(key)
    if raw is None:
        return default
    if raw.strip() == "":
        raise ValueError(key)
    value = int(raw, 10)
    if isinstance(value, bool) or value < minimum or value > maximum:
        raise ValueError(key)
    return value


DEFAULT_RUNTIME_RESOURCE_POLICY = load_runtime_resource_policy()

# Diagnostics Foundation Phase 2a: the subject_type terminal sessions use
# when publishing to default_event_bus, matching the existing
# "terminal_session" terminology already used throughout this module
# (TerminalSession, create_terminal_session_metadata, etc.) instead of
# introducing a new name for the same concept.
TERMINAL_SESSION_SUBJECT_TYPE = "terminal_session"

# Status transitions this phase is allowed to perform. A created session may
# terminate directly (never started) or start first; a running session may
# terminate, or become interrupted if its only WebSocket observer
# disconnects; an interrupted session may be explicitly resumed back to
# running or terminated -- never silently, always via mark_interrupted()/
# resume()/terminate() below.
_ALLOWED_STATUS_TRANSITIONS: dict[str, set[str]] = {
    TERMINAL_SESSION_CREATED: {TERMINAL_SESSION_RUNNING, TERMINAL_SESSION_TERMINATED},
    TERMINAL_SESSION_RUNNING: {TERMINAL_SESSION_TERMINATED, TERMINAL_SESSION_INTERRUPTED},
    TERMINAL_SESSION_INTERRUPTED: {TERMINAL_SESSION_RUNNING, TERMINAL_SESSION_TERMINATED},
}


class TerminalSessionManager:
    """Owns the in-memory terminal session registry and its lifecycle.

    Creating, listing, and terminating a session that never calls start()
    remain metadata-only operations that never touch a process. A session
    that calls start() owns a real PTY process, via TerminalProcessRegistry,
    until it is terminated.
    """

    def __init__(
        self,
        *,
        history_store: TerminalExecutionHistoryStore | None = None,
        resource_policy: RuntimeResourcePolicy = DEFAULT_RUNTIME_RESOURCE_POLICY,
    ) -> None:
        self._sessions: dict[str, TerminalSession] = {}
        self._processes = TerminalProcessRegistry()
        self._expiry_tasks: dict[str, asyncio.Task] = {}
        self._watchdog_tasks: dict[str, asyncio.Task] = {}
        self._snapshot_futures: dict[
            tuple[str, str, str], concurrent.futures.Future
        ] = {}
        self._completion_futures: dict[
            tuple[str, str | None, str], concurrent.futures.Future
        ] = {}
        self._started_at: dict[str, datetime] = {}
        self._generations: dict[str, str] = {}
        self._callback_tokens: dict[str, str] = {}
        self._policies: dict[str, RuntimeResourcePolicy] = {}
        self._resource_states: dict[str, ResourceWatchState] = {}
        self._claims: dict[str, CompletionClaim] = {}
        self._completion_lock = threading.RLock()
        self._history_store = history_store
        self._resource_policy = resource_policy
        self._shutdown_epoch = 0
        self._shutting_down = False
        self._persistence_available = True
        self._shutdown_timeout_diagnosed = False
        self._worker_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="terminal-runtime"
        )

    def create(self, request: TerminalSessionCreateRequest) -> TerminalSession:
        with self._completion_lock:
            # Runtime Sessions Concurrency and Live System Panel Foundation
            # Phase 1 ADR SS6: the count check and the insertion of a new
            # session must be atomic, so this lives inside the same
            # completion_lock section that already serializes every other
            # mutation of self._sessions -- not in the router layer, which
            # would reopen exactly the race this lock exists to prevent.
            live_count = sum(
                1 for session in self._sessions.values() if session.status in _SLOT_CONSUMING_STATUSES
            )
            if live_count >= MAX_LIVE_TERMINAL_SESSIONS:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Two Terminal Runtime sessions are already active. "
                        "Terminate one before starting another."
                    ),
                )
            timestamp = _utc_now()
            session = TerminalSession(
                session_id=str(uuid4()),
                project_id=request.project_id,
                workspace_id=request.workspace_id,
                agent_id=request.agent_id,
                provider_id=request.provider_id,
                status=TERMINAL_SESSION_CREATED,
                created_at=timestamp,
                updated_at=timestamp,
            )
            self._sessions[session.session_id] = session
            default_event_bus.publish(
                subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
                subject_id=session.session_id,
                event_type=TERMINAL_SESSION_EVENT_CREATED,
                payload={"agent_id": session.agent_id, "provider_id": session.provider_id},
            )
            return session

    def get(self, session_id: str) -> TerminalSession | None:
        with self._completion_lock:
            return self._sessions.get(session_id)

    def list_events(self, session_id: str) -> list[DiagnosticsEvent]:
        return default_event_bus.list_events(
            subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
            subject_id=session_id,
        )

    def list(self) -> list[TerminalSession]:
        with self._completion_lock:
            return list(self._sessions.values())

    def is_process_alive(self, session_id: str) -> bool:
        try:
            return self._processes.is_alive(session_id)
        except KeyError:
            return False

    def start(
        self,
        session_id: str,
        *,
        project_store: ProjectStore,
        execution_registry: AgentExecutionRegistry = default_execution_registry,
        start_request: TerminalSessionStartRequest | None = None,
        launch_base_env: Mapping[str, str] | None = None,
    ) -> TerminalSession:
        # Secure Credentials Vault Foundation Phase 1 ADR Revision 3
        # (§5.14.4/§5.14.6): `launch_base_env` is the already-resolved,
        # caller-built LOCAL environment for a Vault-consuming Runtime
        # provider (see `resolve_runtime_launch_base_env`). This method
        # stays synchronous and performs NO Vault/database I/O and no
        # `await`; that resolution happens before this critical section is
        # entered, so `_completion_lock` is never held across it.
        with self._completion_lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Terminal session not found.")
            allowed_targets = _ALLOWED_STATUS_TRANSITIONS.get(session.status, set())
            if TERMINAL_SESSION_RUNNING not in allowed_targets:
                raise HTTPException(status_code=400, detail="Invalid terminal session status transition.")
            launch_request = resolve_launch_request(
                session,
                project_store=project_store,
                execution_registry=execution_registry,
            )
            if self._shutting_down:
                raise HTTPException(status_code=503, detail="Terminal Runtime is shutting down.")
            # Generated Product Root & CraftCore Platform Self-Protection ADR
            # SS4/SS12.5: an interactive Runtime launch of a credentialed
            # native provider CLI is confined through the same common
            # boundary as the chat runners, or fails closed. The non-agent
            # diagnostic PTY validator is not a provider process and is not
            # routed through it.
            launch_command = launch_request.command
            launch_cwd = launch_request.workspace_path
            launch_env: dict[str, str] | None = None
            confinement_provider = runtime_confinement_provider(
                launch_request.agent_id, launch_request.provider_id
            )
            if confinement_provider is not None:
                if confinement_provider in RUNTIME_PROVIDER_STANDARD_SECRETS and launch_base_env is None:
                    # §5.14.4 item 4 (no bypass): a Vault-consuming Runtime
                    # provider is never launched from the ambient backend
                    # environment; without the resolved `launch_base_env`
                    # Vault-authoritative state B would hold only by
                    # convention. Raised before any process is spawned and
                    # before any session state changes.
                    raise HTTPException(
                        status_code=503,
                        detail=RUNTIME_LAUNCH_ENV_NOT_RESOLVED_DETAIL,
                    )
                try:
                    confined = confine_provider_launch(
                        launch_command,
                        workspace_path=launch_cwd,
                        provider=confinement_provider,
                        base_env=launch_base_env,
                    )
                except ProductRunConfinementError as exc:
                    raise HTTPException(
                        status_code=503,
                        detail=f"Product Run confinement unavailable: {exc}",
                    ) from exc
                launch_command = confined.argv
                launch_cwd = confined.cwd
                launch_env = confined.env
            registered = self._processes.start(
                session_id,
                command=launch_command,
                cwd=launch_cwd,
                env=launch_env,
                on_output=lambda chunk: terminal_output_stream.publish(session_id, chunk),
                on_exit=lambda generation, callback_token, exit_boundary: self._handle_process_exit(
                    session_id, generation, callback_token, exit_boundary
                ),
                defer_callback=True,
            )
            try:
                started_at = datetime.now(UTC)
                updated = session.model_copy(
                    update={"status": TERMINAL_SESSION_RUNNING, "updated_at": started_at.isoformat()}
                )
                self._sessions[session_id] = updated
                self._started_at[session_id] = started_at
                self._generations[session_id] = registered.generation
                self._callback_tokens[session_id] = registered.callback_token
                self._policies[session_id] = self._resource_policy
                self._resource_states[session_id] = ResourceWatchState()
                # The manager lock prevents the exact callback from entering
                # completion until all remaining start bookkeeping finishes.
                self._processes.activate(session_id, registered.generation)
                acknowledgement = start_request.acknowledgement if start_request is not None else None
                default_event_bus.publish(
                    subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
                    subject_id=session_id,
                    event_type=TERMINAL_SESSION_EVENT_STARTED,
                    payload={
                        "agent_id": updated.agent_id,
                        "provider_id": updated.provider_id,
                        "acknowledgement": {
                            "acknowledged": bool(acknowledgement.acknowledged) if acknowledgement is not None else False,
                            "notice": acknowledgement.notice if acknowledgement is not None else None,
                        },
                    },
                )
                self._schedule_max_lifetime_expiry(session_id)
                self._schedule_resource_watchdog(session_id, registered.generation)
            except BaseException:
                for task_map in (self._expiry_tasks, self._watchdog_tasks):
                    pending = task_map.pop(session_id, None)
                    if pending is not None:
                        pending.cancel()
                self._processes.rollback(session_id, registered.generation)
                self._sessions[session_id] = session
                self._started_at.pop(session_id, None)
                self._generations.pop(session_id, None)
                self._callback_tokens.pop(session_id, None)
                self._policies.pop(session_id, None)
                self._resource_states.pop(session_id, None)
                raise
            return updated

    def _schedule_resource_watchdog(self, session_id: str, generation: str) -> None:
        policy = self._policies.get(session_id)
        if policy is None or not policy.enabled:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._resource_watchdog(session_id, generation))
        except RuntimeError:
            return
        self._watchdog_tasks[session_id] = task

    async def _resource_watchdog(self, session_id: str, generation: str) -> None:
        policy = self._policies[session_id]
        try:
            while True:
                with self._completion_lock:
                    if self._shutting_down or not self._watchdog_is_current(session_id, generation):
                        return
                operation_token = str(uuid4())
                key = (session_id, generation, operation_token)
                with self._completion_lock:
                    if self._shutting_down or not self._watchdog_is_current(session_id, generation):
                        return
                    worker = self._worker_executor.submit(
                        self._processes.snapshot, session_id, generation
                    )
                    self._snapshot_futures[key] = worker
                task = asyncio.wrap_future(worker)
                worker.add_done_callback(
                    lambda completed, snapshot_key=key: self._forget_snapshot(snapshot_key, completed)
                )
                try:
                    snapshot = await asyncio.shield(task)
                except asyncio.CancelledError:
                    return
                except (ProcessMeasurementError, RuntimeError, KeyError) as exc:
                    category = exc.category if isinstance(exc, ProcessMeasurementError) else type(exc).__name__
                    if category in ("process_disappeared", "stale_generation"):
                        return
                    self._handle_measurement_failure(session_id, generation, category)
                else:
                    with self._completion_lock:
                        if not self._watchdog_is_current(session_id, generation):
                            return
                    await self._apply_snapshot(session_id, generation, snapshot, policy)
                finally:
                    with self._completion_lock:
                        current = self._snapshot_futures.get(key)
                        if current is worker and worker.done():
                            self._snapshot_futures.pop(key, None)
                await asyncio.sleep(policy.sample_seconds)
        except asyncio.CancelledError:
            return
        finally:
            with self._completion_lock:
                current = self._watchdog_tasks.get(session_id)
                if current is asyncio.current_task():
                    self._watchdog_tasks.pop(session_id, None)

    def _watchdog_is_current(self, session_id: str, generation: str) -> bool:
        session = self._sessions.get(session_id)
        return (
            session is not None
            and session.status in (TERMINAL_SESSION_RUNNING, TERMINAL_SESSION_INTERRUPTED)
            and self._generations.get(session_id) == generation
            and session_id not in self._claims
        )

    async def _apply_snapshot(
        self,
        session_id: str,
        generation: str,
        snapshot: ProcessGroupSnapshot,
        policy: RuntimeResourcePolicy,
    ) -> None:
        should_complete = False
        confirmation_samples = 0
        with self._completion_lock:
            if not self._watchdog_is_current(session_id, generation):
                return
            state = self._resource_states.get(session_id)
            if state is None:
                return
            if snapshot.partial:
                self._handle_measurement_failure(session_id, generation, "partial_snapshot")
                return
            state.peak_rss_bytes = max(state.peak_rss_bytes, snapshot.rss_bytes)
            state.measurement_failure_episode = False
            if not state.policy_baseline_established:
                state.policy_baseline_established = True
                state.previous_snapshot = snapshot
                return
            self._update_warning_episode(
                session_id, "rss_bytes", snapshot.rss_bytes, policy.rss_warning_bytes, state,
                member_count=len(snapshot.members),
            )
            if snapshot.rss_bytes >= policy.rss_critical_bytes:
                state.rss_critical_count += 1
            else:
                state.rss_critical_count = 0
            cpu_value = _cpu_basis_points(state.previous_snapshot, snapshot, policy.cpu_count)
            if cpu_value is not None:
                state.peak_cpu_basis_points = max(state.peak_cpu_basis_points or 0, cpu_value)
                self._update_warning_episode(
                    session_id, "cpu_core_basis_points", cpu_value, policy.cpu_warning_basis_points, state,
                    member_count=len(snapshot.members),
                )
                if cpu_value >= policy.cpu_critical_basis_points:
                    state.cpu_critical_count += 1
                    if state.cpu_critical_count >= policy.cpu_confirm_samples and not state.cpu_critical_episode:
                        state.cpu_critical_episode = True
                        self._publish_resource_event(
                            session_id,
                            TERMINAL_SESSION_EVENT_RESOURCE_CPU_CRITICAL,
                            metric="cpu_core_basis_points",
                            observed=cpu_value,
                            threshold=policy.cpu_critical_basis_points,
                            count=state.cpu_critical_count,
                            required=policy.cpu_confirm_samples,
                            member_count=len(snapshot.members),
                        )
                else:
                    state.cpu_critical_count = 0
                    state.cpu_critical_episode = False
            state.previous_snapshot = snapshot
            should_complete = state.rss_critical_count >= policy.rss_confirm_samples
            confirmation_samples = state.rss_critical_count
        if should_complete:
            self._publish_resource_event(
                session_id,
                TERMINAL_SESSION_EVENT_RESOURCE_CRITICAL,
                metric="rss_bytes",
                observed=snapshot.rss_bytes,
                threshold=policy.rss_critical_bytes,
                count=confirmation_samples,
                required=policy.rss_confirm_samples,
                member_count=len(snapshot.members),
            )
            await self._offload_completion(
                session_id,
                completion_reason="resource_limit",
                terminate_process=True,
                expected_generation=generation,
                triggered_metric="rss_bytes",
                triggered_value=snapshot.rss_bytes,
                configured_threshold=policy.rss_critical_bytes,
                confirmation_samples=confirmation_samples,
                required_samples=policy.rss_confirm_samples,
            )

    def _forget_snapshot(
        self, key: tuple[str, str, str], future: concurrent.futures.Future
    ) -> None:
        with self._completion_lock:
            if self._snapshot_futures.get(key) is future:
                self._snapshot_futures.pop(key, None)

    async def _offload_completion(
        self,
        session_id: str,
        *,
        _shutdown_authorized: bool = False,
        **kwargs: object,
    ) -> TerminalSession:
        with self._completion_lock:
            if self._shutting_down and not _shutdown_authorized:
                raise RuntimeError("Terminal Runtime is shutting down.")
            generation = self._generations.get(session_id)
            operation_token = str(uuid4())
            key = (session_id, generation, operation_token)
            worker = self._worker_executor.submit(lambda: self._complete(session_id, **kwargs))
            self._completion_futures[key] = worker
        future = asyncio.wrap_future(worker)
        worker.add_done_callback(
            lambda completed, completion_key=key: self._forget_completion(completion_key, completed)
        )
        return await asyncio.shield(future)

    def _forget_completion(
        self, key: tuple[str, str | None, str], future: concurrent.futures.Future
    ) -> None:
        with self._completion_lock:
            if self._completion_futures.get(key) is future:
                self._completion_futures.pop(key, None)

    def _update_warning_episode(
        self,
        session_id: str,
        metric: str,
        value: int,
        threshold: int,
        state: ResourceWatchState,
        *,
        member_count: int,
    ) -> None:
        attr = "rss_warning_episode" if metric == "rss_bytes" else "cpu_warning_episode"
        active = getattr(state, attr)
        if value >= threshold and not active:
            setattr(state, attr, True)
            self._publish_resource_event(
                session_id, TERMINAL_SESSION_EVENT_RESOURCE_WARNING, metric=metric, observed=value,
                threshold=threshold, member_count=member_count
            )
        elif value < threshold:
            setattr(state, attr, False)

    def _handle_measurement_failure(self, session_id: str, generation: str, category: str) -> None:
        with self._completion_lock:
            if not self._watchdog_is_current(session_id, generation):
                return
            state = self._resource_states[session_id]
            state.rss_critical_count = 0
            state.cpu_critical_count = 0
            if state.measurement_failure_episode:
                return
            state.measurement_failure_episode = True
        self._publish_resource_event(
            session_id, TERMINAL_SESSION_EVENT_RESOURCE_MEASUREMENT_FAILED,
            failure_stage="snapshot", error_type=category
        )
        logger.warning("Runtime resource measurement degraded session_id=%s category=%s", session_id, category)

    def _publish_resource_event(self, session_id: str, event_type: str, **payload: object) -> None:
        with self._completion_lock:
            session = self._sessions.get(session_id)
            if (
                session is None
                or session.status == TERMINAL_SESSION_TERMINATED
                or session_id in self._claims
                or self._shutting_down
            ):
                return
            policy = self._policies.get(session_id)
            normalized = dict(payload)
            if "observed" in normalized:
                normalized["observed_value"] = normalized.pop("observed")
            if "count" in normalized:
                normalized["consecutive_samples"] = normalized.pop("count")
            if "required" in normalized:
                normalized["required_samples"] = normalized.pop("required")
            values = {
                "project_id": session.project_id,
                "workspace_id": session.workspace_id,
                "agent_id": session.agent_id,
                "provider_id": session.provider_id,
                "sample_interval_seconds": policy.sample_seconds if policy else None,
                **normalized,
            }
            default_event_bus.publish(
                subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
                subject_id=session_id,
                event_type=event_type,
                payload=values,
            )

    def _schedule_max_lifetime_expiry(self, session_id: str) -> None:
        """Schedule this session's one-shot, absolute max-lifetime expiry.

        Read once, right now, at start() time — never re-read or rescheduled
        by write_input/resize/anything else, so nothing after this point can
        extend or reset it. Not an idle timer: it fires this many seconds
        after start() regardless of how active the session is in between.

        Skips scheduling (safe no-op) if there is no running event loop.
        Production always calls start() from inside a FastAPI request
        handler, which always has one; several existing synchronous unit
        tests call start() directly with no loop running at all, and must
        keep working unchanged.
        """
        try:
            task = asyncio.get_running_loop().create_task(self._expire_after_max_lifetime(session_id))
        except RuntimeError:
            return
        with self._completion_lock:
            if self._sessions.get(session_id) is not None:
                self._expiry_tasks[session_id] = task

    async def _expire_after_max_lifetime(self, session_id: str) -> None:
        try:
            await asyncio.sleep(RUNTIME_SESSION_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            return
        with self._completion_lock:
            session = self._sessions.get(session_id)
        if session is None or session.status not in (TERMINAL_SESSION_RUNNING, TERMINAL_SESSION_INTERRUPTED):
            # Already stopped (manual Stop, or some other path) before the
            # timer fired — nothing to do, and nothing to raise. Interrupted
            # sessions are deliberately NOT excluded here (Execution Safety
            # State Foundation Phase 1A): losing frontend supervision must
            # never pause the max-lifetime clock the still-running PTY
            # process is already subject to.
            return
        await self._offload_completion(
            session_id,
            completion_reason="max_lifetime_expiry",
            terminate_process=True,
        )

    def mark_interrupted(self, session_id: str) -> None:
        """Record that the session's only WebSocket observer disconnected
        while the PTY process was still running (Execution Safety State
        Foundation Phase 1A). The process itself is never touched here --
        no signal is sent, no cleanup runs, process identity is unchanged.
        This only changes who is allowed to consider the session
        supervised.

        Idempotent: a no-op unless the session is currently RUNNING, so it
        is safe to call unconditionally from terminal_socket()'s cleanup
        path regardless of why that path was reached (an abrupt client
        disconnect, or the ordinary post-"exited" cleanup of an already
        TERMINATED session).
        """
        with self._completion_lock:
            session = self._sessions.get(session_id)
            if session is None or session.status != TERMINAL_SESSION_RUNNING:
                return
            updated = session.model_copy(
                update={"status": TERMINAL_SESSION_INTERRUPTED, "updated_at": _utc_now()}
            )
            self._sessions[session_id] = updated
            default_event_bus.publish(
                subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
                subject_id=session_id,
                event_type=TERMINAL_SESSION_EVENT_INTERRUPTED,
                payload={"agent_id": updated.agent_id, "provider_id": updated.provider_id},
            )

    def resume(self, session_id: str) -> TerminalSession:
        """Reattach supervision to an interrupted session's still-running
        PTY process (Execution Safety State Foundation Phase 1A). Never
        creates a new process or a new execution identity -- reuses the
        same session_id and the same PtyProcessHandle
        TerminalProcessRegistry already holds; the caller is expected to
        open a new `/ws/terminal/{session_id}` connection immediately
        after this succeeds, exactly like attaching to any other RUNNING
        session.

        If the process already exited while unsupervised, there is
        nothing to resume: the session is finalized through the existing
        completion path instead (mirrors process_exit), and callers
        receive an explicit error rather than a session that claims to be
        running.
        """
        with self._completion_lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Terminal session not found.")
            if session.status != TERMINAL_SESSION_INTERRUPTED:
                raise HTTPException(status_code=400, detail="Invalid terminal session status transition.")
            if self.is_process_alive(session_id):
                updated = session.model_copy(
                    update={"status": TERMINAL_SESSION_RUNNING, "updated_at": _utc_now()}
                )
                self._sessions[session_id] = updated
                default_event_bus.publish(
                    subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
                    subject_id=session_id,
                    event_type=TERMINAL_SESSION_EVENT_RESUMED,
                    payload={"agent_id": updated.agent_id, "provider_id": updated.provider_id},
                )
                return updated
        # Only the exact registered handle's exit callback may claim a
        # natural process exit. It carries the generation/token and the
        # boot-tick boundary needed to distinguish old members from a
        # reused numeric PGID. The callback will settle this session.
        raise HTTPException(status_code=409, detail="Terminal session process is no longer running.")

    def _handle_process_exit(
        self,
        session_id: str,
        generation: str,
        callback_token: str,
        exit_boundary_ticks: int,
    ) -> None:
        try:
            terminal_output_stream.mark_exited(session_id)
        finally:
            self._complete(
                session_id,
                completion_reason="process_exit",
                terminate_process=True,
                expected_generation=generation,
                callback_token=callback_token,
                ownership_upper_bound_ticks=exit_boundary_ticks,
            )

    def write_input(self, session_id: str, data: bytes) -> None:
        with self._completion_lock:
            session = self._sessions.get(session_id)
        if session is None or session.status != TERMINAL_SESSION_RUNNING:
            return
        self._audit_terminal_input(session, data)
        try:
            self._processes.write(session_id, data)
        except (KeyError, OSError):
            # Session metadata says running but the process is gone/closing;
            # dropping the input is safe, the client will see an exited frame.
            pass

    def _audit_terminal_input(self, session: TerminalSession, data: bytes) -> None:
        text = data.decode("utf-8", errors="replace")
        match = detect_dangerous_terminal_input(text)
        if match is None:
            return
        default_event_bus.publish(
            subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
            subject_id=session.session_id,
            event_type=TERMINAL_SESSION_EVENT_DANGEROUS_COMMAND_DETECTED,
            payload={
                "agent_id": session.agent_id,
                "provider_id": session.provider_id,
                "matched_rule": match.rule_id,
                "preview": match.preview,
            },
        )

    def resize(self, session_id: str, *, rows: int, cols: int) -> None:
        with self._completion_lock:
            session = self._sessions.get(session_id)
        if session is None or session.status != TERMINAL_SESSION_RUNNING:
            return
        try:
            self._processes.resize(session_id, rows=rows, cols=cols)
        except (KeyError, OSError):
            # Same rationale as write_input: a resize racing process exit is
            # safe to drop.
            pass

    def terminate(self, session_id: str) -> TerminalSession:
        return self._complete(
            session_id,
            completion_reason="explicit_stop",
            terminate_process=True,
            external=True,
        )

    async def terminate_async(self, session_id: str) -> TerminalSession:
        return await self._offload_completion(
            session_id,
            completion_reason="explicit_stop",
            terminate_process=True,
            external=True,
        )

    def _complete(
        self,
        session_id: str,
        *,
        completion_reason: str,
        terminate_process: bool = False,
        exit_code: int | None = None,
        external: bool = False,
        expected_generation: str | None = None,
        callback_token: str | None = None,
        ownership_upper_bound_ticks: int | None = None,
        triggered_metric: str | None = None,
        triggered_value: int | None = None,
        configured_threshold: int | None = None,
        confirmation_samples: int | None = None,
        required_samples: int | None = None,
    ) -> TerminalSession:
        # Phase A: one first-wins claim while holding the manager lock.
        with self._completion_lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Terminal session not found.")
            existing_claim = self._claims.get(session_id)
            if existing_claim is not None:
                claim = existing_claim
                owner = False
            else:
                claim = None
                owner = True
            if session.status == TERMINAL_SESSION_TERMINATED:
                if owner and external:
                    raise HTTPException(status_code=400, detail="Invalid terminal session status transition.")
                if owner:
                    return session
            generation = self._generations.get(session_id)
            if expected_generation is not None and generation != expected_generation:
                return session
            if callback_token is not None and self._callback_tokens.get(session_id) != callback_token:
                return session
            if claim is None:
                claim = CompletionClaim(
                    token=str(uuid4()),
                    generation=generation,
                    reason=completion_reason,
                    owner_thread=threading.get_ident(),
                    ownership_upper_bound_ticks=ownership_upper_bound_ticks,
                    shutdown_epoch=self._shutdown_epoch,
                )
                self._claims[session_id] = claim
                owner = True
        if not owner:
            claim.event.wait(timeout=25.0)
            if claim.result is not None:
                return claim.result
            with self._completion_lock:
                return self._sessions[session_id]

        # Phase B: bounded process cleanup with no manager lock held.
        termination_result = _empty_termination_result(exit_code)
        if terminate_process and generation is not None:
            if completion_reason == "resource_limit":
                self._publish_claim_diagnostic(
                    session_id,
                    claim,
                    event_type=TERMINAL_SESSION_EVENT_RESOURCE_TERMINATION,
                    completion_reason=completion_reason,
                    metric=triggered_metric,
                    observed_value=triggered_value,
                    threshold=configured_threshold,
                    consecutive_samples=confirmation_samples,
                    required_samples=required_samples,
                )
            try:
                termination_result = self._processes.terminate(
                    session_id,
                    generation,
                    ownership_upper_bound_ticks=ownership_upper_bound_ticks,
                )
            except (KeyError, RuntimeError):
                termination_result = TerminationResult(
                    exit_code, False, False, False, None, False, "stale_generation"
                )
        if termination_result.sigkill_attempted:
            self._publish_claim_diagnostic(
                session_id,
                claim,
                event_type=TERMINAL_SESSION_EVENT_RESOURCE_ESCALATED,
                completion_reason=completion_reason,
                **_termination_diagnostic_payload(termination_result),
            )
        if not termination_result.cleanup_confirmed:
            self._publish_claim_diagnostic(
                session_id,
                claim,
                event_type=TERMINAL_SESSION_EVENT_RESOURCE_CLEANUP_INCOMPLETE,
                completion_reason=completion_reason,
                **_termination_diagnostic_payload(termination_result),
            )
            logger.error(
                "Runtime process cleanup incomplete session_id=%s reason=%s error_category=%s",
                session_id,
                completion_reason,
                termination_result.error_category,
            )

        # Phase C: matching claim owner finalizes state and reserves one record/event.
        history_record: dict[str, object] | None = None
        with self._completion_lock:
            current_claim = self._claims.get(session_id)
            if current_claim is not claim or current_claim.token != claim.token:
                return self._sessions[session_id]
            if claim.shutdown_epoch != self._shutdown_epoch:
                claim.event.set()
                self._claims.pop(session_id, None)
                return self._sessions[session_id]
            session = self._sessions[session_id]
            completed_at = datetime.now(UTC)
            updated = session.model_copy(
                update={"status": TERMINAL_SESSION_TERMINATED, "updated_at": completed_at.isoformat()}
            )
            self._sessions[session_id] = updated
            pending_expiry_task = self._expiry_tasks.pop(session_id, None)
            watchdog_task = self._watchdog_tasks.pop(session_id, None)
            for pending in (pending_expiry_task, watchdog_task):
                if pending is not None and not pending.done():
                    try:
                        if pending is not asyncio.current_task(loop=pending.get_loop()):
                            pending.get_loop().call_soon_threadsafe(pending.cancel)
                    except RuntimeError:
                        pending.get_loop().call_soon_threadsafe(pending.cancel)
            started_at = self._started_at.pop(session_id, None)
            resource_state = self._resource_states.pop(session_id, ResourceWatchState())
            policy = self._policies.pop(session_id, None)
            if started_at is not None and self._history_store is not None:
                history_record = {
                    "session_id": session_id,
                    "project_id": updated.project_id,
                    "workspace_id": updated.workspace_id,
                    "agent_id": updated.agent_id,
                    "provider_id": updated.provider_id,
                    "started_at": started_at,
                    "completed_at": completed_at,
                    "completion_reason": claim.reason,
                    "exit_code": termination_result.launcher_exit_code,
                    "peak_rss_bytes": resource_state.peak_rss_bytes,
                    "peak_cpu_core_basis_points": resource_state.peak_cpu_basis_points,
                    "cpu_capacity_basis_points": (
                        policy.cpu_count * 10000
                        if policy and policy.cpu_count and resource_state.peak_cpu_basis_points is not None
                        else None
                    ),
                    "triggered_metric": triggered_metric if claim.reason == "resource_limit" else None,
                    "triggered_value": triggered_value if claim.reason == "resource_limit" else None,
                    "configured_threshold": configured_threshold if claim.reason == "resource_limit" else None,
                    "sigterm_sent": termination_result.sigterm_sent,
                    "group_was_absent": termination_result.group_was_absent,
                    "sigkill_attempted": termination_result.sigkill_attempted,
                    "final_group_alive": termination_result.final_group_alive,
                    "cleanup_confirmed": termination_result.cleanup_confirmed,
                    "termination_error_category": termination_result.error_category,
                }
            if generation is not None:
                self._processes.remove(session_id, generation)
            self._generations.pop(session_id, None)
            self._callback_tokens.pop(session_id, None)
            claim.result = updated
        persistence_reserved = False
        with self._completion_lock:
            dispatch_allowed = (
                self._claims.get(session_id) is claim
                and claim.shutdown_epoch == self._shutdown_epoch
            )
            if dispatch_allowed:
                # EventBus is in-memory and non-blocking.  Publishing while the
                # epoch lock is held removes the validation-to-publication gap.
                default_event_bus.publish(
                    subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
                    subject_id=session_id,
                    event_type=TERMINAL_SESSION_EVENT_TERMINATED,
                    payload={"agent_id": updated.agent_id, "provider_id": updated.provider_id},
                )
            persistence_reserved = bool(
                history_record is not None
                and self._persistence_available
                and dispatch_allowed
            )
        if history_record is not None and persistence_reserved:
            try:
                self._history_store.record_completed(**history_record)
            except Exception as exc:
                logger.error(
                    "Terminal execution history write failed session_id=%s stage=record_completed error_type=%s",
                    session_id,
                    type(exc).__name__,
                )
                self._publish_claim_diagnostic(
                    session_id,
                    claim,
                    updated,
                    event_type=TERMINAL_SESSION_EVENT_RESOURCE_PERSISTENCE_FAILED,
                    completion_reason=claim.reason,
                    failure_stage="history_write",
                    error_type=type(exc).__name__,
                )
        claim.event.set()
        with self._completion_lock:
            if self._claims.get(session_id) is claim:
                self._claims.pop(session_id, None)
        return updated

    async def shutdown(self) -> None:
        deadline = time.monotonic() + 25.0
        with self._completion_lock:
            self._shutting_down = True
            tasks = list(self._watchdog_tasks.values()) + list(self._expiry_tasks.values())
            active = [
                session_id
                for session_id, session in self._sessions.items()
                if session.status in (TERMINAL_SESSION_RUNNING, TERMINAL_SESSION_INTERRUPTED)
            ]
            active = list(dict.fromkeys(active + list(self._claims)))
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        completions = [
            asyncio.create_task(
                self._offload_completion(
                    session_id,
                    _shutdown_authorized=True,
                    completion_reason="backend_shutdown",
                    terminate_process=True,
                )
            )
            for session_id in active
        ]
        remaining = max(0.0, deadline - time.monotonic())
        if completions:
            done, pending = await asyncio.wait(completions, timeout=remaining)
            if pending:
                logger.warning("Runtime shutdown worker deadline exceeded count=%s", len(pending))
                self._publish_shutdown_timeout(active, len(pending), "completion")
                with self._completion_lock:
                    self._shutdown_epoch += 1
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        with self._completion_lock:
            workers = list(self._snapshot_futures.values()) + list(self._completion_futures.values())
        unfinished_workers = [future for future in workers if not future.done()]
        remaining = max(0.0, deadline - time.monotonic())
        if unfinished_workers and remaining > 0:
            while time.monotonic() < deadline and any(
                not future.done() for future in unfinished_workers
            ):
                await asyncio.sleep(0.01)
        still_running = [future for future in unfinished_workers if not future.done()]
        if still_running:
            logger.warning("Runtime shutdown underlying worker deadline exceeded count=%s", len(still_running))
            self._publish_shutdown_timeout(active, len(still_running), "worker")
            with self._completion_lock:
                self._shutdown_epoch += 1
        with self._completion_lock:
            self._persistence_available = False
            self._watchdog_tasks.clear()
            self._expiry_tasks.clear()
            self._snapshot_futures.clear()
            self._completion_futures.clear()
            for claim in self._claims.values():
                claim.event.set()
            self._claims.clear()
        self._worker_executor.shutdown(wait=not still_running, cancel_futures=True)

    def _publish_final_diagnostic(self, session: TerminalSession, event_type: str, **payload: object) -> None:
        with self._completion_lock:
            if not self._persistence_available:
                return
        default_event_bus.publish(
            subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
            subject_id=session.session_id,
            event_type=event_type,
            payload={
                "project_id": session.project_id,
                "workspace_id": session.workspace_id,
                "agent_id": session.agent_id,
                "provider_id": session.provider_id,
                **payload,
            },
        )

    def _publish_claim_diagnostic(
        self,
        session_id: str,
        claim: CompletionClaim,
        session: TerminalSession | None = None,
        *,
        event_type: str,
        **payload: object,
    ) -> None:
        with self._completion_lock:
            current = self._claims.get(session_id)
            if (
                not self._persistence_available
                or current is not claim
                or current.token != claim.token
                or current.generation != claim.generation
                or current.shutdown_epoch != self._shutdown_epoch
            ):
                return
            current_session = session or self._sessions.get(session_id)
            if current_session is None:
                return
            default_event_bus.publish(
                subject_type=TERMINAL_SESSION_SUBJECT_TYPE,
                subject_id=current_session.session_id,
                event_type=event_type,
                payload={
                    "project_id": current_session.project_id,
                    "workspace_id": current_session.workspace_id,
                    "agent_id": current_session.agent_id,
                    "provider_id": current_session.provider_id,
                    **payload,
                },
            )

    def _publish_shutdown_timeout(self, session_ids: list[str], count: int, stage: str) -> None:
        with self._completion_lock:
            if self._shutdown_timeout_diagnosed:
                return
            self._shutdown_timeout_diagnosed = True
        for session_id in dict.fromkeys(session_ids):
            with self._completion_lock:
                session = self._sessions.get(session_id)
            if session is not None:
                self._publish_final_diagnostic(
                    session,
                    TERMINAL_SESSION_EVENT_RESOURCE_SHUTDOWN_WORKER_TIMEOUT,
                    failure_stage=stage,
                    worker_count=count,
                )

    def clear(self) -> None:
        with self._completion_lock:
            self._sessions.clear()
            self._started_at.clear()
            self._generations.clear()
            self._callback_tokens.clear()
            self._policies.clear()
            self._resource_states.clear()
            self._claims.clear()


terminal_session_manager = TerminalSessionManager(history_store=terminal_execution_history_store)


async def resolve_runtime_launch_base_env(
    session_id: str,
    *,
    manager: TerminalSessionManager = terminal_session_manager,
) -> dict[str, str] | None:
    """Secure Credentials Vault Foundation Phase 1 ADR Revision 3 (§5.14.4):
    resolve the Standard Secrets an interactive Runtime terminal consumes and
    build its LOCAL launch environment -- BEFORE the synchronous, lock-held
    `TerminalSessionManager.start()` is entered.

    Returns None when the session is unknown (`start()` then raises 404 as
    today) or its provider consumes no registered Standard Secret (behaviour
    unchanged). For `gemini` / `aider` it returns `dict(os.environ)` -- a
    local copy, never the backend's own `os.environ` -- in which each
    resolved value overwrites the same-named variable:

      A         no Vault record  -> `resolve_standard_secret`'s transitional
                                    env fallback (nothing added if unset)
      B         record resolves  -> the Vault value overrides any ambient one
      B-broken  record unresolvable -> HTTP 503 with a fixed, secret-free
                                    text; nothing is launched and no env
                                    fallback is used. For `aider` a broken
                                    record for EITHER secret refuses the
                                    whole launch.

    All awaiting happens here, outside `_completion_lock` (`manager.get`
    takes it only briefly and does no I/O). The returned mapping is held by
    the caller's frame only.
    """
    session = manager.get(session_id)
    if session is None:
        return None
    provider = runtime_confinement_provider(session.agent_id, session.provider_id)
    bindings = RUNTIME_PROVIDER_STANDARD_SECRETS.get(provider or "")
    if not bindings:
        return None
    launch_base_env = dict(os.environ)
    for standard_key, env_var in bindings:
        try:
            value = await resolve_standard_secret(standard_key, env_var=env_var)
        except VaultSecretUnavailableError:
            definition = get_standard_secret_definition(standard_key)
            label = definition.label if definition is not None else "secret"
            raise HTTPException(
                status_code=503,
                detail=f"The stored {label} could not be resolved for this Runtime terminal.",
            ) from None
        if value:
            launch_base_env[env_var] = value
    return launch_base_env


def create_terminal_sessions_router(
    project_store: ProjectStore,
    manager: TerminalSessionManager = terminal_session_manager,
    history_store: TerminalExecutionHistoryStore = terminal_execution_history_store,
) -> APIRouter:
    router = APIRouter(prefix="/api/terminal", tags=["terminal"])

    @router.post("/sessions", status_code=201)
    async def create_terminal_session(request: TerminalSessionCreateRequest) -> TerminalSessionResponse:
        return await create_terminal_session_metadata(request, project_store=project_store, manager=manager)

    @router.get("/sessions")
    async def list_terminal_sessions() -> TerminalSessionListResponse:
        return TerminalSessionListResponse(sessions=list_terminal_session_metadata(manager=manager))

    @router.get("/sessions/{session_id}")
    async def get_terminal_session(session_id: str) -> TerminalSessionResponse:
        return get_terminal_session_metadata(session_id, manager=manager)

    @router.post("/sessions/{session_id}/start")
    async def start_terminal_session(
        session_id: str,
        request: TerminalSessionStartRequest = Body(default_factory=TerminalSessionStartRequest),
    ) -> TerminalSessionResponse:
        # Vault resolution (async, may raise a fixed 503) happens BEFORE the
        # synchronous, lock-held start (Vault ADR Revision 3, §5.14.4).
        launch_base_env = await resolve_runtime_launch_base_env(session_id, manager=manager)
        return start_terminal_session_metadata(
            session_id,
            request,
            project_store=project_store,
            manager=manager,
            launch_base_env=launch_base_env,
        )

    @router.post("/sessions/{session_id}/terminate")
    async def terminate_terminal_session(
        session_id: str, project_id: str, workspace_id: str
    ) -> TerminalSessionResponse:
        return await terminate_terminal_session_metadata_async(
            session_id,
            project_id=project_id,
            workspace_id=workspace_id,
            project_store=project_store,
            manager=manager,
        )

    @router.post("/sessions/{session_id}/resume")
    async def resume_terminal_session(session_id: str, project_id: str, workspace_id: str) -> TerminalSessionResponse:
        return resume_terminal_session_metadata(
            session_id,
            project_id=project_id,
            workspace_id=workspace_id,
            project_store=project_store,
            manager=manager,
        )

    @router.get("/executions")
    def list_terminal_execution_history(
        project_id: str,
        workspace_id: str,
        limit: int = Query(default=50, ge=1, le=TERMINAL_EXECUTION_HISTORY_MAX_LIMIT),
    ) -> TerminalExecutionHistoryListResponse:
        return list_terminal_execution_history_records(
            project_id=project_id,
            workspace_id=workspace_id,
            limit=limit,
            project_store=project_store,
            history_store=history_store,
        )

    return router


def list_terminal_execution_history_records(
    *,
    project_id: str,
    workspace_id: str,
    limit: int,
    project_store: ProjectStore,
    history_store: TerminalExecutionHistoryStore,
) -> TerminalExecutionHistoryListResponse:
    _validate_project_workspace_ids(project_id, workspace_id, project_store)
    return TerminalExecutionHistoryListResponse(
        executions=history_store.list_completed(
            project_id=project_id,
            workspace_id=workspace_id,
            limit=limit,
        )
    )


async def create_terminal_session_metadata(
    request: TerminalSessionCreateRequest,
    *,
    project_store: ProjectStore,
    manager: TerminalSessionManager = terminal_session_manager,
) -> TerminalSession:
    _validate_project_workspace(request, project_store)
    _validate_terminal_provider(request)
    await _validate_terminal_provider_is_authenticated(request.agent_id, request.provider_id)
    return manager.create(request)


def get_terminal_session_metadata(
    session_id: str,
    *,
    manager: TerminalSessionManager = terminal_session_manager,
) -> TerminalSession:
    session = manager.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Terminal session not found.")
    return session


def list_terminal_session_metadata(
    *,
    manager: TerminalSessionManager = terminal_session_manager,
) -> list[TerminalSession]:
    return manager.list()


def start_terminal_session_metadata(
    session_id: str,
    request: TerminalSessionStartRequest | None = None,
    *,
    project_store: ProjectStore,
    manager: TerminalSessionManager = terminal_session_manager,
    launch_base_env: Mapping[str, str] | None = None,
) -> TerminalSession:
    return manager.start(
        session_id,
        project_store=project_store,
        start_request=request,
        launch_base_env=launch_base_env,
    )


def _validate_terminate_ownership(
    session_id: str,
    *,
    project_id: str,
    workspace_id: str,
    project_store: ProjectStore,
    manager: TerminalSessionManager,
) -> None:
    """Ownership-echo check for POST .../terminate (Runtime Sessions
    Concurrency and Live System Panel Foundation Phase 1 ADR SS9): closes
    the accepted asymmetry with resume_terminal_session_metadata below --
    the caller's belief about which session this is must agree with the
    backend's own record before an authoritative termination proceeds.
    Same message/status for "no such session" and "session belongs to a
    different workspace" as resume already uses, for the same reason: never
    reveal that a session_id exists under different ownership than the
    caller supplied. This is confirmation, not a same-Workspace-only
    restriction -- SS9.1's narrow cross-Workspace Terminate (the Runtime
    Sessions overlay terminating a session that belongs to a Workspace
    other than whatever is "currently selected" in the caller's browser
    tab) remains reachable: the caller supplies the session's own recorded
    project_id/workspace_id, not the tab's current selection.
    """
    _validate_project_workspace_ids(project_id, workspace_id, project_store)
    session = manager.get(session_id)
    if session is None or session.project_id != project_id or session.workspace_id != workspace_id:
        raise HTTPException(status_code=404, detail="Terminal session not found.")


def terminate_terminal_session_metadata(
    session_id: str,
    *,
    project_id: str,
    workspace_id: str,
    project_store: ProjectStore,
    manager: TerminalSessionManager = terminal_session_manager,
) -> TerminalSession:
    _validate_terminate_ownership(
        session_id,
        project_id=project_id,
        workspace_id=workspace_id,
        project_store=project_store,
        manager=manager,
    )
    return manager.terminate(session_id)


async def terminate_terminal_session_metadata_async(
    session_id: str,
    *,
    project_id: str,
    workspace_id: str,
    project_store: ProjectStore,
    manager: TerminalSessionManager = terminal_session_manager,
) -> TerminalSession:
    """Async counterpart of terminate_terminal_session_metadata, used by the
    router below: identical ownership validation, then the same offloaded
    process cleanup (manager.terminate_async()) the router already called
    directly before this hardening.
    """
    _validate_terminate_ownership(
        session_id,
        project_id=project_id,
        workspace_id=workspace_id,
        project_store=project_store,
        manager=manager,
    )
    return await manager.terminate_async(session_id)


def resume_terminal_session_metadata(
    session_id: str,
    *,
    project_id: str,
    workspace_id: str,
    project_store: ProjectStore,
    manager: TerminalSessionManager = terminal_session_manager,
) -> TerminalSession:
    """Ownership-validated entry point for POST .../resume (Execution Safety
    State Foundation Phase 1A ownership clarification): every NEW recovery
    endpoint must resolve the workspace server-side, then verify the
    session actually belongs to it, before touching session state.

    Deliberately not folded into TerminalSessionManager.resume(): ownership
    validation is cross-cutting request validation, the same layering
    every other *_terminal_session_metadata() wrapper in this module
    already uses (see create_terminal_session_metadata's
    _validate_project_workspace). The existing GET/terminate endpoints are
    intentionally left unchanged -- see the ADR's ownership clarification;
    retrofitting them is separate future security-hardening work, not part
    of this phase.
    """
    workspace = project_store.get_workspace(project_id, workspace_id)
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found.")
    session = manager.get(session_id)
    if session is None or session.project_id != project_id or session.workspace_id != workspace_id:
        # Same message and status for "no such session" and "session
        # belongs to a different workspace" -- never reveal that a
        # session_id exists under different ownership than the caller
        # supplied.
        raise HTTPException(status_code=404, detail="Terminal session not found.")
    return manager.resume(session_id)


def _validate_project_workspace(request: TerminalSessionCreateRequest, project_store: ProjectStore) -> None:
    _validate_project_workspace_ids(request.project_id, request.workspace_id, project_store)


def _validate_project_workspace_ids(project_id: str, workspace_id: str, project_store: ProjectStore) -> None:
    project = _find_project(project_store.list_projects(), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    if not any(workspace.id == workspace_id for workspace in project.workspaces):
        raise HTTPException(status_code=404, detail="Workspace not found.")


def _validate_terminal_provider(request: TerminalSessionCreateRequest) -> None:
    capability = _find_terminal_provider_capability(request.agent_id, request.provider_id)
    if capability is None:
        raise HTTPException(status_code=404, detail="Provider not found.")
    if not capability.terminal.supported:
        raise HTTPException(status_code=400, detail="Provider does not expose terminal capability.")
    # terminal_supported=True alone is not enough: a provider can be marked
    # terminal-capable in agent_registry.py before a real Runtime adapter is
    # registered for it (e.g. mimo-code/mimo-browser-login today). Without
    # this check, session creation would succeed and only fail later, less
    # gracefully, inside start() with an unhandled UnsupportedAgentExecutionError.
    if not capability.terminal.start_supported:
        raise HTTPException(status_code=400, detail="Provider has no registered Runtime adapter.")


async def _validate_terminal_provider_is_authenticated(agent_id: str, provider_id: str) -> None:
    """Agent Connections Foundation Phase 1 (consolidation/hardening):
    Console session creation must be gated by the same computed provider
    status GET /api/agents and Chat selectability already use
    (agent_status.resolve_agent_status()) — not by
    terminal_runtime.build_terminal_capabilities() alone, which only
    reflects terminal_supported/adapter-registration and never checked
    authentication at all. Before this, a provider marked
    terminal_supported with a registered adapter could start a Console
    session even when not authenticated (e.g. Mimo without live
    credentials) — this closes exactly that gap, using the same
    AgentStatus/AgentProviderStatus computation as everywhere else, not a
    new or third source of truth.

    The diagnostic fixture (DIAGNOSTIC_AGENT_ID) is not a real registry
    agent and has no authentication concept — exempt, matching how
    terminal_runtime.py already treats it as a hardcoded special case.
    Unknown agent/provider ids are left to _validate_terminal_provider
    above, which already raises 404 for those; this function only adds the
    authentication gate on top of an already-known-valid provider.
    """
    if agent_id == DIAGNOSTIC_AGENT_ID:
        return
    agent = get_agent(agent_id)
    if agent is None:
        return
    status = await resolve_agent_status(agent)
    provider_status = next((provider for provider in status.providers if provider.provider_id == provider_id), None)
    if provider_status is None:
        return
    if not provider_status.authenticated:
        raise HTTPException(status_code=400, detail="Provider is not authenticated.")


def _find_terminal_provider_capability(agent_id: str, provider_id: str) -> TerminalProviderCapability | None:
    for capability in build_terminal_capabilities().providers:
        if capability.agent_id == agent_id and capability.provider_id == provider_id:
            return capability
    return None


def _find_project(projects: list[Project], project_id: str) -> Project | None:
    return next((project for project in projects if project.id == project_id), None)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _cpu_basis_points(
    previous: ProcessGroupSnapshot | None,
    current: ProcessGroupSnapshot,
    cpu_count: int | None,
) -> int | None:
    if previous is None or cpu_count is None:
        return None
    elapsed = current.sampled_at - previous.sampled_at
    if elapsed <= 0:
        return None
    delta = 0
    for identity, ticks in current.cpu_ticks_by_member.items():
        prior = previous.cpu_ticks_by_member.get(identity)
        if prior is None or ticks < prior:
            continue
        delta += ticks - prior
    clock_ticks = os.sysconf("SC_CLK_TCK")
    value = int(delta / clock_ticks / elapsed * 10000)
    if value < 0 or value > cpu_count * 10000:
        return None
    return value


def _empty_termination_result(exit_code: int | None = None) -> TerminationResult:
    return TerminationResult(
        launcher_exit_code=exit_code,
        sigterm_sent=False,
        group_was_absent=True,
        sigkill_attempted=False,
        final_group_alive=False,
        cleanup_confirmed=True,
        error_category=None,
    )


def _termination_diagnostic_payload(result: TerminationResult) -> dict[str, object]:
    return {
        "launcher_exit_code": result.launcher_exit_code,
        "sigterm_sent": result.sigterm_sent,
        "group_was_absent": result.group_was_absent,
        "sigkill_attempted": result.sigkill_attempted,
        "final_group_alive": result.final_group_alive,
        "cleanup_confirmed": result.cleanup_confirmed,
        "error_category": result.error_category,
    }
