"""Qwen Code `native_console` execution path: one governed provider invocation
of a Chat Run under a real interactive PTY (docs/decisions/
chat-console-unified-governed-execution-adr.md Revision 5.0, R5 SS5).

The SAME Qwen process is simultaneously:

* the operator-visible native TUI -- its PTY bytes feed the Run's
  `ConsoleStream` (class P, presentation only, never canonical), and
* the source of the structured hook events the backend reconstructs the ordered
  assistant turn from (class H evidence, delivered to a backend-owned
  per-invocation unix socket; `--json-file` is only a secondary, untrusted sink).

No second provider process exists for display, nothing a console observer does
can reach the PTY, and the final result is reconstructed from structured events
-- never from the screen and never from `Stop.last_assistant_message` alone.
The reconstructed turn is handed to the existing Reconciled Turn Text / RCC /
finalizer pipeline through the same `CodexRunResult` shape the headless runner
returns.

One invocation = one process = one turn ("process per invocation", PEO ADR
SS5.14). Two SEPARATE completion paths (R5 SS5.7):

* A -- success: `Stop` barrier -> bounded wait for the CURRENT turn's final
  assistant record to be persisted in the provider transcript (provider alive,
  nothing sent to it) -> only after VERIFIED the single constant `/quit` line ->
  bounded shutdown wait -> forced termination only if needed -> only now (and
  only if the whole process group is confirmed gone) staged artifacts are
  collected -> finalization.
* B -- failure: `StopFailure` never waits for a transcript, never sends `/quit`,
  never publishes partial text or artifacts; the backend ends the process group.

Cancellation, timeout and process lifetime are backend authorities (R5 SS5.10,
R2.6 SS16.2, SS20); provider events can neither extend nor cancel them. The
existing platform timeout (`QWEN_CHAT_TIMEOUT_SECONDS` / Chat Execution Timeout
policy) bounds one turn; no Qwen-specific deadline and no retry control exist.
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
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from .agent_model_config import resolve_agent_model
from .chat_console_stream import ConsoleStream, strip_terminal_control
from .codex_outcome_declaration import augment_prompt as augment_prompt_with_outcome
from .codex_runner import CodexRunResult, InvocationRecorder, ProducedArtifact
from .product_run_confinement import (
    QWEN_NATIVE_SANDBOX_JSON_FILE,
    ProductRunConfinementError,
    build_confinement_for_workspace,
    confine_provider_launch,
)
from .pty_process import (
    PtyProcessHandle,
    TerminationResult,
    boot_ticks_now,
    is_process_alive,
    resize_pty_process,
    start_pty_process,
    terminate_pty_process,
)
from .qwen_code_runner import (
    identity_file_delivery_problem,
    QWEN_CHAT_BASE_URL,
    QWEN_CHAT_MODEL,
    QWEN_EXECUTABLE,
    NATIVE_SESSION_PROVIDER,
    QwenCodeRunner,
    QwenContinuationRequest,
    QwenModelSelection,
)
from .qwen_native_artifact_staging import (
    QwenArtifactStaging,
    augment_prompt as augment_prompt_with_staging,
    cleanup_staging_directory,
    collect_declared_artifacts,
    create_staging_directory,
    dynamic_staging_block,
)
from .qwen_native_console_gate import NATIVE_MAX_PROMPT_BYTES
from .qwen_native_events import (
    PERSISTENCE_POLL_INTERVAL_SECONDS,
    PERSISTENCE_WINDOW_SECONDS,
    TAIL_COMPLETE,
    PersistenceFailure,
    PersistenceReport,
    ProviderTurnFailure,
    QwenTurn,
    QwenTurnReceiver,
    TranscriptBaseline,
    TurnAssessment,
    TurnFailure,
    FAILURE_BARRIER,
    FAILURE_PROVIDER_EXITED,
    assess_turn_persistence,
    await_final_record,
    capture_transcript_baseline,
    prompt_digest,
)
from .qwen_native_launch import (
    QWEN_CONFIG_SUBDIR,
    NativeInvocationDir,
    NativeLaunchError,
    create_invocation_dir,
    open_qwen_projects_root,
)
from .reconciled_turn_text import build_reconciled_turn_text, describe_declarations_only
from .role_execution import _USER_TASK_BLOCK, GovernanceSnapshot, apply_governance_framing, frame_user_task
from .stable_instruction_set import (
    InstructionDeliveryUnavailable,
    MaterializedInstructionFile,
    StableInstructionSet,
    materialize_instruction_file,
    remove_instruction_file,
)
from .tool_invocation_catalog import augment_prompt as augment_prompt_with_tool_catalog
from .tool_invocation_declaration import augment_prompt as augment_prompt_with_tool_invocation
from .vault_secret_store import DEEPSEEK_API_KEY, VaultSecretUnavailableError, resolve_standard_secret
from .workspace_artifact_catalog import (
    augment_prompt as augment_prompt_with_artifact_catalog,
    dynamic_catalog_block,
)
from .workspace_memory_catalog import (
    augment_prompt as augment_prompt_with_memory_catalog,
    dynamic_catalog_block as dynamic_memory_block,
)

logger = logging.getLogger("ai_platform.qwen_native_console_runner")

# Fixed at launch; the browser viewport never resizes it (ADR SS10.3).
PTY_ROWS = 36
PTY_COLS = 140
# Bounded raw tail kept for the persisted, ANSI-stripped diagnostic tail.
RAW_TAIL_MAX_BYTES = 96 * 1024
PROCESS_EXIT_DRAIN_SECONDS = 0.5
POLL_INTERVAL_SECONDS = 0.2
# Bounded wait for `SessionStart` before the single `submit` line may be written
# (R5 SS5.4). Part of the platform turn timeout, not a separate turn deadline.
SESSION_START_WAIT_SECONDS = 60.0
# R5 SS5.4: the ONLY other backend-owned input line after the prompt -- one
# constant lifecycle command, written exactly once, only on the "VERIFIED ->
# graceful shutdown" path. It carries no operator, model or hook data.
NATIVE_QUIT_TEXT = "/quit"
# Separate from, and not sharing a budget with, the persistence window;
# additionally capped by the deadline.
NATIVE_QUIT_WAIT_SECONDS = 5.0
EXIT_POLL_SECONDS = 0.05


@dataclass
class _InvocationResources:
    invocation_dir: NativeInvocationDir | None = None
    receiver: QwenTurnReceiver | None = None
    handle: PtyProcessHandle | None = None
    projects_fd: int | None = None
    termination: TerminationResult | None = None
    # Boot-tick boundary taken when the launcher's exit was FIRST observed: the
    # ownership evidence that lets the termination routine enumerate -- and, if
    # necessary, end -- descendants that outlived the launcher.
    exit_boundary_ticks: int | None = None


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
    # Directory fd pinned to the real agent-state `.qwen/projects` BEFORE the
    # provider starts (the trusted root of the transcript cross-check). Owned
    # by the invocation: closed in `_terminate`.
    projects_fd: int | None = None


def _default_prepare_state(workspace: Path) -> PreparedState:
    """Canonical Workspace identity + the pinned transcript store directory,
    created/opened without following any agent-planted symlink."""
    confinement = build_confinement_for_workspace(workspace, provider="qwen")
    return PreparedState(
        workspace_root=confinement.primary_root,
        projects_fd=open_qwen_projects_root(confinement.agent_state_subtree),
    )


def protect_slash_prefix(text: str) -> str:
    """R5 SS5.4 (Q4, Q16): a submitted text whose first non-whitespace
    character is `/` would run as a LOCAL Qwen slash command (no model request,
    no turn). Such a text is sent under the same `[User Task]` separator
    `frame_user_task` uses; any other text is returned unchanged. Never
    truncates."""
    if text.lstrip()[:1] == "/":
        return _USER_TASK_BLOCK.format(user_task_text=text).lstrip("\n")
    return text


class QwenNativeConsoleRunner(QwenCodeRunner):
    """Coexists with (and reuses only the result-shape helper and the timeout
    resolution of) the headless `QwenCodeRunner`, which remains untouched as the
    fallback."""

    def __init__(
        self,
        *,
        prepare_state: Callable[[Path], PreparedState | None] | None = None,
        relay_python_path: str | None = None,
        barrier_grace_seconds: float | None = None,
        session_start_wait_seconds: float = SESSION_START_WAIT_SECONDS,
        pty_rows: int = PTY_ROWS,
        pty_cols: int = PTY_COLS,
        persistence_window_seconds: float = PERSISTENCE_WINDOW_SECONDS,
        persistence_poll_interval_seconds: float = PERSISTENCE_POLL_INTERVAL_SECONDS,
        quit_wait_seconds: float = NATIVE_QUIT_WAIT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = asyncio.sleep,
    ) -> None:
        super().__init__()
        self._prepare_state = prepare_state or _default_prepare_state
        self._relay_python_path = relay_python_path
        self._barrier_grace_seconds = barrier_grace_seconds
        self._session_start_wait_seconds = session_start_wait_seconds
        self._pty_rows = pty_rows
        self._pty_cols = pty_cols
        self._persistence_window_seconds = persistence_window_seconds
        self._persistence_poll_interval_seconds = persistence_poll_interval_seconds
        self._quit_wait_seconds = quit_wait_seconds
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
        continuation: QwenContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: QwenModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        stable_instructions: StableInstructionSet | None = None,
        console: ConsoleStream | None = None,
        turn_kind: str = "turn",
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")
        if image_paths:
            # No verified image channel for interactive Qwen (Q17); the
            # capability gate routes attachment Runs to headless before the Run
            # starts. Reaching here is a routing defect, never a silent drop.
            return CodexRunResult(
                reply="", error="Failed to start Qwen: image attachments are not supported on native_console."
            )
        instruction_file: MaterializedInstructionFile | None = None
        if stable_instructions is not None:
            # SIS ADR SS5.3/SS19.4: the ephemeral, content-addressed identity file
            # outside every Workspace, hash-verified after writing. Failure is a
            # pre-provider `instruction_delivery_unavailable`.
            try:
                instruction_file = materialize_instruction_file(stable_instructions)
            except InstructionDeliveryUnavailable as exc:
                return CodexRunResult(reply="", error=exc.message, instruction_delivery_error=exc.message)
        # S1/S8/S9: backend-created isolated staging, unique per invocation,
        # removed in every outcome (the `finally` below).
        try:
            staging = create_staging_directory(cwd)
        except OSError:
            remove_instruction_file(instruction_file)
            logger.exception("Qwen native artifact staging creation failed")
            return CodexRunResult(reply="", error="Failed to create Qwen artifact staging directory.")
        try:
            return await self._run_native(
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
            )
        finally:
            cleanup_staging_directory(staging)
            remove_instruction_file(instruction_file)

    async def _run_native(
        self,
        *,
        cwd: Path,
        prompt: str,
        staging: QwenArtifactStaging,
        continuation: QwenContinuationRequest | None,
        governance: GovernanceSnapshot | None,
        model_selection: QwenModelSelection | None,
        record_invocation: InvocationRecorder | None,
        stable_instructions: StableInstructionSet | None,
        instruction_file: MaterializedInstructionFile | None,
        console: ConsoleStream | None,
        turn_kind: str,
    ) -> CodexRunResult:
        executable_path = shutil.which(QWEN_EXECUTABLE)
        if executable_path is None:
            return CodexRunResult(reply="", error=f"Qwen command not found: {QWEN_EXECUTABLE}")

        # Same credential resolution as headless (Vault first, then the
        # transitional env fallback); the key reaches only the child's
        # environment via the confinement allowlist -- never argv, settings,
        # the relay or the Console stream.
        try:
            api_key = await resolve_standard_secret(DEEPSEEK_API_KEY, env_var="DEEPSEEK_API_KEY") or ""
        except VaultSecretUnavailableError:
            return CodexRunResult(
                reply="", error="The stored DeepSeek API Key could not be resolved for Qwen Code CLI."
            )
        if not api_key:
            return CodexRunResult(reply="", error="DEEPSEEK_API_KEY is not configured for Qwen Code CLI.")

        if stable_instructions is not None:
            # SIS ADR SS19.4 (I4): `native_system` -- every stable block is in the
            # SIS delivered through the identity file and is NOT repeated here.
            # The input is only the dynamic content: the operator message / Tool
            # Result / PEO result / epilogue request (`prompt`), this invocation's
            # staging path, the current Artifact list and the Memory block, under
            # the preserved [User Task] separator for a governed Run.
            governed = frame_user_task(
                f"{prompt}\n\n{dynamic_staging_block(staging.path)}\n\n"
                f"{dynamic_catalog_block(str(cwd))}\n\n{dynamic_memory_block(str(cwd))}",
                governance,
            )
        else:
            # `conversation_legacy`: the governed prompt is built like the
            # headless chain, but WITHOUT the `--json-schema` instruction
            # (headless-only, Q14) and WITH the staging/declaration instruction of
            # the native artifact channel (R5 SS5.8a). Governance framing is
            # applied strictly outside the chain.
            governed = apply_governance_framing(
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
            )
        framed = protect_slash_prefix(governed).replace("\x00", "�")
        prompt_bytes = len(framed.encode("utf-8"))

        invoked_model = (
            model_selection.model
            if model_selection is not None and model_selection.model is not None
            else resolve_agent_model("QWEN_CHAT_MODEL", QWEN_CHAT_MODEL)
        )
        # No reasoning/effort axis exists for Qwen Code CLI / DeepSeek.
        invoked_effort = None

        started_at = datetime.now(timezone.utc)
        if prompt_bytes > NATIVE_MAX_PROMPT_BYTES:
            # R5 SS5.2 (4): an established Run is refused explicitly, never
            # truncated.
            return self._build_result(
                reply="",
                error=(
                    f"Failed to start Qwen: the governed input is {prompt_bytes} bytes, above the native_console "
                    f"delivery maximum of {NATIVE_MAX_PROMPT_BYTES} bytes; it was not truncated and the agent was "
                    "not started."
                ),
                executor_started_at=started_at,
            )

        # The backend assigns the session id (fresh) or resumes the accepted
        # one; hook events must carry exactly this id. A resume may be
        # downgraded to a fresh session below (R5 SS5.6) -- never to a silent
        # resume into an incomplete history.
        resume = continuation is not None
        session_id = continuation.native_session_id if continuation is not None else str(uuid.uuid4())
        baseline = TranscriptBaseline()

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
            except (NativeLaunchError, ProductRunConfinementError, OSError) as exc:
                return self._build_result(reply="", error=f"Failed to start Qwen: {exc}", executor_started_at=started_at)
            try:
                if resources.projects_fd is not None:
                    baseline = await self._pinned_fd_call(
                        resources, lambda fd: capture_transcript_baseline(fd, session_id, resume=resume)
                    )
                    if resume and (baseline.directory is None or baseline.tail_state != TAIL_COMPLETE):
                        # R5 SS5.6: a session whose transcript is missing or ends in an unfinished turn
                        # (including a failed one: a user record without an assistant answer) is not
                        # resumed; this Run starts a NEW native session (the CraftCore Chat history is
                        # untouched).
                        logger.warning(
                            "Qwen native_console resume refused session_id=%s transcript_present=%s tail_state=%s "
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
                    error=(
                        "Failed to start Qwen: the transcript baseline could not be established "
                        f"({failure.reason}): {failure.detail}"
                    ),
                    executor_started_at=started_at,
                )
            invocation = resources.invocation_dir
            receiver_kwargs = (
                {"grace_seconds": self._barrier_grace_seconds} if self._barrier_grace_seconds is not None else {}
            )
            receiver = QwenTurnReceiver(
                socket_path=invocation.socket_path,
                token=invocation.token,
                session_id=session_id,
                expected_prompt_digest=prompt_digest(framed),
                **receiver_kwargs,
            )
            resources.receiver = receiver
            try:
                await receiver.start()
            except OSError as exc:
                return self._build_result(
                    reply="",
                    error=f"Failed to start Qwen: the event receiver could not start: {exc}",
                    executor_started_at=started_at,
                )

            command = [
                executable_path,
                "--auth-type",
                "openai",
                "-m",
                invoked_model,
                "--approval-mode",
                "default",
                "--chat-recording",
                "-r" if resume else "--session-id",
                session_id,
                "--json-file",
                QWEN_NATIVE_SANDBOX_JSON_FILE,
                "--input-file",
                str(invocation.input_path),
            ]
            base_env = dict(os.environ)
            base_env["OPENAI_API_KEY"] = api_key
            base_env["OPENAI_BASE_URL"] = QWEN_CHAT_BASE_URL
            try:
                launch = confine_provider_launch(
                    command,
                    workspace_path=cwd,
                    provider="qwen",
                    base_env=base_env,
                    qwen_native_console=True,
                    qwen_native_settings_path=invocation.settings_path,
                    **(
                        {"qwen_system_identity_file": instruction_file.path}
                        if stable_instructions is not None and instruction_file is not None
                        else {}
                    ),
                )
            except (OSError, ProductRunConfinementError) as exc:
                return self._build_result(reply="", error=f"Failed to start Qwen: {exc}", executor_started_at=started_at)
            if stable_instructions is not None:
                # ADR SS5.8 steps 4/5, SS19.4: the final launch environment carries
                # the identity-file variable; the file is readable inside the
                # confinement, not agent-writable and still hash-equal -- else
                # fail before the provider process exists.
                delivery_problem = identity_file_delivery_problem(launch, instruction_file, stable_instructions)
                if delivery_problem is not None:
                    return CodexRunResult(reply="", error=delivery_problem, instruction_delivery_error=delivery_problem)

            if record_invocation is not None:
                await record_invocation(invoked_model, invoked_effort)

            env = dict(launch.env)
            env.setdefault("TERM", "xterm-256color")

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
                    error=f"Failed to start Qwen: {exc}",
                    executor_started_at=started_at,
                    invoked_model=invoked_model,
                    invoked_reasoning_effort=invoked_effort,
                )
            resources.handle = handle
            redraw_holder.append(handle)

            # Logical (in-sandbox) config dir the transcript path must lie under;
            # the host side is the fd pinned before launch -- no host pathname is
            # ever derived from the reported path.
            logical_config_dir = str(Path(launch.env.get("HOME", "/nonexistent-qwen-home")) / QWEN_CONFIG_SUBDIR)
            deadline_at = self._clock() + self._timeout_seconds
            failure_extra = dict(
                native_session_id=session_id,
                native_session_provider=NATIVE_SESSION_PROVIDER,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_effort,
            )

            async def await_verified_turn() -> tuple[QwenTurn, PersistenceReport | None]:
                await self._submit_prompt(resources, handle, receiver, framed)
                turn = await self._await_turn(resources, handle, receiver)
                barrier_at = self._clock()
                if build_reconciled_turn_text(list(turn.messages)).status == "truly_empty":
                    # No completed text message exists: nothing to persist-verify;
                    # `_result_from_turn` reports the existing error.
                    return turn, None

                async def read_attempt() -> TurnAssessment:
                    # R5 SS5.7 B.6 / P7: a StopFailure (or a fatal event problem)
                    # that arrives while the persistence is being verified ends
                    # the wait at once and is the outcome -- it is never
                    # reported as a `transcript_*` reason.
                    terminal = receiver.terminal_failure()
                    if terminal is not None:
                        raise terminal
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
                # R5 SS5.7 B.6: a StopFailure that arrived while the persistence
                # was being verified still wins; afterwards events are inert.
                receiver.seal()
            except asyncio.TimeoutError:
                # Includes a deadline that expires INSIDE the persistence wait: a
                # timeout, never a `transcript_*` reason. No `/quit`, no artifacts.
                await self._terminate(resources)
                return self._with_termination(
                    self._build_result(
                        reply="",
                        error=f"Qwen timed out after {self._timeout_seconds} seconds.",
                        executor_started_at=started_at,
                        timed_out=True,
                        stdout=raw_tail.text(),
                        **failure_extra,
                    ),
                    "backend_timeout",
                )
            except TurnFailure as failure:
                # Truthful exit code: only a process that ended BY ITSELF has one.
                # A failure never sends `/quit`, never publishes partial text or
                # artifacts, and the native session is not continued silently.
                self._note_exit(resources, handle)
                provider_code = _provider_exit_code(handle)
                if isinstance(failure, ProviderTurnFailure):
                    logger.warning(
                        "Qwen native_console StopFailure session_id=%s error_type=%s provider_exit_code=%s counters=%s",
                        session_id,
                        failure.error_type,
                        provider_code,
                        receiver.counters,
                    )
                elif isinstance(failure, PersistenceFailure):
                    logger.warning(
                        "Qwen native_console transcript persistence failed session_id=%s reason=%s "
                        "provider_exit_code=%s report=%s",
                        session_id,
                        failure.reason,
                        provider_code,
                        failure.report,
                    )
                else:
                    logger.warning(
                        "Qwen native_console turn failed closed session_id=%s reason=%s provider_exit_code=%s",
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
                self._note_exit(resources, handle)
                provider_code = _provider_exit_code(handle)
                await self._terminate(resources)
                return self._with_termination(
                    self._result_from_turn(
                        turn,
                        staging=staging,
                        collect_allowed=resources.termination is not None and resources.termination.cleanup_confirmed,
                        started_at=started_at,
                        stdout=raw_tail.text(),
                        session_id=session_id,
                        invoked_model=invoked_model,
                        invoked_effort=invoked_effort,
                        exit_code=provider_code,
                    ),
                    "provider_exit" if provider_code is not None else "backend_after_failure",
                )

            # VERIFIED: only now the graceful shutdown, then finalization -- after
            # the process group is gone, so the provider has no concurrent writer
            # into the workspace / staging (S2).
            termination, provider_code = await self._graceful_shutdown(resources, handle, deadline_at)
            log = logger.info if report.attempts == 1 and report.provider_alive else logger.warning
            log(
                "Qwen native_console turn established session_id=%s messages=%d persistence=%s "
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
                    collect_allowed=resources.termination is not None and resources.termination.cleanup_confirmed,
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
            # Cancellation authority is the backend's: clean up every resource of
            # this invocation, then propagate.
            await asyncio.shield(self._terminate(resources))
            raise
        finally:
            await asyncio.shield(self._terminate(resources))
            if console is not None and segment_open:
                _console_call(console.end_segment, "invocation_ended")

    async def _submit_prompt(
        self,
        resources: _InvocationResources,
        handle: PtyProcessHandle,
        receiver: QwenTurnReceiver,
        framed: str,
    ) -> None:
        """Wait (bounded) for `SessionStart`, then write the ONE prompt `submit`
        line to the read-only-for-the-agent input file (R5 SS5.4). No keyboard
        emulation, no argv, no stdin; `confirmation_response` is never written."""
        wait_until = self._clock() + self._session_start_wait_seconds
        while not receiver.session_started:
            terminal = receiver.terminal_failure()
            if terminal is not None:
                raise terminal
            if not is_process_alive(handle):
                await receiver.drain(PROCESS_EXIT_DRAIN_SECONDS)
                if receiver.session_started:
                    break
                raise TurnFailure(
                    FAILURE_PROVIDER_EXITED, "the provider process ended before SessionStart; the prompt was not sent"
                )
            if self._clock() >= wait_until:
                raise TurnFailure(
                    FAILURE_BARRIER, "SessionStart was not observed within the startup window; the prompt was not sent"
                )
            await receiver.wait_for_session_start(POLL_INTERVAL_SECONDS)
        invocation = resources.invocation_dir
        if invocation is None:
            raise TurnFailure(FAILURE_BARRIER, "the invocation directory is gone; the prompt was not sent")
        try:
            await asyncio.to_thread(invocation.append_input_line, {"type": "submit", "text": framed})
        except NativeLaunchError as exc:
            raise TurnFailure(FAILURE_BARRIER, f"the prompt could not be delivered: {exc}") from exc

    @staticmethod
    def _note_exit(resources: _InvocationResources, handle: PtyProcessHandle) -> None:
        if resources.exit_boundary_ticks is None and not is_process_alive(handle):
            resources.exit_boundary_ticks = boot_ticks_now()

    async def _await_turn(
        self, resources: _InvocationResources, handle: PtyProcessHandle, receiver: QwenTurnReceiver
    ) -> QwenTurn:
        """First of: the completion barrier is established / fails closed, or the
        provider process ends (then the in-flight frames are drained and the
        evidence already received decides)."""
        turn_task = asyncio.ensure_future(receiver.wait_for_turn())
        try:
            while True:
                if turn_task.done():
                    return turn_task.result()
                if not is_process_alive(handle):
                    self._note_exit(resources, handle)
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
        attempt), so cleanup closing the invocation's fd can never pull the
        descriptor out from under -- or let a recycled fd number be used by -- a
        running read. The call is shielded so a cancellation can neither orphan
        the duplicate nor leave the worker running unobserved."""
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
        """After VERIFIED only: ONE constant `/quit` line, a bounded wait
        (separate from the persistence window, capped by the deadline), then the
        existing identity-safe forced termination if the process has not exited.
        Persistence was already proven, so neither a modal TUI dialog nor a
        forced end affects correctness."""
        try:
            invocation = resources.invocation_dir
            if is_process_alive(handle) and not handle._closed and invocation is not None:
                await asyncio.to_thread(invocation.append_input_line, {"type": "submit", "text": NATIVE_QUIT_TEXT})
            wait_until = min(self._clock() + self._quit_wait_seconds, deadline_at)
            while is_process_alive(handle) and self._clock() < wait_until:
                await self._sleep(EXIT_POLL_SECONDS)
        except (OSError, NativeLaunchError):
            logger.warning("Qwen native_console /quit could not be written; falling back to forced termination")
        self._note_exit(resources, handle)
        provider_code = _provider_exit_code(handle)
        await self._terminate(resources)
        return (
            "provider_exit_after_completion" if provider_code is not None else "backend_after_completion"
        ), provider_code

    async def _terminate(self, resources: _InvocationResources) -> None:
        """Idempotent cleanup of every invocation resource: process group, PTY,
        event receiver and the invocation directory. The group termination
        result is kept: artifact collection requires it to be CONFIRMED."""
        handle, resources.handle = resources.handle, None
        if handle is not None:
            try:
                # The identity captured at start is passed explicitly: a provider
                # that already exited (and was reaped when its exit code was read)
                # still gets its process group enumerated and CONFIRMED gone --
                # without it the result would be `liveness_unknown`.
                upper_bound = None
                if not is_process_alive(handle):
                    self._note_exit(resources, handle)
                    upper_bound = resources.exit_boundary_ticks
                resources.termination = await asyncio.to_thread(
                    terminate_pty_process,
                    handle,
                    launcher_start_time_ticks=handle.launcher_start_time_ticks,
                    pgid=handle.pgid,
                    sid=handle.sid,
                    ownership_upper_bound_ticks=upper_bound,
                )
            except Exception:
                logger.exception("Qwen native_console process termination failed")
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
        return replace(result, provider_termination=termination)

    def _result_from_turn(
        self,
        turn: QwenTurn,
        *,
        staging: QwenArtifactStaging,
        collect_allowed: bool,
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
                error="Qwen completed without any text output.",
                executor_started_at=started_at,
                stdout=stdout,
                native_session_id=session_id,
                native_session_provider=NATIVE_SESSION_PROVIDER,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_effort,
            )
        collected = []
        if collect_allowed:
            # S2/S7: only the verified success path, and only after the whole
            # process group is confirmed gone.
            try:
                collected = collect_declared_artifacts(staging, reconciled.produced_artifact_declarations)
            except Exception:
                logger.exception("Qwen native artifact staging processing failed")
        elif reconciled.produced_artifact_declarations:
            logger.warning(
                "Qwen native artifacts not collected: the process group termination was not confirmed (S2)"
            )
        produced = [
            ProducedArtifact(filename=item.filename, mime_type=item.mime_type, content=item.content)
            for item in collected
        ]
        if reconciled.status == "declarations_only":
            reply_text = describe_declarations_only("Qwen", reconciled, [item.filename for item in collected])
        else:
            reply_text = reconciled.text or "Qwen completed without a response."
        result = self._build_result(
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
            invoked_model=invoked_model,
            invoked_reasoning_effort=invoked_effort,
        )
        # The headless `_build_result` has no such parameter (headless replies are
        # not event-reconciled); the native result carries the same reconciled
        # text state as Claude/Codex native for the existing "declarations only"
        # placeholder handling.
        return replace(result, reconciled_text_status=reconciled.status)


def _console_call(function, *args, **kwargs) -> bool:
    """Chat Console is a VIEW (ADR SS7, SS20.5): an error while publishing to or
    managing the console stream is presentation-only and must not terminate an
    otherwise healthy governed execution. Logged, never raised; returns whether
    the call succeeded. (Cancellation is a BaseException and is not swallowed
    here.)"""
    try:
        function(*args, **kwargs)
        return True
    except Exception:
        logger.exception("Chat Console presentation error ignored (the Run is unaffected)")
        return False


def _provider_exit_code(handle: PtyProcessHandle) -> int | None:
    """The provider's own exit code, or None while it is still running (i.e. the
    backend, not the provider, will end it -- a signal status that the backend
    itself causes is never presented as the provider's exit code)."""
    if is_process_alive(handle):
        return None
    return handle.process.poll()


def _failure_text(failure: TurnFailure, console_text: str) -> str:
    base = f"Qwen native console failed ({failure.reason}): {failure.detail}"
    # The bounded console tail keeps provider-reported conditions visible to the
    # existing error classification.
    tail = console_text[-400:].strip()
    return f"{base}\n{tail}" if tail else base
