"""Runs one Mimo CLI chat turn and returns a CodexRunResult-shaped reply.

This is the Mimo analogue of codex_runner.CodexRunner, kept as its own module
so MimoChatExecutor (chat_execution.py) can delegate to it the same way
CodexChatExecutor delegates to CodexRunner. mimo-code's "mimo-auto" provider
is a chat_executor in agent_registry.py, so this runner is reachable through
normal chat creation whenever Mimo is installed and authenticated.

Artifact output is supported through a Mimo-owned staging directory (Real
Agent Artifact Producer Phase 3 -- MiMo Code), structurally parallel to, but
independent of, codex_runner.py's and claude_runner.py's own staging.
"""

import asyncio
import json
import logging
import os
import shutil
import signal
from datetime import datetime, timezone
from pathlib import Path

from .chat_execution_timeout import resolve_chat_execution_timeout_seconds
from .product_run_confinement import ProductRunConfinementError, confine_provider_launch
from .codex_outcome_declaration import (
    augment_prompt as augment_prompt_with_outcome,
    parse_outcome_declaration,
)
from .tool_invocation_catalog import augment_prompt as augment_prompt_with_tool_catalog
from .tool_invocation_declaration import (
    ToolInvocationDeclaration,
    augment_prompt as augment_prompt_with_tool_invocation,
    parse_tool_invocation_declarations,
)
from .workspace_artifact_catalog import augment_prompt as augment_prompt_with_artifact_catalog
from .codex_runner import CodexRunResult, ProducedArtifact
from .mimo_artifact_producer import (
    MimoArtifactStaging,
    augment_prompt,
    cleanup_staging_directory,
    collect_declared_artifacts,
    create_staging_directory,
    parse_declarations,
)

MIMO_EXECUTABLE = "mimo"
MIMO_CHAT_TIMEOUT_SECONDS_ENV = "MIMO_CHAT_TIMEOUT_SECONDS"
TAIL_LIMIT = 4000
# Chat Run Cancellation Foundation Phase 1: how long to wait for the whole
# process group to exit after each signal before escalating, mirroring
# pty_process.py's own default.
PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS = 3.0

logger = logging.getLogger("ai_platform.mimo_runner")


class MimoRunner:
    def __init__(self) -> None:
        self._timeout_seconds = resolve_chat_execution_timeout_seconds(MIMO_CHAT_TIMEOUT_SECONDS_ENV)

    async def run_prompt_async(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str] | None = None,
        execution_mode: str = "Auto",
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")

        try:
            staging = create_staging_directory(cwd)
        except OSError:
            logger.exception("Mimo artifact staging creation failed")
            return CodexRunResult(reply="", error="Failed to create Mimo artifact staging directory.")

        try:
            return await self._run_prompt_with_staging(
                cwd=cwd,
                prompt=prompt,
                staging=staging,
                image_paths=image_paths,
                execution_mode=execution_mode,
            )
        finally:
            # Synchronous finally cleanup cannot be interrupted by the same
            # asyncio cancellation propagated from the awaited run -- see
            # claude_runner.py's identical comment/structure, the precedent
            # this staging lifecycle mirrors.
            cleanup_staging_directory(staging)

    async def _run_prompt_with_staging(
        self,
        *,
        cwd: Path,
        prompt: str,
        staging: MimoArtifactStaging,
        image_paths: list[str] | None,
        execution_mode: str,
    ) -> CodexRunResult:
        executable_path = shutil.which(MIMO_EXECUTABLE)
        if executable_path is None:
            return CodexRunResult(reply="", error=f"Mimo command not found: {MIMO_EXECUTABLE}")

        # Real Agent Artifact Producer Phase 3 (MiMo Code) SS10: the
        # producedartifact instruction is composed first (inner), the
        # chatrunoutcome instruction wraps it (outer) -- exactly mirroring
        # codex_runner.py's/claude_runner.py's own
        # augment_prompt_with_outcome(augment_prompt(prompt, staging.path))
        # composition.
        command = [
            executable_path,
            "run",
            augment_prompt_with_outcome(
                augment_prompt_with_artifact_catalog(
                    augment_prompt_with_tool_catalog(
                        augment_prompt_with_tool_invocation(
                            augment_prompt(prompt, staging.path), tool_result_continuation=False
                        )
                    ),
                    workspace_path=str(cwd),
                )
            ),
            "--dir",
            str(cwd),
            "--format",
            "json",
        ]
        # `mimo run --help` documents `-f, --file` as a real, repeatable
        # "file(s) to attach to message" flag (verified: Mimo can actually
        # see and describe the attached image's content, not just the
        # path). This mirrors CodexRunner's `--image` handling: only
        # already-validated image paths are attached here, never arbitrary
        # or client-supplied paths.
        for image_path in image_paths or []:
            command.extend(["--file", image_path])
        executor_started_at = datetime.now(timezone.utc)

        process: asyncio.subprocess.Process | None = None
        try:
            # Chat Run Cancellation Foundation Phase 1: start_new_session=True
            # is required, not optional. Discovery confirmed empirically that
            # `mimo run` spawns .mimocode as a direct child (via the mimo CLI's
            # own synchronous, non-detached childProcess.spawnSync), sharing
            # its parent's process group by default. Killing only the tracked
            # mimo/node PID leaves .mimocode alive, reparented to init, and
            # able to keep running (and keep calling the real model, keep
            # touching the workspace) to completion, entirely outside the
            # platform's knowledge -- see
            # docs/decisions/chat-run-cancellation-foundation-phase1-adr.md
            # section 9. start_new_session=True makes this process (and
            # .mimocode, which inherits it) the leader of its own new
            # process group, so a future cancellation can reach both via
            # os.killpg -- the same fix already proven for PTY Runtime in
            # pty_process.py.
            # Generated Product Root & CraftCore Platform Self-Protection
            # ADR SS12.5: confined common launch boundary, or fail closed.
            launch = confine_provider_launch(command, workspace_path=cwd, provider="mimo")
            process = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            # Reuses the same process-group termination this module now
            # needs for cancellation (below): a bare process.kill() here
            # would only ever reach the tracked mimo/node PID, leaving
            # .mimocode running past a timeout exactly as it would past a
            # cancellation -- the same risk, just on a different trigger.
            await _terminate_process_group(process)
            return self._build_result(
                reply="",
                error=f"Mimo timed out after {self._timeout_seconds} seconds.",
                executor_started_at=executor_started_at,
                timed_out=True,
            )
        except asyncio.CancelledError:
            # Kills the whole process group (mimo + .mimocode), not only
            # the tracked parent PID -- see the start_new_session comment
            # above. Shielded so a second cancellation arriving while this
            # cleanup is in flight cannot abandon it before the process
            # group is actually confirmed gone.
            await asyncio.shield(_terminate_process_group(process))
            raise
        except (OSError, ProductRunConfinementError) as exc:
            return self._build_result(
                reply="",
                error=f"Failed to start Mimo: {exc}",
                executor_started_at=executor_started_at,
            )

        stdout = stdout_bytes.decode(errors="replace").strip()
        stderr = stderr_bytes.decode(errors="replace").strip()

        if process.returncode != 0:
            details = stderr or stdout or f"Mimo exited with code {process.returncode}."
            return self._build_result(
                reply="",
                error=details,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
            )

        reply = parse_mimo_text_events(stdout)
        if reply is None:
            return self._build_result(
                reply="",
                error="Mimo completed without any text output.",
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
            )

        # Real Agent Artifact Producer Phase 3 (MiMo Code) SS10: parsed
        # first, on this successful-reply path, before Outcome parsing --
        # mirroring codex_runner.py's/claude_runner.py's own ordering. The
        # try/except around collect_declared_artifacts() is mandatory, not
        # optional: it is the exact mechanism that keeps an unexpected
        # collection failure (an OS-level read error, an unexpected fstat
        # result, or any other exception not already handled inside
        # collect_declared_artifacts itself) from propagating and failing
        # an otherwise-successful Mimo Chat Run.
        reply, declarations = parse_declarations(reply)
        try:
            collected = collect_declared_artifacts(staging, declarations)
        except Exception:
            logger.exception("Mimo artifact staging processing failed")
            collected = []
        produced_artifacts = [
            ProducedArtifact(filename=item.filename, mime_type=item.mime_type, content=item.content)
            for item in collected
        ]

        # Agent Tool Invocation Foundation: parsed after ProducedArtifact
        # stripping, before Outcome stripping -- same reasoning as
        # codex_runner.py/claude_runner.py.
        reply, tool_invocations = parse_tool_invocation_declarations(reply)

        # Chat Run Outcome Foundation Phase 3 (MiMo Code Parity): parsed
        # only on this successful-reply path, after ProducedArtifact
        # stripping -- the same order codex_runner.py/claude_runner.py
        # already use. A missing or malformed declaration degrades to
        # outcome=None here -- it never raises and never changes
        # exit_code/error, so it can never turn this successful run into a
        # failure.
        reply, outcome, outcome_summary = parse_outcome_declaration(reply)

        return self._build_result(
            reply=reply,
            exit_code=process.returncode,
            stdout=stdout,
            stderr=stderr,
            executor_started_at=executor_started_at,
            produced_artifacts=produced_artifacts,
            outcome=outcome,
            outcome_summary=outcome_summary,
            tool_invocations=tool_invocations,
        )

    def _build_result(
        self,
        *,
        reply: str,
        error: str | None = None,
        exit_code: int | None = None,
        stdout: str = "",
        stderr: str = "",
        executor_started_at: datetime,
        timed_out: bool = False,
        produced_artifacts: list[ProducedArtifact] | None = None,
        outcome: str | None = None,
        outcome_summary: str | None = None,
        tool_invocations: list[ToolInvocationDeclaration] | None = None,
    ) -> CodexRunResult:
        executor_completed_at = datetime.now(timezone.utc)
        duration_ms = round((executor_completed_at - executor_started_at).total_seconds() * 1000)
        return CodexRunResult(
            reply=reply,
            error=error,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            executor_started_at=executor_started_at,
            executor_completed_at=executor_completed_at,
            executor_duration_ms=duration_ms,
            executor_timeout_seconds=self._timeout_seconds,
            executor_timed_out=timed_out,
            stdout_tail=_tail(stdout),
            stderr_tail=_tail(stderr),
            produced_artifacts=produced_artifacts,
            outcome=outcome,
            outcome_summary=outcome_summary,
            tool_invocations=tool_invocations,
        )


async def _terminate_process_group(
    process: asyncio.subprocess.Process, timeout_seconds: float = PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS
) -> None:
    """Terminate the whole process group `process` was started in.

    Mirrors pty_process.py's terminate_pty_process()/_signal_process_group()
    almost exactly (SIGTERM, wait, escalate to SIGKILL only if the group is
    still alive), adapted from a subprocess.Popen handle to an
    asyncio.subprocess.Process. Requires the caller to have started `process`
    with start_new_session=True -- without that, `process.pid` is not a
    process group leader and os.getpgid()/os.killpg() would only ever affect
    whatever group the process happened to inherit.
    """
    if process.returncode is not None:
        return

    try:
        pgid = os.getpgid(process.pid)
    except ProcessLookupError:
        return

    _signal_process_group(pgid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        pass

    if _process_group_alive(pgid):
        _signal_process_group(pgid, signal.SIGKILL)
        try:
            await asyncio.wait_for(process.wait(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            pass


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _signal_process_group(pgid: int, sig: int) -> None:
    """Swallows ProcessLookupError: the group may already be gone by the
    time this is called, the same tolerance pty_process.py's own
    _signal_process_group() already applies.
    """
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def parse_mimo_text_events(stdout: str) -> str | None:
    """Extract the assistant reply from Mimo's line-delimited JSON event stream.

    Tolerates blank lines and lines that are not valid JSON (or not a JSON
    object) by skipping them, ignores non-"text" events such as step_start
    and step_finish, and combines every text event's "text" field in order.
    Returns None if no text event was found so callers can fail clearly
    instead of returning an empty reply.
    """
    texts: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "text":
            continue
        text = _extract_event_text(event)
        if text:
            texts.append(text)
    if not texts:
        return None
    return "".join(texts)


def _extract_event_text(event: dict) -> str | None:
    """Real Mimo output nests the text in event["part"]["text"]; this also
    tolerates a flat event["text"] shape in case that ever changes.
    """
    text = event.get("text")
    if isinstance(text, str) and text:
        return text
    part = event.get("part")
    if isinstance(part, dict):
        part_text = part.get("text")
        if isinstance(part_text, str) and part_text:
            return part_text
    return None


def _tail(value: str, limit: int = TAIL_LIMIT) -> str:
    if len(value) <= limit:
        return value
    return value[-limit:]
