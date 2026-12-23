"""Runs one Gemini CLI chat turn (batch/headless mode) and returns a
CodexRunResult-shaped reply.

This is the Gemini analogue of codex_runner.CodexRunner / mimo_runner.MimoRunner
/ claude_runner.ClaudeRunner, kept as its own module so GeminiChatExecutor
(chat_execution.py) can delegate to it the same way the other chat executors
delegate to their runners.

Validated PNG/JPEG attachments are copied into an execution-scoped directory
inside the Workspace and announced in the prompt. Gemini receives only the
temporary Workspace-relative paths, never the canonical upload paths.

The fully augmented prompt is delivered through stdin (Provider Prompt
Transport / ARG_MAX Parity), never as a `-p <prompt>` argv element. Gemini
has no CraftCore native-resume/continuation support and receives no
CraftCore governance framing in this stage -- both remain separate,
out-of-scope technical debt.
"""

import asyncio
import json
import logging
import os
import shutil
import signal
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .agent_model_config import resolve_agent_model
from .product_run_confinement import ProductRunConfinementError, confine_provider_launch
from .vault_secret_store import GEMINI_API_KEY, VaultSecretUnavailableError, resolve_standard_secret
from .chat_execution_timeout import resolve_chat_execution_timeout_seconds
from .codex_outcome_declaration import (
    augment_prompt as augment_prompt_with_outcome,
)
from .tool_invocation_catalog import augment_prompt as augment_prompt_with_tool_catalog
from .tool_invocation_declaration import (
    ToolInvocationDeclaration,
    augment_prompt as augment_prompt_with_tool_invocation,
)
from .workspace_artifact_catalog import augment_prompt as augment_prompt_with_artifact_catalog
from .workspace_memory_catalog import augment_prompt as augment_prompt_with_memory_catalog
from .codex_runner import CodexRunResult, InvocationRecorder, ProducedArtifact
from .gemini_artifact_producer import (
    GeminiArtifactStaging,
    augment_prompt,
    cleanup_staging_directory,
    collect_declared_artifacts,
    create_staging_directory,
)
from .reconciled_turn_text import build_reconciled_turn_text, describe_declarations_only

GEMINI_EXECUTABLE = "gemini"
GEMINI_CHAT_TIMEOUT_SECONDS_ENV = "GEMINI_CHAT_TIMEOUT_SECONDS"
TAIL_LIMIT = 4000
# Gemini CLI Cancellation Process Leak Fix: how long to wait for the whole
# process group to exit after each signal before escalating, mirroring
# mimo_runner.py's own _terminate_process_group() (itself mirroring
# pty_process.py's default).
PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS = 3.0

# `gemini --help` (v0.49.0) lists --approval-mode choices as: default,
# auto_edit, yolo, plan. This batch/headless invocation has no terminal
# attached, so it can never answer an interactive approval prompt — the
# "default" mode would hang until the timeout killed it. auto_edit is the
# safest non-bypass choice available: it auto-approves file-edit actions
# (the class of action a coding chat turn is expected to make) while
# leaving the CLI's own gating in place for anything riskier than an
# edit, unlike yolo (or the -y/--yolo shorthand), which disables all
# gating outright and is explicitly disallowed for this phase — the same
# reasoning already applied to Claude's acceptEdits vs bypassPermissions.
#
# Agent Capability Parity (Managed Coding-Agent Development Environment ADR
# Revision 3, Appendix D.3/D.7): this mode stays `auto_edit`, but a
# non-interactive Gemini otherwise declines `run_shell_command`. The local
# command tool is allowed as a whole by the confined launch boundary, which
# adds `--policy=<fixed CraftCore policy file>`
# (`product_run_confinement._apply_gemini_permission_axis`) -- never here, so
# it exists only inside the confinement. Implemented from static source
# analysis of the installed CLI only; runtime verification is deferred by
# operator decision (Gemini is not executed or tested in that stage).
GEMINI_APPROVAL_MODE = "auto_edit"

# Explicit model pin, not a CLI default. The configured GEMINI_API_KEY's
# default model (gemini-3.5-flash) has a low free-tier RPD (requests-per-day)
# limit that this deployment has repeatedly exhausted during verification
# sessions (see docs/technical-debt.md TD-006). gemini-3.1-flash-lite was
# already confirmed live, in this exact environment, as a working,
# lower-cost, higher-availability alternative during TD-006's own
# resolution. Passed via `gemini`'s own documented `-m/--model` flag
# (`gemini --help`). GEMINI_MODEL is the static fallback; an operator may
# override it through the environment variable of the same name.
GEMINI_MODEL = "gemini-3.1-flash-lite"

logger = logging.getLogger("ai_platform.gemini_runner")

GEMINI_IMAGE_STAGING_PREFIX = ".gemini-images-"
GEMINI_IMAGE_INSPECTION_INSTRUCTION = (
    "You MUST inspect every image file listed below before answering. "
    "Use Gemini's file-reading capabilities to examine their visual contents."
)


@dataclass(frozen=True)
class GeminiModelSelection:
    """Managed Chat Agent Model + Reasoning Selection ADR
    (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    section 8, section 21, section 32): the Run's already-validated
    requested_model/requested_reasoning_effort, narrowed to this runner's
    own module -- mirrors CodexModelSelection's/ClaudeModelSelection's/
    QwenModelSelection's own docstrings exactly, including the same
    circular-import reason. `model is None` means Provider Default
    (section 23): falls back to the existing
    `resolve_agent_model("GEMINI_MODEL", ...)` chain unchanged.
    `reasoning_effort` is accepted for interface uniformity but never
    applied -- Discovery, 2026-09-17: `gemini --help` exposes no
    reasoning/effort flag, and the Model Catalog correctly reports an
    empty `supported_reasoning_effort_values` for every Gemini model, so
    backend validation (ADR section 20) already rejects any non-`None`
    effort before this runner is ever reached.
    """

    model: str | None
    reasoning_effort: str | None


@dataclass(frozen=True)
class GeminiJsonResult:
    reply: str | None
    is_error: bool = False
    error: str | None = None


def parse_gemini_json_result(stdout: str) -> GeminiJsonResult:
    """Extract the assistant reply from `gemini -p ... --output-format json`.

    Confirmed by a real invocation (`gemini -p "Say OK only." --output-format
    json --approval-mode auto_edit`): the CLI emits a single JSON object with
    the final assistant text under "response" (not "result", unlike Claude),
    alongside "session_id" and a "stats" usage block. No explicit error flag
    was observed in the successful shape; a top-level "error" key is checked
    defensively in case the CLI reports failures that way, but the primary
    error signal stays the process exit code (checked by the caller), the
    same as Codex/Mimo. Falls back to the raw stdout as the reply if the
    output cannot be parsed as a JSON object at all, the same tolerant
    fallback CodexRunner already applies when its own output file is empty.
    """
    stripped = stdout.strip()
    if not stripped:
        return GeminiJsonResult(reply=None)

    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return GeminiJsonResult(reply=stripped)

    if not isinstance(payload, dict):
        return GeminiJsonResult(reply=stripped)

    error_value = payload.get("error")
    if error_value:
        error_text = error_value if isinstance(error_value, str) else json.dumps(error_value)
        return GeminiJsonResult(reply=None, is_error=True, error=error_text)

    response = payload.get("response")
    reply = response if isinstance(response, str) and response else None
    return GeminiJsonResult(reply=reply)


class GeminiRunner:
    def __init__(self) -> None:
        self._timeout_seconds = resolve_chat_execution_timeout_seconds(GEMINI_CHAT_TIMEOUT_SECONDS_ENV)

    async def run_prompt_async(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str] | None = None,
        execution_mode: str = "Auto",
        # Managed Chat Agent Model + Reasoning Selection ADR section 21,
        # section 32: optional, defaults to None (Provider Default,
        # section 23 -- the existing resolve_agent_model() ENV/default
        # chain applies unchanged).
        model_selection: GeminiModelSelection | None = None,
        # Managed Chat Agent Model + Reasoning Selection ADR section 8,
        # Implementation Correction Cycle (Blocker 3): see
        # codex_runner.InvocationRecorder's own docstring for the exact
        # call-timing contract this runner honors identically.
        record_invocation: InvocationRecorder | None = None,
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")

        executable_path = shutil.which(GEMINI_EXECUTABLE)
        if executable_path is None:
            return CodexRunResult(reply="", error=f"Gemini command not found: {GEMINI_EXECUTABLE}")

        # Real Agent Artifact Producer (Gemini CLI): a server-created staging
        # directory, independent of and unrelated to the image-attachment
        # staging below (opposite direction -- files Gemini writes for the
        # user, not files the platform stages for Gemini to read).
        try:
            staging = create_staging_directory(cwd)
        except OSError:
            logger.exception("Gemini artifact staging creation failed")
            return CodexRunResult(reply="", error="Failed to create Gemini artifact staging directory.")

        staging_path: Path | None = None
        effective_prompt = prompt
        try:
            if image_paths:
                staging_path = Path(tempfile.mkdtemp(prefix=GEMINI_IMAGE_STAGING_PREFIX, dir=cwd))
                staged_paths: list[str] = []
                for index, image_path in enumerate(image_paths, start=1):
                    source = Path(image_path)
                    staged_name = f"image-{index:02d}{source.suffix.lower()}"
                    destination = staging_path / staged_name
                    shutil.copy2(source, destination)
                    staged_paths.append(destination.relative_to(cwd).as_posix())

                effective_prompt = (
                    f"{prompt}\n\n"
                    f"{GEMINI_IMAGE_INSPECTION_INSTRUCTION}\n"
                    "Image files:\n"
                    + "\n".join(f"- @{path}" for path in staged_paths)
                )

            return await self._run_gemini(
                cwd=cwd,
                executable_path=executable_path,
                prompt=effective_prompt,
                staging=staging,
                model_selection=model_selection,
                record_invocation=record_invocation,
            )
        except OSError as exc:
            return CodexRunResult(reply="", error=f"Failed to stage Gemini image attachments: {exc}")
        finally:
            if staging_path is not None:
                shutil.rmtree(staging_path, ignore_errors=True)
            # Synchronous finally cleanup cannot be interrupted by the same
            # asyncio cancellation propagated from the awaited run -- mirrors
            # codex_runner.py's/mimo_runner.py's identical comment/structure,
            # the precedent this staging lifecycle follows.
            cleanup_staging_directory(staging)

    async def _run_gemini(
        self,
        *,
        cwd: Path,
        executable_path: str,
        prompt: str,
        staging: GeminiArtifactStaging,
        model_selection: GeminiModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
    ) -> CodexRunResult:
        # No workspace/dir flag: like Claude (and unlike Codex's --cd and
        # Mimo's --dir), Gemini has no primary-working-directory flag in
        # `gemini --help` (only --include-directories for *additional*
        # directories) — it relies on the process cwd, set below via
        # Popen(cwd=...), the same way the bare interactive Runtime launch
        # does in gemini_terminal_adapter.py.
        # Chat Run Outcome Foundation Phase 4 (Gemini CLI Parity): the
        # producedartifact instruction is composed first (inner), the
        # chatrunoutcome instruction wraps it (outer) -- exactly mirroring
        # codex_runner.py's/claude_runner.py's/mimo_runner.py's own
        # augment_prompt_with_outcome(augment_prompt(...)) composition.
        augmented_prompt = augment_prompt_with_outcome(
            augment_prompt_with_memory_catalog(
                augment_prompt_with_artifact_catalog(
                    augment_prompt_with_tool_catalog(
                        augment_prompt_with_tool_invocation(
                            augment_prompt(prompt, staging.path), tool_result_continuation=False
                        )
                    ),
                    workspace_path=str(cwd),
                ),
                workspace_path=str(cwd),
            )
        )
        # Managed Chat Agent Model + Reasoning Selection ADR section 21
        # item 1, section 32: an explicit model_selection.model always
        # takes precedence over resolve_agent_model()'s ENV/default chain
        # -- it is never additionally consulted for this Run.
        invoked_model = (
            model_selection.model
            if model_selection is not None and model_selection.model is not None
            else resolve_agent_model("GEMINI_MODEL", GEMINI_MODEL)
        )
        # See GeminiModelSelection's own docstring: no reasoning/effort
        # mechanism exists for Gemini CLI today.
        invoked_reasoning_effort = None
        command = [
            executable_path,
            # Provider Prompt Transport / ARG_MAX Parity (Implementation,
            # 2026-09-12): no `-p <prompt>` here -- `augmented_prompt` can
            # exceed Linux's per-argument execve() limit (MAX_ARG_STRLEN)
            # for a managed-machine working role, exactly like the
            # already-fixed Codex incident ("fix: pass Codex prompts
            # through stdin", eafeecd). The installed Gemini CLI's own
            # bundled source (Discovery, 2026-09-12) confirms this exact
            # subprocess shape (piped, non-TTY stdin/stdout) always
            # resolves to headless/non-interactive mode on its own
            # (`isHeadlessMode()` returns true whenever stdin or stdout is
            # not a TTY, independent of `-p`/positional presence), and its
            # non-interactive body unconditionally reads and uses stdin as
            # the prompt when it is not a TTY -- so the prompt travels
            # through stdin (communicate(input=...) below) instead. `-p`
            # is a value-taking flag; it is dropped entirely, not left with
            # an empty value, since Gemini's own positional/`-p` prompt
            # argument is optional whenever stdin is piped.
            "--output-format",
            "json",
            "--model",
            invoked_model,
            "--approval-mode",
            GEMINI_APPROVAL_MODE,
            # Gemini CLI Trusted Workspace fix (TD-007): a Workspace path other
            # than this deployment's own default (already present in
            # ~/.gemini/trustedFolders.json) is untrusted by default, which
            # silently overrides --approval-mode back to the fully
            # interactive "default" mode and then fails headless execution
            # outright (confirmed live: exit code 55, "Gemini CLI is not
            # running in a trusted directory"). --skip-trust is the CLI's
            # own documented headless/automated-environment answer to
            # exactly this -- scoped to this one subprocess invocation only,
            # it does not touch ~/.gemini/trustedFolders.json, does not set
            # any global/session environment variable, and does not change
            # --approval-mode itself: auto_edit remains the only auto-approved
            # action class, unchanged.
            "--skip-trust",
        ]
        executor_started_at = datetime.now(timezone.utc)

        # Secure Credentials Vault Foundation Phase 1 ADR §5.8.2: resolve
        # the canonical Gemini Standard Secret server-side (Vault first,
        # transitional env fallback only when no Vault record exists) and
        # place it in a LOCAL copy of the environment handed to this one
        # child via `base_env` -- never in the backend's own `os.environ`.
        # When nothing is configured the CLI launches exactly as before
        # (it may use its own non-key authentication). A stored-but-
        # unresolvable record fails this run closed (§5.8.3) rather than
        # letting a stale legacy value through.
        try:
            gemini_api_key = await resolve_standard_secret(GEMINI_API_KEY, env_var="GEMINI_API_KEY")
        except VaultSecretUnavailableError:
            return self._build_result(
                reply="",
                error="The stored Gemini API Key could not be resolved for Gemini CLI.",
                executor_started_at=executor_started_at,
            )
        launch_env = dict(os.environ)
        if gemini_api_key:
            launch_env["GEMINI_API_KEY"] = gemini_api_key

        process: asyncio.subprocess.Process | None = None
        communicate_task: asyncio.Task[tuple[bytes, bytes]] | None = None
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # SS12.5: confined common launch boundary, or fail closed.
        try:
            launch = confine_provider_launch(
                command, workspace_path=cwd, provider="gemini", base_env=launch_env
            )
        except (OSError, ProductRunConfinementError) as exc:
            # Managed Chat Agent Model + Reasoning Selection ADR section 26
            # Case A1: confinement failed before the process-launch attempt
            # boundary was ever reached -- invoked_* stays None.
            return self._build_result(
                reply="",
                error=f"Failed to start Gemini: {exc}",
                executor_started_at=executor_started_at,
            )

        # Managed Chat Agent Model + Reasoning Selection ADR section 8,
        # Implementation Correction Cycle (Blocker 3): `launch` is the
        # exact, final invocation about to be handed to the subprocess-
        # creation layer -- durably record invoked_* here, before
        # create_subprocess_exec is ever called.
        if record_invocation is not None:
            await record_invocation(invoked_model, invoked_reasoning_effort)

        try:
            # Gemini CLI Cancellation Process Leak Fix: start_new_session=True
            # is required, not optional. Live browser verification confirmed
            # empirically that `gemini -p ...` spawns its own real child node
            # process (visible as a separate PID in the process tree, not
            # merely a shebang re-exec), sharing its parent's process group by
            # default. A bare process.kill() on the tracked gemini PID leaves
            # that child alive, reparented to init, able to keep running (and
            # keep calling the real model, keep burning API quota) entirely
            # outside the platform's knowledge after both a cancellation and a
            # timeout -- confirmed live: the child survived a `POST
            # /api/chat/runs/{id}/cancel` that the backend logged as
            # successful, and had to be killed manually. This is the same
            # .mimocode orphaning risk mimo_runner.py already fixed;
            # start_new_session=True makes this process (and its child, which
            # inherits it) the leader of its own new process group, so
            # termination can reach both via os.killpg, mirroring
            # mimo_runner.py's own _terminate_process_group() exactly.
            process = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                # Provider Prompt Transport / ARG_MAX Parity: the prompt
                # now travels through stdin, not argv (see the
                # command-construction comment above).
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            # Gemini Timeout Error Detail Preservation: communicate() is
            # wrapped in its own Task and awaited via asyncio.wait() (not
            # asyncio.wait_for()) so that a timeout does not cancel it --
            # confirmed empirically that a cancelled communicate() loses
            # whatever it had already buffered, rather than returning it
            # (its internal read task can be torn down mid-flight, after
            # already draining the buffer it was about to hand back). The
            # still-running task is instead recovered in the
            # asyncio.TimeoutError branch below, once the process is dead
            # and its pipes have closed. The happy path's own await point
            # (further below) is unaffected: on success this behaves
            # exactly like the previous `await asyncio.wait_for(process.
            # communicate(), timeout=...)`.
            communicate_task = asyncio.ensure_future(
                process.communicate(input=augmented_prompt.encode("utf-8"))
            )
            done, _pending = await asyncio.wait({communicate_task}, timeout=self._timeout_seconds)
            if communicate_task not in done:
                raise asyncio.TimeoutError
            stdout_bytes, stderr_bytes = communicate_task.result()
        except asyncio.TimeoutError:
            # Reuses the same process-group termination cancellation now
            # needs (below): a bare process.kill() here would only ever
            # reach the tracked gemini/node PID, leaving its spawned child
            # running past a timeout exactly as it would past a
            # cancellation -- the same risk, just on a different trigger.
            stdout_bytes, stderr_bytes = await _terminate_and_drain(process, communicate_task)
            stdout = stdout_bytes.decode(errors="replace").strip()
            stderr = stderr_bytes.decode(errors="replace").strip()
            error = f"Gemini timed out after {self._timeout_seconds} seconds."
            details = stderr or stdout
            if details:
                error = f"{error}\nDetails:\n{details}"
            return self._build_result(
                reply="",
                error=error,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
                timed_out=True,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )
        except asyncio.CancelledError:
            # Kills the whole process group (gemini + its spawned child),
            # not only the tracked parent PID -- see the start_new_session
            # comment above. Shielded so a second cancellation arriving
            # while this cleanup is in flight cannot abandon it before the
            # process group is actually confirmed gone. The abandoned
            # communicate_task is cancelled too (best-effort, never
            # awaited) purely so it does not linger as a dangling pending
            # task once this coroutine itself is torn down.
            if communicate_task is not None and not communicate_task.done():
                communicate_task.cancel()
            await asyncio.shield(_terminate_process_group(process))
            raise
        except OSError as exc:
            # Case A2: the launch attempt was made (invoked_* already
            # durably recorded above) but process creation itself failed.
            return self._build_result(
                reply="",
                error=f"Failed to start Gemini: {exc}",
                executor_started_at=executor_started_at,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        stdout = stdout_bytes.decode(errors="replace").strip()
        stderr = stderr_bytes.decode(errors="replace").strip()

        if process.returncode != 0:
            details = stderr or stdout or f"Gemini exited with code {process.returncode}."
            return self._build_result(
                reply="",
                error=details,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        parsed = parse_gemini_json_result(stdout)
        if parsed.is_error:
            return self._build_result(
                reply="",
                error=parsed.error,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        if not parsed.reply:
            return self._build_result(
                reply="",
                error="Gemini completed without any text output.",
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        # Real Agent Artifact Producer (Gemini CLI): parsed only on this
        # successful-reply path, after the empty-output check above --
        # mirroring codex_runner.py's/claude_runner.py's/mimo_runner.py's own
        # ordering. The try/except around collect_declared_artifacts() is
        # mandatory, not optional: it is the exact mechanism that keeps an
        # unexpected collection failure (an OS-level read error, an
        # unexpected fstat result, or any other exception not already
        # handled inside collect_declared_artifacts itself) from propagating
        # and failing an otherwise-successful Gemini Chat Run.
        # Role Completion Reporting Epilogue ADR SS6.4/SS6.10: Gemini CLI's
        # `--output-format json` result already resolves to ONE assembled
        # text field per turn (`parsed.reply`), so it is itself already
        # the turn's one Normalized Provider Text Event -- reused here as a
        # singleton-event list purely so the shared symptom-A fix
        # (declaration-only replies must never surface as "Gemini completed
        # without a response.") applies identically across providers.
        reconciled = build_reconciled_turn_text([parsed.reply])
        try:
            collected = collect_declared_artifacts(
                staging, reconciled.produced_artifact_declarations
            )
        except Exception:
            logger.exception("Gemini artifact staging processing failed")
            collected = []
        produced_artifacts = [
            ProducedArtifact(filename=item.filename, mime_type=item.mime_type, content=item.content)
            for item in collected
        ]

        if reconciled.status == "declarations_only":
            reply_text = describe_declarations_only(
                "Gemini", reconciled, [item.filename for item in collected]
            )
        else:
            # "truly_empty" cannot occur here (parsed.reply was already
            # confirmed non-empty above); "has_text" uses the reconciled
            # prose directly.
            reply_text = reconciled.text or "Gemini completed without a response."

        return self._build_result(
            reply=reply_text,
            exit_code=process.returncode,
            stdout=stdout,
            stderr=stderr,
            executor_started_at=executor_started_at,
            produced_artifacts=produced_artifacts,
            outcome=reconciled.outcome,
            outcome_summary=reconciled.outcome_summary,
            tool_invocations=reconciled.tool_invocation_declarations,
            reconciled_text_status=reconciled.status,
            invoked_model=invoked_model,
            invoked_reasoning_effort=invoked_reasoning_effort,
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
        reconciled_text_status=None,
        invoked_model: str | None = None,
        invoked_reasoning_effort: str | None = None,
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
            reconciled_text_status=reconciled_text_status,
            invoked_model=invoked_model,
            invoked_reasoning_effort=invoked_reasoning_effort,
        )


async def _terminate_process_group(
    process: asyncio.subprocess.Process, timeout_seconds: float = PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS
) -> None:
    """Terminate the whole process group `process` was started in.

    Mirrors mimo_runner.py's own _terminate_process_group() (itself mirroring
    pty_process.py's terminate_pty_process()/_signal_process_group()) almost
    exactly: SIGTERM, wait, escalate to SIGKILL only if the group is still
    alive. Requires the caller to have started `process` with
    start_new_session=True -- without that, `process.pid` is not a process
    group leader and os.getpgid()/os.killpg() would only ever affect whatever
    group the process happened to inherit.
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


DRAIN_AFTER_TIMEOUT_SECONDS = 5.0


async def _terminate_and_drain(
    process: asyncio.subprocess.Process,
    communicate_task: asyncio.Task[tuple[bytes, bytes]] | None,
    drain_timeout_seconds: float = DRAIN_AFTER_TIMEOUT_SECONDS,
) -> tuple[bytes, bytes]:
    """After a chat-execution timeout, terminate the process group and
    recover whatever stdout/stderr Gemini CLI had already written before
    being killed (for example a "RATE_LIMIT_EXCEEDED" diagnostic on
    stderr, written seconds before the platform's own timeout fires).

    `communicate_task` must be the still-running (never cancelled) Task
    wrapping the original `process.communicate()` call -- cancelling it
    first and re-reading `process.stdout`/`process.stderr` afterward does
    not work: a cancelled communicate() can lose its already-buffered
    read without returning it (confirmed empirically, not assumed).
    Once the process is confirmed dead by _terminate_process_group(), its
    pipes close and the still-pending task finishes on its own almost
    immediately; this only waits for that natural completion, bounded by
    `drain_timeout_seconds` as a safety margin, never blocking longer.

    Best-effort and defensive: any failure to terminate or drain returns
    empty bytes rather than raising, so a diagnostics-recovery problem can
    only ever fall back to the previous (generic, detail-free) timeout
    behavior, never turn a safe timeout into an unhandled exception.
    """
    await _terminate_process_group(process)

    if communicate_task is None:
        return b"", b""

    try:
        return await asyncio.wait_for(communicate_task, timeout=drain_timeout_seconds)
    except Exception:
        if not communicate_task.done():
            communicate_task.cancel()
        return b"", b""


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _signal_process_group(pgid: int, sig: int) -> None:
    """Swallows ProcessLookupError: the group may already be gone by the
    time this is called, the same tolerance mimo_runner.py's own
    _signal_process_group() already applies.
    """
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _tail(value: str, limit: int = TAIL_LIMIT) -> str:
    if len(value) <= limit:
        return value
    return value[-limit:]
