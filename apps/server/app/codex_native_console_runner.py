"""Codex `native_console` execution path: one governed provider invocation of
a Chat Run through a per-Run confined `codex app-server` plus an optional,
passive, PTY-hosted remote TUI (docs/decisions/chat-console-unified-governed-
execution-adr.md SS13, SS16, SS20).

Roles of the two Codex processes (nothing else exists for the Run):

* the `app-server` is the ONLY executor. The backend is its structured client:
  it starts the thread (`thread/start` / `thread/resume`), starts the single
  turn (`turn/start`, with explicit approval + sandbox policy), observes the
  structured `item/completed` `agentMessage` events and the authoritative
  `turn/completed`, verifies the result against the rollout-backed history and
  only then reports success;
* the remote TUI is a VIEW (Chat Console, class P): it is started lazily when
  the first observer is present and the turn has started, its PTY bytes feed
  the Run's `ConsoleStream`, and NOTHING is ever written to its PTY -- no
  operator, observer or backend input. It is not the result source and not an
  execution authority; a turn it might start is detected by `TurnTracker` and
  fails the Run closed (ADR SS13 item 2/5, SS16).

One invocation = one app-server process group = one turn (process per
invocation, PEO ADR SS5.14). Cancellation, timeout and process lifetime are
backend authorities; every exit path terminates both process groups (identity-
checked, SIGTERM then SIGKILL) and releases the capability token.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import shutil
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from .chat_console_stream import ConsoleStream, strip_terminal_control
from .codex_app_server_protocol import (
    CAPABILITY_TOKEN_ENV,
    NATIVE_SIS_THREAD_CONFIG,
    REASON_PERSISTENCE,
    REASON_TURN_FAILED,
    REASON_TURN_INTERRUPTED,
    CodexAppServerClient,
    CodexProtocolError,
    Notification,
    TurnOutcome,
    TurnTracker,
    token_sha256,
)
from .codex_artifact_producer import (
    augment_prompt as augment_prompt_with_staging,
    cleanup_staging_directory,
    collect_declared_artifacts,
    create_staging_directory,
    dynamic_staging_block,
)
from .codex_native_console_gate import native_sis_thread_params_problem
from .codex_outcome_declaration import augment_prompt as augment_prompt_with_outcome
from .codex_runner import (
    NATIVE_SESSION_PROVIDER,
    CodexContinuationRequest,
    CodexModelSelection,
    CodexRunResult,
    CodexRunner,
    GitSnapshot,
    InvocationRecorder,
    ProducedArtifact,
    _build_result,
    _capture_git_snapshot,
    _resolve_execution_mode,
)
from .product_run_confinement import (
    CODEX_NATIVE_FORM_APP_SERVER,
    CODEX_NATIVE_FORM_REMOTE_TUI,
    ProductRunConfinementError,
    confine_provider_launch,
)
from .pty_process import (
    PtyProcessHandle,
    is_process_alive,
    resize_pty_process,
    start_pty_process,
    terminate_pty_process,
)
from .reconciled_turn_text import build_reconciled_turn_text, describe_declarations_only
from .role_execution import GovernanceSnapshot, apply_governance_framing, frame_user_task
from .stable_instruction_set import StableInstructionSet
from .tool_invocation_catalog import augment_prompt as augment_prompt_with_tool_catalog
from .tool_invocation_declaration import augment_prompt as augment_prompt_with_tool_invocation
from .workspace_artifact_catalog import (
    augment_prompt as augment_prompt_with_artifact_catalog,
    dynamic_catalog_block,
)
from .workspace_memory_catalog import (
    augment_prompt as augment_prompt_with_memory_catalog,
    dynamic_catalog_block as dynamic_memory_block,
)

logger = logging.getLogger("ai_platform.codex_native_console_runner")

# Fixed at launch; the browser viewport never resizes it (ADR SS10.3).
PTY_ROWS = 36
PTY_COLS = 140
RAW_TAIL_MAX_BYTES = 96 * 1024
STARTUP_TIMEOUT_SECONDS = 30.0
STARTUP_ATTEMPTS = 3
REQUEST_TIMEOUT_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 0.25
TUI_POLL_INTERVAL_SECONDS = 0.25
# Bounded rollout-backed durability verification of the finished turn.
PERSISTENCE_WINDOW_SECONDS = 10.0
PERSISTENCE_POLL_INTERVAL_SECONDS = 0.25
INTERRUPT_WAIT_SECONDS = 3.0

_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)


class _RawTail:
    """Thread-safe bounded tail of PTY bytes (drain thread writes)."""

    def __init__(self, limit: int = RAW_TAIL_MAX_BYTES, *, secrets_to_redact: tuple[str, ...] = ()) -> None:
        self._limit = limit
        self._data = bytearray()
        self._lock = threading.Lock()
        self._secrets = tuple(secret for secret in secrets_to_redact if secret)

    def extend(self, chunk: bytes) -> None:
        with self._lock:
            self._data.extend(chunk)
            if len(self._data) > self._limit:
                del self._data[: len(self._data) - self._limit]

    def text(self) -> str:
        with self._lock:
            raw = bytes(self._data)
        text = strip_terminal_control(raw.decode("utf-8", errors="replace")).strip()
        for secret in self._secrets:
            text = text.replace(secret, "<redacted>")
        return _BEARER_RE.sub("Bearer <redacted>", text)


def _console_call(function, *args, **kwargs) -> bool:
    """Chat Console is a VIEW (ADR SS7, SS20.5): presentation errors never
    fail an otherwise healthy governed execution."""
    try:
        function(*args, **kwargs)
        return True
    except Exception:
        logger.exception("Chat Console presentation error ignored (the Run is unaffected)")
        return False


def reserve_loopback_port() -> int:
    """A currently free loopback TCP port. The window between release and the
    server's bind is closed by the caller verifying the peer's identity
    (`initialize.codexHome`) and retrying on an early server exit."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@dataclass
class _Resources:
    server: PtyProcessHandle | None = None
    tui: PtyProcessHandle | None = None
    client: CodexAppServerClient | None = None
    watcher: asyncio.Task | None = None
    # (thread id, turn id) of the backend-started turn, for a bounded interrupt.
    turn_target: tuple[str, str] | None = None


@dataclass
class _Failure:
    """A fail-closed outcome decided inside the invocation."""

    error: str
    termination: str
    timed_out: bool = False
    thread_id: str | None = None
    # SIS ADR SS19.3/SS5.8: the stable instructions could not be delivered; the
    # result then carries `instruction_delivery_error` (a dedicated failure reason).
    delivery: bool = False


class CodexNativeConsoleRunner(CodexRunner):
    """Coexists with (and reuses only result-shape helpers of) the headless
    `CodexRunner`, which stays untouched as the fallback."""

    def __init__(
        self,
        *,
        pty_rows: int = PTY_ROWS,
        pty_cols: int = PTY_COLS,
        startup_timeout_seconds: float = STARTUP_TIMEOUT_SECONDS,
        request_timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        persistence_window_seconds: float = PERSISTENCE_WINDOW_SECONDS,
        persistence_poll_interval_seconds: float = PERSISTENCE_POLL_INTERVAL_SECONDS,
        tui_poll_interval_seconds: float = TUI_POLL_INTERVAL_SECONDS,
        port_allocator: Callable[[], int] = reserve_loopback_port,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self._pty_rows = pty_rows
        self._pty_cols = pty_cols
        self._startup_timeout = startup_timeout_seconds
        self._request_timeout = request_timeout_seconds
        self._persistence_window = persistence_window_seconds
        self._persistence_poll = persistence_poll_interval_seconds
        self._tui_poll = tui_poll_interval_seconds
        self._port_allocator = port_allocator
        self._clock = clock

    # ------------------------------------------------------------------ entry
    async def run_prompt_async(  # type: ignore[override]
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str] | None = None,
        execution_mode: str = "Auto",
        continuation: CodexContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: CodexModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        stable_instructions: StableInstructionSet | None = None,
        console: ConsoleStream | None = None,
        turn_kind: str = "turn",
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")
        if image_paths:
            # The capability gate routes attachment Runs to headless before the
            # Run starts; reaching here is a routing defect, never a silent drop.
            return CodexRunResult(
                reply="", error="Failed to start Codex: image attachments are not supported on native_console."
            )
        try:
            staging = create_staging_directory(cwd)
        except OSError:
            logger.exception("Codex artifact staging creation failed")
            return CodexRunResult(reply="", error="Failed to create Codex artifact staging directory.")
        try:
            return await self._run_native(
                cwd=cwd,
                prompt=prompt,
                staging=staging,
                execution_mode=execution_mode,
                continuation=continuation,
                governance=governance,
                model_selection=model_selection,
                record_invocation=record_invocation,
                stable_instructions=stable_instructions,
                console=console,
                turn_kind=turn_kind,
            )
        finally:
            cleanup_staging_directory(staging)

    # ----------------------------------------------------------------- native
    async def _run_native(
        self,
        *,
        cwd: Path,
        prompt: str,
        staging,
        execution_mode: str,
        continuation: CodexContinuationRequest | None,
        governance: GovernanceSnapshot | None,
        model_selection: CodexModelSelection | None,
        record_invocation: InvocationRecorder | None,
        stable_instructions: StableInstructionSet | None,
        console: ConsoleStream | None,
        turn_kind: str,
    ) -> CodexRunResult:
        command_name = await self._resolve_command()
        executable = shutil.which(command_name) if command_name else None
        if executable is None:
            return CodexRunResult(reply="", error=f"Codex command not found: {self._command}")

        git_before = await _capture_git_snapshot(cwd)
        mode_resolution = _resolve_execution_mode(execution_mode)
        started_at = datetime.now(timezone.utc)
        invoked_effort: str | None = None
        if model_selection is not None and model_selection.model is not None:
            invoked_model: str | None = model_selection.model
            invoked_effort = model_selection.reasoning_effort
        elif mode_resolution.model_flag_applied and mode_resolution.model:
            invoked_model = mode_resolution.model
        else:
            invoked_model = None

        if stable_instructions is not None:
            # SIS ADR SS19.3 (I4/I2): `native_system` -- every stable block is in
            # the Stable Instruction Set delivered as the thread's
            # `developerInstructions` and is NOT repeated here. The turn input is
            # only the dynamic content: the operator message / Tool Result / PEO
            # result / epilogue request (`prompt`), this invocation's staging
            # path, the current Artifact list and the Memory block, under the
            # preserved [User Task] separator for a governed Run.
            delivery_problem = await _native_delivery_problem(stable_instructions, executable)
            if delivery_problem is not None:
                return CodexRunResult(reply="", error=delivery_problem, instruction_delivery_error=delivery_problem)
            prompt_text = frame_user_task(
                f"{prompt}\n\n{dynamic_staging_block(staging.path)}\n\n"
                f"{dynamic_catalog_block(str(cwd))}\n\n{dynamic_memory_block(str(cwd))}",
                governance,
            ).replace("\x00", "�")
        else:
            # `conversation_legacy`: the governed prompt is built exactly like the
            # headless runner's and travels as JSON (no argv limit applies to
            # `turn/start`).
            prompt_text = apply_governance_framing(
                augment_prompt_with_outcome(
                    augment_prompt_with_memory_catalog(
                        augment_prompt_with_artifact_catalog(
                            augment_prompt_with_tool_catalog(
                                augment_prompt_with_tool_invocation(augment_prompt_with_staging(prompt, staging.path))
                            ),
                            workspace_path=str(cwd),
                        ),
                        workspace_path=str(cwd),
                    )
                ),
                governance,
            ).replace("\x00", "�")

        token = secrets.token_hex(32)
        resources = _Resources()
        server_tail = _RawTail(secrets_to_redact=(token,))
        console_tail = _RawTail(secrets_to_redact=(token,))
        segment_open = False
        failure_extra = dict(invoked_model=invoked_model, invoked_reasoning_effort=invoked_effort)

        def finish(
            *,
            reply: str = "",
            error: str | None = None,
            termination: str,
            timed_out: bool = False,
            thread_id: str | None = None,
            exit_code: int | None = None,
            instruction_delivery_error: str | None = None,
            **extra,
        ) -> CodexRunResult:
            completed_at = datetime.now(timezone.utc)
            result = _build_result(
                reply=reply,
                error=error,
                exit_code=exit_code,
                stdout=console_tail.text(),
                stderr=server_tail.text(),
                executor_started_at=started_at,
                executor_completed_at=completed_at,
                timeout_seconds=self._timeout_seconds,
                timed_out=timed_out,
                git_before=git_before,
                git_after=git_after_holder[0] if git_after_holder else git_before,
                mode_resolution=mode_resolution,
                native_session_id=thread_id,
                native_session_provider=NATIVE_SESSION_PROVIDER if thread_id else None,
                **{**failure_extra, **extra},
            )
            return replace(
                result, provider_termination=termination, instruction_delivery_error=instruction_delivery_error
            )

        git_after_holder: list[GitSnapshot] = []

        try:
            if console is not None:
                segment_open = _console_call(
                    console.begin_segment,
                    turn_kind,
                    redraw_callback=lambda: (
                        resize_pty_process(resources.tui, rows=self._pty_rows, cols=self._pty_cols)
                        if resources.tui is not None
                        else None
                    ),
                )
            try:
                outcome_or_failure = await asyncio.wait_for(
                    self._drive(
                        cwd=cwd,
                        executable=executable,
                        token=token,
                        prompt_text=prompt_text,
                        continuation=continuation,
                        stable_instructions=stable_instructions,
                        invoked_model=invoked_model,
                        invoked_effort=invoked_effort,
                        record_invocation=record_invocation,
                        console=console,
                        resources=resources,
                        server_tail=server_tail,
                        console_tail=console_tail,
                    ),
                    timeout=self._timeout_seconds,
                )
            except asyncio.TimeoutError:
                await self._interrupt_best_effort(resources)
                await self._terminate(resources)
                git_after_holder.append(await _capture_git_snapshot(cwd))
                return finish(
                    error=f"Codex timed out after {self._timeout_seconds} seconds.",
                    termination="backend_timeout",
                    timed_out=True,
                )
            # The processes must be gone BEFORE finalization reads the workspace
            # and the staging directory: the provider has no concurrent writer.
            provider_exit = _provider_exit_code(resources.server)
            await self._terminate(resources)
            git_after_holder.append(await _capture_git_snapshot(cwd))
            if isinstance(outcome_or_failure, _Failure):
                failure = outcome_or_failure
                return finish(
                    error=failure.error,
                    termination=failure.termination if provider_exit is None else "provider_exit",
                    timed_out=failure.timed_out,
                    thread_id=failure.thread_id,
                    exit_code=provider_exit,
                    instruction_delivery_error=failure.error if failure.delivery else None,
                )
            thread_id, outcome = outcome_or_failure
            return self._result_from_outcome(
                outcome,
                thread_id=thread_id,
                staging=staging,
                finish=finish,
                termination="provider_exit_after_completion" if provider_exit is not None else "backend_after_completion",
                exit_code=provider_exit,
            )
        except asyncio.CancelledError:
            # Cancellation authority is the backend's: stop the turn if possible,
            # then clean up every resource of this invocation and propagate.
            await asyncio.shield(self._interrupt_best_effort(resources))
            await asyncio.shield(self._terminate(resources))
            raise
        finally:
            await asyncio.shield(self._terminate(resources))
            if console is not None and segment_open:
                _console_call(console.end_segment, "invocation_ended")

    # ------------------------------------------------------------ the drive
    async def _drive(
        self,
        *,
        cwd: Path,
        executable: str,
        token: str,
        prompt_text: str,
        continuation: CodexContinuationRequest | None,
        stable_instructions: StableInstructionSet | None,
        invoked_model: str | None,
        invoked_effort: str | None,
        record_invocation: InvocationRecorder | None,
        console: ConsoleStream | None,
        resources: _Resources,
        server_tail: _RawTail,
        console_tail: _RawTail,
    ) -> "tuple[str, TurnOutcome] | _Failure":
        """Everything between 'nothing exists' and 'the turn is verified'.
        Returns the verified outcome or a fail-closed `_Failure`."""
        failure_thread: list[str] = []

        def fail(error: str, termination: str = "backend_after_failure") -> _Failure:
            return _Failure(error=error, termination=termination, thread_id=failure_thread[0] if failure_thread else None)

        # -- 1. the per-Run app-server (exact launch grammar, confined) --------
        tracker_holder: list[TurnTracker] = []

        def on_notification(note: Notification) -> None:
            if tracker_holder:
                tracker_holder[0].feed(note)
            else:
                pre_tracker_notifications.append(note)

        pre_tracker_notifications: list[Notification] = []
        client: CodexAppServerClient | None = None
        launch = None
        for attempt in range(1, STARTUP_ATTEMPTS + 1):
            port = self._port_allocator()
            url = f"ws://127.0.0.1:{port}"
            command = [
                executable,
                "app-server",
                "--listen",
                url,
                "--ws-auth",
                "capability-token",
                "--ws-token-sha256",
                token_sha256(token),
            ]
            try:
                launch = confine_provider_launch(
                    command, workspace_path=cwd, provider="codex", codex_native_form=CODEX_NATIVE_FORM_APP_SERVER
                )
            except (OSError, ProductRunConfinementError) as exc:
                return fail(f"Failed to start Codex: {exc}")
            if attempt == 1 and record_invocation is not None:
                # The process-launch attempt boundary (Level 2 evidence): the exact
                # invocation is final; a failure here means no process exists.
                await record_invocation(invoked_model, invoked_effort)
            env = dict(launch.env)
            env.setdefault("TERM", "xterm-256color")
            try:
                resources.server = start_pty_process(
                    list(launch.argv),
                    cwd=launch.cwd,
                    on_output=server_tail.extend,
                    rows=self._pty_rows,
                    cols=self._pty_cols,
                    env=env,
                )
            except OSError as exc:
                return fail(f"Failed to start Codex: {exc}")
            client = CodexAppServerClient(
                url, token, on_notification=on_notification, request_timeout_seconds=self._request_timeout
            )
            resources.client = client
            try:
                await self._connect(client, resources.server)
                break
            except CodexProtocolError as error:
                early_exit = not is_process_alive(resources.server)
                await self._terminate(resources)
                if attempt < STARTUP_ATTEMPTS and early_exit:
                    logger.warning("Codex app-server exited during startup (attempt %d); retrying on a new port", attempt)
                    client = None
                    continue
                tail = server_tail.text()[-400:].strip()
                return fail(
                    f"Failed to start Codex: the app-server did not become ready ({error.detail})"
                    + (f"\n{tail}" if tail else "")
                )
        assert client is not None and launch is not None and resources.server is not None

        cwd_text = launch.cwd
        # -- 2. initialize; the peer must be OUR app-server -------------------------
        try:
            init = await client.request(
                "initialize",
                {
                    "clientInfo": {"name": "craftcore-backend", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            expected_home = (launch.env or {}).get("CODEX_HOME")
            if not isinstance(init, dict) or not expected_home or init.get("codexHome") != expected_home:
                return fail(
                    "Codex app-server identity check failed: initialize.codexHome does not match the Run's "
                    "private CODEX_HOME; the connection was refused (fail closed)."
                )
            # -- 3. thread: fresh or provider-backed resume -------------------------
            # SIS ADR SS19.3 (I3): in `native_system` the SAME complete
            # developer instructions (and the thread config that disables the
            # provider's project-doc loading) go to EVERY thread/start AND
            # thread/resume. The bytes are re-verified here, immediately before
            # sending; the provider silently ignores a changed value on resume,
            # so the host-side identity check (main.py) is the guard.
            sis_kwargs: dict = {}
            if stable_instructions is not None:
                bytes_problem = _sis_bytes_problem(stable_instructions)
                if bytes_problem is not None:
                    return _Failure(
                        error=bytes_problem, termination="backend_after_failure", delivery=True
                    )
                sis_kwargs = {
                    "developer_instructions": stable_instructions.text,
                    "config": NATIVE_SIS_THREAD_CONFIG,
                }
            if continuation is not None:
                info = await client.thread_resume(
                    thread_id=continuation.native_session_id, cwd=cwd_text, model=invoked_model, **sis_kwargs
                )
            else:
                info = await client.thread_start(cwd=cwd_text, model=invoked_model, **sis_kwargs)
        except CodexProtocolError as error:
            return fail(_protocol_failure_text(error, "Codex thread could not be established"))
        failure_thread.append(info.thread_id)
        if stable_instructions is not None:
            project_doc = _project_doc_source(info.instruction_sources, Path(cwd_text))
            if project_doc is not None:
                # I2: the platform AGENTS.md must arrive only inside the SIS --
                # never also (or truncated) through the provider's project-doc.
                failure = fail(
                    "the provider loaded a project instruction file "
                    f"({project_doc}) although project-doc loading was disabled for this native thread"
                )
                return replace(failure, delivery=True)

        tracker = TurnTracker(info.thread_id)
        tracker_holder.append(tracker)
        tracker.arm()
        for note in pre_tracker_notifications:
            tracker.feed(note)

        # -- 4. the single backend-owned turn -------------------------------------
        tracker.begin_turn_request()
        try:
            turn_id = await client.turn_start(
                thread_id=info.thread_id, text=prompt_text, cwd=cwd_text, model=invoked_model, effort=invoked_effort
            )
        except CodexProtocolError as error:
            return fail(_protocol_failure_text(error, "Codex turn could not be started"))
        tracker.adopt_turn(turn_id)
        resources.turn_target = (info.thread_id, turn_id)

        if console is not None:
            resources.watcher = asyncio.ensure_future(
                self._tui_watcher(
                    resources=resources,
                    tracker=tracker,
                    console=console,
                    launch_env=dict(launch.env),
                    cwd=cwd,
                    url=url,
                    thread_id=info.thread_id,
                    token=token,
                    console_tail=console_tail,
                    executable=executable,
                )
            )

        # -- 5. the authoritative completion ---------------------------------------
        try:
            outcome = await self._await_outcome(tracker, client, resources.server)
        except CodexProtocolError as error:
            if error.is_governance_violation:
                logger.error(
                    "Codex native_console governance violation thread_id=%s reason=%s detail=%s",
                    info.thread_id,
                    error.reason,
                    error.detail,
                )
                return fail(
                    f"Codex native console governance violation ({error.reason}): {error.detail}. "
                    "The Run was stopped and the native session is not trusted."
                )
            return fail(_protocol_failure_text(error, "Codex native console failed"))
        if client.rejected_requests:
            logger.warning(
                "Codex native_console rejected %d server request(s) thread_id=%s methods=%s",
                len(client.rejected_requests),
                info.thread_id,
                sorted(set(client.rejected_requests)),
            )
        if outcome.status == "failed":
            return fail(
                f"Codex turn failed ({REASON_TURN_FAILED}): {outcome.error_message or 'no error detail was reported'}"
            )
        if outcome.status == "interrupted":
            return fail(
                f"Codex turn was interrupted ({REASON_TURN_INTERRUPTED}): "
                f"{outcome.error_message or 'the turn did not complete'}"
            )

        # -- 6. bounded, fail-closed durability verification ------------------------
        # ALWAYS (ADR SS13.3), including a completed turn without any agentMessage:
        # the exact turn must be present and `completed` in the provider history.
        try:
            await self._verify_persisted(client, resources.server, info.thread_id, outcome)
        except CodexProtocolError as error:
            return fail(_protocol_failure_text(error, "Codex result could not be verified as persisted"))
        return info.thread_id, outcome

    async def _connect(self, client: CodexAppServerClient, server: PtyProcessHandle) -> None:
        """Connect with retries, giving up early when the server process died."""
        deadline = self._clock() + self._startup_timeout
        last: CodexProtocolError | None = None
        while self._clock() < deadline:
            if not is_process_alive(server):
                raise CodexProtocolError("connection_closed", "the app-server process exited before it accepted a connection")
            try:
                await client.connect(timeout_seconds=0.5, retry_interval_seconds=0.1)
                return
            except CodexProtocolError as error:
                last = error
        raise last or CodexProtocolError("connection_closed", "startup timed out")

    async def _await_outcome(
        self, tracker: TurnTracker, client: CodexAppServerClient, server: PtyProcessHandle
    ) -> TurnOutcome:
        """First of: the authoritative `turn/completed`, a governance/protocol
        violation, the connection closing, or the server process ending."""
        outcome_task = asyncio.ensure_future(tracker.wait())
        closed_task = asyncio.ensure_future(client.closed.wait())
        try:
            while True:
                done, _ = await asyncio.wait({outcome_task, closed_task}, timeout=POLL_INTERVAL_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                if outcome_task in done:
                    return outcome_task.result()
                if tracker.failure is not None:
                    raise tracker.failure
                if closed_task in done or not is_process_alive(server):
                    # Drain: a completion that raced the close is still authoritative.
                    await asyncio.sleep(0)
                    if outcome_task.done():
                        return outcome_task.result()
                    if tracker.failure is not None:
                        raise tracker.failure
                    raise client.protocol_error or CodexProtocolError(
                        "connection_closed", "the app-server ended before the turn completed"
                    )
        finally:
            for task in (outcome_task, closed_task):
                if not task.done():
                    task.cancel()
            for task in (outcome_task, closed_task):
                try:
                    await task
                except (asyncio.CancelledError, CodexProtocolError):
                    pass

    async def _verify_persisted(
        self, client: CodexAppServerClient, server: PtyProcessHandle, thread_id: str, outcome: TurnOutcome
    ) -> None:
        """The streamed result must equal the rollout-backed history of the
        turn (status `completed`, same `agentMessage` ids and texts, same order --
        an empty list included) within a bounded window; otherwise the Run is NOT a verified success."""
        deadline = self._clock() + self._persistence_window
        last_detail = "no read attempt succeeded"
        while True:
            if not is_process_alive(server):
                raise CodexProtocolError(REASON_PERSISTENCE, "the app-server ended before the result was verified")
            try:
                status, persisted = await client.read_turn_messages(thread_id=thread_id, turn_id=outcome.turn_id)
                if status == "completed" and persisted == outcome.messages:
                    return
                last_detail = f"persisted status={status!r}, {len(persisted)} message(s) vs {len(outcome.messages)} streamed"
            except CodexProtocolError as error:
                if error.reason in ("connection_closed", "unexpected_response"):
                    raise
                last_detail = error.detail
            if self._clock() >= deadline:
                raise CodexProtocolError(REASON_PERSISTENCE, f"the turn result was not found persisted ({last_detail})")
            await asyncio.sleep(self._persistence_poll)

    # ------------------------------------------------------------------ TUI
    async def _tui_watcher(
        self,
        *,
        resources: _Resources,
        tracker: TurnTracker,
        console: ConsoleStream,
        launch_env: dict[str, str],
        cwd: Path,
        url: str,
        thread_id: str,
        token: str,
        console_tail: _RawTail,
        executable: str,
    ) -> None:
        """Lazy passive TUI (ADR SS13 item 4): started when the first observer is
        present and the turn has started (a thread without turns cannot be
        attached). Presentation only: every failure here is logged and ignored.
        NOTHING is ever written to the PTY."""
        try:
            while True:
                if tracker.counters.get("turn/started") and console.observer_count > 0:
                    break
                if tracker.failure is not None or resources.server is None:
                    return
                await asyncio.sleep(self._tui_poll)
            command = [
                executable,
                "--remote",
                url,
                "--remote-auth-token-env",
                CAPABILITY_TOKEN_ENV,
                "resume",
                thread_id,
            ]
            launch = confine_provider_launch(
                command, workspace_path=cwd, provider="codex", codex_native_form=CODEX_NATIVE_FORM_REMOTE_TUI
            )
            env = dict(launch.env)
            env.setdefault("TERM", "xterm-256color")
            env[CAPABILITY_TOKEN_ENV] = token

            def on_output(chunk: bytes) -> None:
                console_tail.extend(chunk)
                _console_call(console.publish, chunk)

            resources.tui = start_pty_process(
                list(launch.argv),
                cwd=launch.cwd,
                on_output=on_output,
                rows=self._pty_rows,
                cols=self._pty_cols,
                env=env,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- the console never fails the Run
            logger.exception("Codex native_console TUI could not be started; the Run is unaffected")

    # --------------------------------------------------------------- cleanup
    async def _interrupt_best_effort(self, resources: _Resources) -> None:
        """Ask the app-server to stop the active turn (bounded) so the rollout
        is closed cleanly; the process groups are terminated right after."""
        client = resources.client
        if client is None or client.closed.is_set():
            return
        target = resources.turn_target
        if target is None:
            return  # no backend-started turn: nothing to stop
        try:
            await asyncio.wait_for(
                client.turn_interrupt(thread_id=target[0], turn_id=target[1]), timeout=INTERRUPT_WAIT_SECONDS
            )
        except Exception:  # noqa: BLE001
            logger.debug("Codex turn/interrupt was not acknowledged", exc_info=True)

    async def _terminate(self, resources: _Resources) -> None:
        """Idempotent cleanup of every invocation resource: watcher, TUI process
        group, client connection and the app-server process group."""
        watcher, resources.watcher = resources.watcher, None
        if watcher is not None and not watcher.done():
            watcher.cancel()
            try:
                await watcher
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        for name in ("tui", "client", "server"):
            if name == "client":
                client, resources.client = resources.client, None
                if client is not None:
                    await client.close()
                continue
            handle = getattr(resources, name)
            setattr(resources, name, None)
            if handle is not None:
                try:
                    await asyncio.to_thread(terminate_pty_process, handle)
                except Exception:  # noqa: BLE001
                    logger.exception("Codex native_console %s process termination failed", name)

    # ----------------------------------------------------------------- result
    def _result_from_outcome(
        self,
        outcome: TurnOutcome,
        *,
        thread_id: str,
        staging,
        finish,
        termination: str,
        exit_code: int | None,
    ) -> CodexRunResult:
        reconciled = build_reconciled_turn_text([message.text for message in outcome.messages])
        try:
            collected = collect_declared_artifacts(staging, reconciled.produced_artifact_declarations)
        except Exception:
            logger.exception("Codex artifact staging processing failed")
            collected = []
        produced = [
            ProducedArtifact(filename=item.filename, mime_type=item.mime_type, content=item.content)
            for item in collected
        ]
        if reconciled.status == "truly_empty":
            reply_text = "Codex completed without a response."
        elif reconciled.status == "declarations_only":
            reply_text = describe_declarations_only("Codex", reconciled, [item.filename for item in collected])
        else:
            reply_text = reconciled.text
        return finish(
            reply=reply_text,
            termination=termination,
            thread_id=thread_id,
            exit_code=exit_code,
            produced_artifacts=produced,
            outcome=reconciled.outcome,
            outcome_summary=reconciled.outcome_summary,
            tool_invocations=reconciled.tool_invocation_declarations,
            reconciled_text_status=reconciled.status,
        )


def _sis_bytes_problem(stable_instructions: StableInstructionSet) -> str | None:
    """ADR SS5.8 step 4 / SS19.3: the bytes about to be sent as
    `developerInstructions` must be exactly the ones the established identity
    hashes."""
    try:
        encoded = stable_instructions.text.encode("utf-8")
    except UnicodeEncodeError:
        return "the stable instructions are not valid UTF-8 text"
    if encoded != stable_instructions.data:
        return "the stable instruction text does not match the rendered instruction bytes"
    if hashlib.sha256(encoded).hexdigest() != stable_instructions.identity.stable_instruction_set_hash:
        return "the stable instruction bytes no longer match the established instruction hash"
    return None


async def _native_delivery_problem(stable_instructions: StableInstructionSet, executable: str) -> str | None:
    """Pre-provider checks (ADR SS5.8 steps 2/4/5, SS19.3): the bytes verify and
    the installed Codex protocol carries the fields this channel needs."""
    problem = _sis_bytes_problem(stable_instructions)
    if problem is not None:
        return problem
    return await asyncio.to_thread(native_sis_thread_params_problem, executable)


_PROJECT_DOC_NAMES = frozenset({"AGENTS.md", "AGENTS.override.md"})


def _project_doc_source(sources: tuple[str, ...] | None, cwd: Path) -> str | None:
    """A reported instruction source that is a project-doc file inside the
    Workspace tree. `None` sources (field not reported) cannot be checked here --
    the config alone is then the guard (Gate G6 verifies it live)."""
    for source in sources or ():
        path = Path(source)
        if path.name not in _PROJECT_DOC_NAMES:
            continue
        try:
            path.resolve().relative_to(cwd.resolve())
        except (ValueError, OSError):
            continue
        return source
    return None


def _provider_exit_code(handle: PtyProcessHandle | None) -> int | None:
    """The app-server's own exit code, or None while it is still running (the
    backend, not the provider, then ends it)."""
    if handle is None:
        return None
    if is_process_alive(handle):
        return None
    return handle.process.poll()


def _protocol_failure_text(error: CodexProtocolError, prefix: str) -> str:
    return f"{prefix} ({error.reason}): {error.detail}"
