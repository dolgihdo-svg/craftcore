"""Claude Code `native_console` execution path: one governed provider
invocation of a Chat Run under a real interactive PTY (docs/decisions/
chat-console-unified-governed-execution-adr.md SS7, SS12).

The SAME Claude process is simultaneously:

* the operator-visible native TUI -- its PTY bytes feed the Run's
  `ConsoleStream` (class P, presentation only, never canonical), and
* the source of the structured hook events the backend reconstructs the
  complete ordered logical assistant turn from (class H evidence, delivered to
  a backend-owned per-invocation unix socket).

No second provider process exists for display, nothing a console observer does
can reach the PTY, and the final result is reconstructed from structured
events -- never from the screen and never from `Stop.last_assistant_message`
alone. The reconstructed turn is handed to the existing Reconciled Turn Text /
RCC / finalizer pipeline through the same `CodexRunResult` shape the headless
runner returns.

One invocation = one process = one turn ("process per invocation", PEO ADR
SS5.14). Revision 2.6 (ADR SS12a) lifecycle: completion barrier -> bounded wait
for the CURRENT turn's final assistant record to be persisted in the provider
JSONL (provider alive, nothing sent to it) -> only after VERIFIED the single
constant `/exit` line -> bounded shutdown wait -> forced termination only if
needed -> finalization. Failure, cancellation and deadline never send `/exit`
and never produce a successful result. Cancellation, timeout and process
lifetime are backend authorities (ADR SS16.2, SS20); provider events cannot
extend or cancel them.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .chat_console_stream import ConsoleStream, strip_terminal_control
from .claude_artifact_producer import (
    cleanup_staging_directory,
    collect_declared_artifacts,
    create_staging_directory,
    dynamic_staging_block,
)
from .claude_native_events import (
    PERSISTENCE_POLL_INTERVAL_SECONDS,
    PERSISTENCE_WINDOW_SECONDS,
    TAIL_COMPLETE,
    ClaudeTurn,
    ClaudeTurnReceiver,
    PersistenceFailure,
    PersistenceReport,
    TranscriptBaseline,
    TurnAssessment,
    TurnFailure,
    assess_turn_persistence,
    await_final_record,
    capture_transcript_baseline,
)
from .claude_native_launch import (
    NativeLaunchError,
    NativeInvocationDir,
    create_invocation_dir,
    max_single_argument_bytes,
    positional_prompt_budget,
    open_claude_projects_root,
    write_trust_state_file,
)
from .claude_runner import (
    CLAUDE_EXECUTABLE,
    NATIVE_SESSION_PROVIDER,
    ClaudeContinuationRequest,
    ClaudeModelSelection,
    ClaudeRunner,
    _native_delivery_problem,
)
from .codex_runner import CodexRunResult, InvocationRecorder, ProducedArtifact
from .product_run_confinement import (
    ProductRunConfinementError,
    build_confinement_for_workspace,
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
from .role_execution import GovernanceSnapshot, frame_user_task
from .stable_instruction_set import (
    InstructionDeliveryUnavailable,
    MaterializedInstructionFile,
    StableInstructionSet,
    materialize_instruction_file,
    remove_instruction_file,
)
from .workspace_artifact_catalog import dynamic_catalog_block
from .workspace_memory_catalog import dynamic_catalog_block as dynamic_memory_block

logger = logging.getLogger("ai_platform.claude_native_console_runner")

# Confined `bypassPermissions` (headless-equivalent axis, ADR Rev 2.2 SS12.10); the relay still answers a static PermissionRequest `deny`.
NATIVE_PERMISSION_MODE = "bypassPermissions"
# Fixed at launch; the browser viewport never resizes it (ADR SS10.3).
PTY_ROWS = 36
PTY_COLS = 140
# Governed input travels as ONE positional argument (ADR SS12.1). The budget is
# computed per launch from the platform's real limits (claude_native_launch.
# positional_prompt_budget); an input beyond it is refused explicitly before the
# provider -- never truncated.
# Bounded raw tail kept for the persisted, ANSI-stripped diagnostic tail.
RAW_TAIL_MAX_BYTES = 96 * 1024
PROCESS_EXIT_DRAIN_SECONDS = 0.5
POLL_INTERVAL_SECONDS = 0.2
# ADR SS12a.3 p. 11: the ONLY input the backend ever writes to the provider PTY
# after launch -- one constant, backend-owned lifecycle line, sent exactly once,
# only on the "VERIFIED -> graceful shutdown" path. It carries no operator,
# model or hook data and is not a channel for observers (SS12.1, SS29). It is
# typed first and submitted with a separate Enter write so an interactive TUI
# that treats a burst of characters as a paste still submits it.
NATIVE_EXIT_TEXT = b"/exit"
NATIVE_EXIT_SUBMIT = b"\r"
NATIVE_EXIT_SUBMIT_DELAY_SECONDS = 0.15
# IMPLEMENTATION DETAIL (SS12a.3 p. 10.4): separate from, and not sharing a
# budget with, the persistence window; additionally capped by the deadline.
NATIVE_EXIT_WAIT_SECONDS = 5.0
EXIT_POLL_SECONDS = 0.05


@dataclass
class _InvocationResources:
    invocation_dir: NativeInvocationDir | None = None
    receiver: ClaudeTurnReceiver | None = None
    handle: PtyProcessHandle | None = None
    projects_fd: int | None = None


class _RawTail:
    """Thread-safe bounded tail of the PTY bytes (drain thread writes)."""

    def __init__(self, limit: int = RAW_TAIL_MAX_BYTES) -> None:
        self._limit = limit
        self._data = bytearray()
        self._lock = threading.Lock()

    def extend(self, chunk: bytes) -> None:
        with self._lock:
            self._data.extend(chunk)
            if len(self._data) > self._limit:
                del self._data[: len(self._data) - self._limit]

    def text(self) -> str:
        with self._lock:
            raw = bytes(self._data)
        return strip_terminal_control(raw.decode("utf-8", errors="replace")).strip()


@dataclass(frozen=True)
class PreparedState:
    workspace_root: Path
    # Directory fd pinned to the real agent-state `.claude/projects` BEFORE the
    # provider starts (the trusted root of the transcript cross-check). Owned
    # by the invocation: closed in `_terminate`.
    projects_fd: int | None = None


def _default_prepare_state(workspace: Path) -> PreparedState:
    """Canonical Workspace identity + the pinned session store directory,
    created/opened without following any agent-planted symlink (ADR
    SS12.4/SS12.5)."""
    confinement = build_confinement_for_workspace(workspace, provider="claude")
    return PreparedState(
        workspace_root=confinement.primary_root,
        projects_fd=open_claude_projects_root(confinement.agent_state_subtree),
    )


class ClaudeNativeConsoleRunner(ClaudeRunner):
    """Coexists with (and reuses only the result-shape helpers of) the
    headless `ClaudeRunner`, which remains untouched as the fallback."""

    def __init__(
        self,
        *,
        prepare_state: Callable[[Path], PreparedState | None] | None = None,
        relay_python_path: str | None = None,
        barrier_grace_seconds: float | None = None,
        pty_rows: int = PTY_ROWS,
        pty_cols: int = PTY_COLS,
        persistence_window_seconds: float = PERSISTENCE_WINDOW_SECONDS,
        persistence_poll_interval_seconds: float = PERSISTENCE_POLL_INTERVAL_SECONDS,
        exit_wait_seconds: float = NATIVE_EXIT_WAIT_SECONDS,
        exit_submit_delay_seconds: float = NATIVE_EXIT_SUBMIT_DELAY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = asyncio.sleep,
    ) -> None:
        super().__init__()
        self._prepare_state = prepare_state or _default_prepare_state
        self._relay_python_path = relay_python_path
        self._barrier_grace_seconds = barrier_grace_seconds
        self._pty_rows = pty_rows
        self._pty_cols = pty_cols
        self._persistence_window_seconds = persistence_window_seconds
        self._persistence_poll_interval_seconds = persistence_poll_interval_seconds
        self._exit_wait_seconds = exit_wait_seconds
        self._exit_submit_delay_seconds = exit_submit_delay_seconds
        # Injectable so the bounded waits are testable in virtual time.
        self._clock = clock
        self._sleep = sleep

    async def run_prompt_async(  # type: ignore[override]
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str] | None = None,
        execution_mode: str = "Auto",
        continuation: ClaudeContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ClaudeModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        stable_instructions: StableInstructionSet | None = None,
        console: ConsoleStream | None = None,
        turn_kind: str = "turn",
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")
        if image_paths:
            # Interactive Claude has no image channel; the capability gate
            # routes attachment Runs to headless before the Run starts.
            return CodexRunResult(
                reply="", error="Failed to start Claude: image attachments are not supported on native_console."
            )
        if stable_instructions is None:
            # Native SIS is a hard prerequisite of this path (ADR SS11.3).
            return self._instruction_delivery_failure(
                "the native_console path requires native stable instruction delivery"
            )
        try:
            staging = create_staging_directory(cwd)
        except OSError:
            logger.exception("Claude artifact staging creation failed")
            return CodexRunResult(reply="", error="Failed to create Claude artifact staging directory.")
        instruction_file: MaterializedInstructionFile | None = None
        try:
            try:
                instruction_file = materialize_instruction_file(stable_instructions)
            except InstructionDeliveryUnavailable as exc:
                return CodexRunResult(reply="", error=exc.message, instruction_delivery_error=exc.message)
            metrics: dict[str, int] = {}
            result = await self._run_native(
                cwd=cwd,
                prompt=prompt,
                staging=staging,
                continuation=continuation,
                governance=governance,
                model_selection=model_selection,
                record_invocation=record_invocation,
                stable_instructions=stable_instructions,
                instruction_file=instruction_file,
                console=console,
                turn_kind=turn_kind,
                metrics=metrics,
            )
            if "conversation_input_chars" in metrics:
                from dataclasses import replace

                result = replace(result, conversation_input_chars=metrics["conversation_input_chars"])
            return result
        finally:
            cleanup_staging_directory(staging)
            remove_instruction_file(instruction_file)

    async def _run_native(
        self,
        *,
        cwd: Path,
        prompt: str,
        staging,
        continuation: ClaudeContinuationRequest | None,
        governance: GovernanceSnapshot | None,
        model_selection: ClaudeModelSelection | None,
        record_invocation: InvocationRecorder | None,
        stable_instructions: StableInstructionSet,
        instruction_file: MaterializedInstructionFile | None,
        console: ConsoleStream | None,
        turn_kind: str,
        metrics: dict[str, int],
    ) -> CodexRunResult:
        executable_path = shutil.which(CLAUDE_EXECUTABLE)
        if executable_path is None:
            return CodexRunResult(reply="", error=f"Claude command not found: {CLAUDE_EXECUTABLE}")
        if instruction_file is None:
            return self._instruction_delivery_failure(
                "the stable instruction file was not materialized for this launch"
            )

        # ADR SS5.7 (I4): the conversation input is ONLY dynamic content under
        # the preserved [User Task] separator; the SIS goes through the native
        # flag, never as user text.
        dynamic_prompt = (
            f"{prompt}\n\n{dynamic_staging_block(staging.path)}\n\n{dynamic_catalog_block(str(cwd))}\n\n"
            f"{dynamic_memory_block(str(cwd))}"
        )
        framed = frame_user_task(dynamic_prompt, governance).replace("\x00", "�")
        metrics["conversation_input_chars"] = len(framed)
        prompt_bytes = len(framed.encode("utf-8"))

        invoked_model = model_selection.model if model_selection is not None else None
        invoked_effort = model_selection.reasoning_effort if model_selection is not None else None
        model_flags: list[str] = []
        if invoked_model is not None:
            model_flags += ["--model", invoked_model]
        if invoked_effort is not None:
            model_flags += ["--effort", invoked_effort]

        # ADR SS12.2: the backend assigns the session id (fresh) or resumes the
        # accepted one; hook events must carry exactly this id. A resume may be
        # downgraded to a fresh session below (SS12a.3 p. 9) -- never to a silent
        # resume into an incomplete history.
        resume = continuation is not None
        session_id = continuation.native_session_id if continuation is not None else str(uuid.uuid4())
        baseline = TranscriptBaseline()

        started_at = _utcnow()
        resources = _InvocationResources()
        raw_tail = _RawTail()
        redraw_holder: list[PtyProcessHandle] = []
        segment_open = False
        try:
            try:
                prepared = self._prepare_state(cwd)
                if prepared is not None:
                    resources.projects_fd = prepared.projects_fd  # closed in _terminate
                resources.invocation_dir = create_invocation_dir(relay_python_path=self._relay_python_path)
                trust_file = write_trust_state_file(
                    resources.invocation_dir, prepared.workspace_root if prepared is not None else cwd
                )
            except (NativeLaunchError, ProductRunConfinementError, OSError) as exc:
                return self._build_result(
                    reply="", error=f"Failed to start Claude: {exc}", executor_started_at=started_at
                )
            try:
                if resources.projects_fd is not None:
                    baseline = await self._pinned_fd_call(
                        resources, lambda fd: capture_transcript_baseline(fd, session_id, resume=resume)
                    )
                    if resume and (baseline.directory is None or baseline.tail_state != TAIL_COMPLETE):
                        # SS12a.3 p. 9: a session whose transcript is missing or ends in an unfinished /
                        # synthetic turn is not resumed; this Run starts a NEW native session (the
                        # CraftCore Chat history is untouched). Best-effort: only tail gaps are detectable.
                        logger.warning(
                            "Claude native_console resume refused session_id=%s transcript_present=%s tail_state=%s "
                            "-- starting a fresh native session",
                            session_id,
                            baseline.directory is not None,
                            baseline.tail_state,
                        )
                        resume = False
                        session_id = str(uuid.uuid4())
                        baseline = await self._pinned_fd_call(
                            resources, lambda fd: capture_transcript_baseline(fd, session_id, resume=False)
                        )
            except TurnFailure as failure:
                return self._build_result(
                    reply="",
                    error=f"Failed to start Claude: the transcript baseline could not be established ({failure.reason}): {failure.detail}",
                    executor_started_at=started_at,
                )
            invocation = resources.invocation_dir
            receiver_kwargs = (
                {"grace_seconds": self._barrier_grace_seconds} if self._barrier_grace_seconds is not None else {}
            )
            receiver = ClaudeTurnReceiver(
                socket_path=invocation.socket_path, token=invocation.token, session_id=session_id, **receiver_kwargs
            )
            resources.receiver = receiver
            try:
                await receiver.start()
            except OSError as exc:
                return self._build_result(
                    reply="", error=f"Failed to start Claude: the event receiver could not start: {exc}",
                    executor_started_at=started_at,
                )

            command = [
                executable_path,
                "--resume" if resume else "--session-id",
                session_id,
                "--permission-mode",
                NATIVE_PERMISSION_MODE,
                "--settings",
                str(invocation.settings_path),
                *model_flags,
                "--append-system-prompt-file",
                str(instruction_file.path),
                "--system-prompt-snapshot",
                "off",
                "--",
                framed,
            ]
            try:
                launch = confine_provider_launch(
                    command,
                    workspace_path=cwd,
                    provider="claude",
                    claude_native_console=True,
                    claude_native_trust_file=trust_file,
                )
            except (OSError, ProductRunConfinementError) as exc:
                return self._build_result(
                    reply="", error=f"Failed to start Claude: {exc}", executor_started_at=started_at
                )
            delivery_problem = _native_delivery_problem(launch, instruction_file, stable_instructions)
            if delivery_problem is not None:
                return self._instruction_delivery_failure(delivery_problem)

            if record_invocation is not None:
                await record_invocation(invoked_model, invoked_effort)

            env = dict(launch.env)
            env.setdefault("TERM", "xterm-256color")
            budget = positional_prompt_budget(list(launch.argv)[:-1], env)
            if prompt_bytes > budget:
                # Explicit and predictable: nothing is truncated or dropped.
                return self._build_result(
                    reply="",
                    error=(
                        "Failed to start Claude: the governed input is "
                        f"{prompt_bytes} bytes, above the native_console positional-delivery budget of "
                        f"{budget} bytes for this launch (Linux per-argument limit "
                        f"{max_single_argument_bytes()} bytes); it was not truncated and the agent was not started."
                    ),
                    executor_started_at=started_at,
                )

            def on_output(chunk: bytes) -> None:
                raw_tail.extend(chunk)
                if console is not None:
                    _console_call(console.publish, chunk)

            if console is not None:
                # Presentation only: a Console failure must never fail the Run.
                segment_open = _console_call(
                    console.begin_segment,
                    turn_kind,
                    redraw_callback=lambda: (
                        resize_pty_process(redraw_holder[0], rows=self._pty_rows, cols=self._pty_cols)
                        if redraw_holder
                        else None
                    ),
                )
            try:
                handle = start_pty_process(
                    list(launch.argv),
                    cwd=launch.cwd,
                    on_output=on_output,
                    rows=self._pty_rows,
                    cols=self._pty_cols,
                    env=env,
                )
            except OSError as exc:
                return self._build_result(
                    reply="",
                    error=f"Failed to start Claude: {exc}",
                    executor_started_at=started_at,
                    invoked_model=invoked_model,
                    invoked_reasoning_effort=invoked_effort,
                )
            resources.handle = handle
            redraw_holder.append(handle)

            # Logical (in-sandbox) config dir the transcript path must lie under;
            # the host side is the fd pinned before launch -- no host pathname
            # is ever derived from the reported path.
            logical_config_dir = str(_claude_config_dir(launch))
            deadline_at = self._clock() + self._timeout_seconds
            failure_extra = dict(
                native_session_id=session_id,
                native_session_provider=NATIVE_SESSION_PROVIDER,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_effort,
            )

            async def await_verified_turn() -> tuple[ClaudeTurn, PersistenceReport | None]:
                turn = await self._await_turn(handle, receiver)
                barrier_at = self._clock()
                if build_reconciled_turn_text(list(turn.messages)).status == "truly_empty":
                    # No completed text message exists: nothing to persist-verify
                    # (SS12a.3 p. 5); `_result_from_turn` reports the existing error.
                    return turn, None

                async def read_attempt() -> TurnAssessment:
                    return await self._pinned_fd_call(
                        resources,
                        lambda fd: assess_turn_persistence(
                            turn, fd, logical_config_dir, session_id=session_id, prompt=framed, baseline=baseline
                        ),
                    )

                report = await await_final_record(
                    read_attempt,
                    provider_alive=lambda: is_process_alive(handle),
                    window_seconds=self._persistence_window_seconds,
                    interval_seconds=self._persistence_poll_interval_seconds,
                    deadline_at=deadline_at,
                    clock=self._clock,
                    sleep=self._sleep,
                    barrier_at=barrier_at,
                )
                return turn, report

            try:
                turn, report = await asyncio.wait_for(await_verified_turn(), timeout=self._timeout_seconds)
            except asyncio.TimeoutError:
                # Includes a deadline that expires INSIDE the persistence wait
                # (SS12a.3 p. 7): a timeout, never a `transcript_*` reason. No `/exit`.
                await self._terminate(resources)
                return self._with_termination(
                    self._build_result(
                        reply="",
                        error=f"Claude timed out after {self._timeout_seconds} seconds.",
                        executor_started_at=started_at,
                        timed_out=True,
                        stdout=raw_tail.text(),
                        **failure_extra,
                    ),
                    "backend_timeout",
                )
            except TurnFailure as failure:
                # Truthful exit code: only a process that ended BY ITSELF has
                # one; a process the backend is about to end has none. A
                # verification failure never sends `/exit` (SS12a.3 p. 12) and
                # is never a success; the native session is compromised.
                provider_code = _provider_exit_code(handle)
                if isinstance(failure, PersistenceFailure):
                    logger.warning(
                        "Claude native_console transcript persistence failed session_id=%s reason=%s "
                        "provider_exit_code=%s report=%s",
                        session_id,
                        failure.reason,
                        provider_code,
                        failure.report,
                    )
                else:
                    logger.warning(
                        "Claude native_console turn failed closed session_id=%s reason=%s provider_exit_code=%s",
                        session_id,
                        failure.reason,
                        provider_code,
                    )
                await self._terminate(resources)
                return self._with_termination(
                    self._build_result(
                        reply="",
                        error=_failure_text(failure, raw_tail.text()),
                        exit_code=provider_code,
                        executor_started_at=started_at,
                        stdout=raw_tail.text(),
                        **failure_extra,
                    ),
                    "provider_exit" if provider_code is not None else "backend_after_failure",
                )

            if report is None:
                provider_code = _provider_exit_code(handle)
                await self._terminate(resources)
                return self._with_termination(
                    self._result_from_turn(
                        turn,
                        staging=staging,
                        started_at=started_at,
                        stdout=raw_tail.text(),
                        session_id=session_id,
                        invoked_model=invoked_model,
                        invoked_effort=invoked_effort,
                        exit_code=provider_code,
                    ),
                    "provider_exit" if provider_code is not None else "backend_after_failure",
                )

            # VERIFIED: only now the graceful shutdown (SS12a.3 p. 10-11), then
            # finalization -- after the process has ended, so the provider has no
            # concurrent writer into the workspace / staging.
            termination, provider_code = await self._graceful_shutdown(resources, handle, deadline_at)
            log = logger.info if report.attempts == 1 and report.provider_alive else logger.warning
            log(
                "Claude native_console turn established session_id=%s messages=%d persistence=%s "
                "termination=%s provider_exit_code=%s counters=%s",
                session_id,
                len(turn.messages),
                report,
                termination,
                provider_code,
                turn.diagnostics.get("counters"),
            )
            return self._with_termination(
                self._result_from_turn(
                    turn,
                    staging=staging,
                    started_at=started_at,
                    stdout=raw_tail.text(),
                    session_id=session_id,
                    invoked_model=invoked_model,
                    invoked_effort=invoked_effort,
                    exit_code=provider_code,
                ),
                termination,
            )
        except asyncio.CancelledError:
            # Cancellation authority is the backend's: clean up every resource
            # of this invocation, then propagate.
            await asyncio.shield(self._terminate(resources))
            raise
        finally:
            await asyncio.shield(self._terminate(resources))
            if console is not None and segment_open:
                _console_call(console.end_segment, "invocation_ended")

    async def _await_turn(self, handle: PtyProcessHandle, receiver: ClaudeTurnReceiver) -> ClaudeTurn:
        """First of: the completion barrier is established / fails closed, or
        the provider process ends (then the in-flight frames are drained and
        the evidence already received decides)."""
        turn_task = asyncio.ensure_future(receiver.wait_for_turn())
        try:
            while True:
                if turn_task.done():
                    return turn_task.result()
                if not is_process_alive(handle):
                    await receiver.drain(PROCESS_EXIT_DRAIN_SECONDS)
                    if turn_task.done():
                        return turn_task.result()
                    return receiver.evaluate_after_exit()
                await asyncio.wait({turn_task}, timeout=POLL_INTERVAL_SECONDS)
        finally:
            if not turn_task.done():
                turn_task.cancel()
                try:
                    await turn_task
                except (asyncio.CancelledError, TurnFailure):
                    pass

    async def _pinned_fd_call(self, resources: _InvocationResources, function: Callable[[int | None], object]):
        """Run a blocking transcript read in a worker thread that owns its OWN
        duplicate of the pinned `projects` fd and closes it itself (one dup per
        attempt, SS12a.3 p. 15), so cleanup closing the invocation's fd can never
        pull the descriptor out from under -- or let a recycled fd number be used
        by -- a running read. The call is shielded so a cancellation can neither
        orphan the duplicate nor leave the worker running unobserved."""
        fd = os.dup(resources.projects_fd) if resources.projects_fd is not None else None

        def work():
            try:
                return function(fd)
            finally:
                if fd is not None:
                    os.close(fd)

        future = asyncio.ensure_future(asyncio.to_thread(work))
        future.add_done_callback(lambda done: done.cancelled() or done.exception())
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            await asyncio.wait({future}, timeout=5.0)
            raise

    async def _graceful_shutdown(
        self, resources: _InvocationResources, handle: PtyProcessHandle, deadline_at: float
    ) -> tuple[str, int | None]:
        """After VERIFIED only (SS12a.3 p. 10-13): ONE constant `/exit` line,
        a bounded wait (separate from the persistence window, capped by the
        deadline), then the existing identity-safe forced termination if the
        process has not exited. Persistence was already proven, so neither a
        modal TUI dialog nor a forced end affects correctness."""
        try:
            if is_process_alive(handle) and not handle._closed:
                await asyncio.to_thread(os.write, handle.master_fd, NATIVE_EXIT_TEXT)
                await self._sleep(self._exit_submit_delay_seconds)
                if is_process_alive(handle) and not handle._closed:
                    await asyncio.to_thread(os.write, handle.master_fd, NATIVE_EXIT_SUBMIT)
            wait_until = min(self._clock() + self._exit_wait_seconds, deadline_at)
            while is_process_alive(handle) and self._clock() < wait_until:
                await self._sleep(EXIT_POLL_SECONDS)
        except OSError:
            logger.warning("Claude native_console /exit could not be written; falling back to forced termination")
        provider_code = _provider_exit_code(handle)
        await self._terminate(resources)
        return (
            "provider_exit_after_completion" if provider_code is not None else "backend_after_completion"
        ), provider_code

    async def _terminate(self, resources: _InvocationResources) -> None:
        """Idempotent cleanup of every invocation resource: process group,
        PTY, event receiver and the invocation directory."""
        handle, resources.handle = resources.handle, None
        if handle is not None:
            try:
                await asyncio.to_thread(terminate_pty_process, handle)
            except Exception:
                logger.exception("Claude native_console process termination failed")
        receiver, resources.receiver = resources.receiver, None
        if receiver is not None:
            await receiver.close()
        invocation_dir, resources.invocation_dir = resources.invocation_dir, None
        if invocation_dir is not None:
            invocation_dir.cleanup()
        projects_fd, resources.projects_fd = resources.projects_fd, None
        if projects_fd is not None:
            try:
                os.close(projects_fd)
            except OSError:
                pass

    @staticmethod
    def _with_termination(result: CodexRunResult, termination: str) -> CodexRunResult:
        from dataclasses import replace

        return replace(result, provider_termination=termination)

    def _result_from_turn(
        self,
        turn: ClaudeTurn,
        *,
        staging,
        started_at,
        stdout: str,
        session_id: str,
        invoked_model: str | None,
        invoked_effort: str | None,
        exit_code: int | None = None,
    ) -> CodexRunResult:
        reconciled = build_reconciled_turn_text(list(turn.messages))
        if reconciled.status == "truly_empty":
            return self._build_result(
                reply="",
                error="Claude completed without any text output.",
                executor_started_at=started_at,
                stdout=stdout,
                native_session_id=session_id,
                native_session_provider=NATIVE_SESSION_PROVIDER,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_effort,
            )
        collected = []
        try:
            collected = collect_declared_artifacts(staging, reconciled.produced_artifact_declarations)
        except Exception:
            logger.exception("Claude artifact staging processing failed")
        produced = [
            ProducedArtifact(filename=item.filename, mime_type=item.mime_type, content=item.content)
            for item in collected
        ]
        if reconciled.status == "declarations_only":
            reply_text = describe_declarations_only("Claude", reconciled, [item.filename for item in collected])
        else:
            reply_text = reconciled.text or "Claude completed without a response."
        return self._build_result(
            reply=reply_text,
            exit_code=exit_code,
            stdout=stdout,
            executor_started_at=started_at,
            produced_artifacts=produced,
            outcome=reconciled.outcome,
            outcome_summary=reconciled.outcome_summary,
            tool_invocations=reconciled.tool_invocation_declarations,
            native_session_id=session_id,
            native_session_provider=NATIVE_SESSION_PROVIDER,
            reconciled_text_status=reconciled.status,
            invoked_model=invoked_model,
            invoked_reasoning_effort=invoked_effort,
            provider_usage=None,
        )


def _console_call(function, *args, **kwargs) -> bool:
    """Chat Console is a VIEW (ADR SS7, SS20.5): an error while publishing to
    or managing the console stream is presentation-only and must not terminate
    an otherwise healthy governed execution. Logged, never raised; returns
    whether the call succeeded. (Cancellation is a BaseException and is not
    swallowed here.)"""
    try:
        function(*args, **kwargs)
        return True
    except Exception:
        logger.exception("Chat Console presentation error ignored (the Run is unaffected)")
        return False


def _provider_exit_code(handle: PtyProcessHandle) -> int | None:
    """The provider's own exit code, or None while it is still running (i.e.
    the backend, not the provider, will end it -- a signal status that the
    backend itself causes is never presented as the provider's exit code)."""
    if is_process_alive(handle):
        return None
    return handle.process.poll()


def _claude_config_dir(launch) -> Path:
    raw = (launch.env or {}).get("CLAUDE_CONFIG_DIR")
    return Path(raw) if raw else Path("/nonexistent-claude-config-dir")


def _failure_text(failure: TurnFailure, console_text: str) -> str:
    base = f"Claude native console failed ({failure.reason}): {failure.detail}"
    # The bounded console tail keeps provider-reported conditions such as a
    # missing native session visible to the existing error classification.
    tail = console_text[-400:].strip()
    return f"{base}\n{tail}" if tail else base


def _utcnow():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)
