import asyncio
import json
import logging
import os
import shlex
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .product_run_confinement import (
    ProductRunConfinementError,
    codex_run_output_path,
    confine_provider_launch,
)
from .codex_artifact_producer import (
    CodexArtifactStaging,
    augment_prompt,
    cleanup_staging_directory,
    collect_declared_artifacts,
    create_staging_directory,
)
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
from .chat_execution_timeout import resolve_chat_execution_timeout_seconds
from .role_execution import GovernanceSnapshot, apply_governance_framing
from .reconciled_turn_text import ReconciledTurnTextStatus, build_reconciled_turn_text, describe_declarations_only


TAIL_LIMIT = 4000
GIT_COMMAND_TIMEOUT_SECONDS = 10
CODEX_TIMEOUT_SECONDS_ENV = "CODEX_TIMEOUT_SECONDS"
# Execution Continuity Foundation Phase 2 (docs/decisions/
# execution-continuity-foundation-adr.md section 4.2): the immutable
# provider identity CodexRunResult.native_session_provider is stamped
# with, matching chat_runs.native_session_provider's closed value set.
NATIVE_SESSION_PROVIDER = "codex"
EXECUTION_MODE_MODEL_ENV = {
    "Best": "CODEX_EXECUTION_MODE_BEST_MODEL",
    "Economy": "CODEX_EXECUTION_MODE_ECONOMY_MODEL",
    "Fast": "CODEX_EXECUTION_MODE_FAST_MODEL",
}
logger = logging.getLogger("ai_platform.codex_runner")

# Managed Chat Agent Model + Reasoning Selection ADR
# (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
# section 8): Implementation Correction Cycle (Independent Review Blocker
# 3). The narrow persistence-hook contract shared by all four in-scope
# runners (codex_runner.py/claude_runner.py/qwen_code_runner.py/
# gemini_runner.py). A caller (main.py) binds this to the exact Run's
# `chat_store.record_chat_run_invocation()` before invoking the runner.
# Each runner MUST call it with the exact (invoked_model,
# invoked_reasoning_effort) it has just resolved and built into the
# concrete provider invocation, IMMEDIATELY before handing that
# invocation to the subprocess-creation layer -- never earlier (before
# the invocation is actually built) and never later (after
# create_subprocess_exec, when a raised/cancelled launch could lose the
# call entirely). If the awaited call raises, the runner MUST NOT attempt
# process creation -- the exception propagates as a genuine pre-launch
# failure instead.
InvocationRecorder = Callable[[str | None, str | None], Awaitable[None]]


@dataclass(frozen=True)
class GitSnapshot:
    status_short: str = ""
    diff_stat: str = ""
    changed_files: list[str] | None = None


@dataclass(frozen=True)
class CodexContinuationRequest:
    """Execution Continuity Foundation Phase 2: the smallest input this
    runner needs to invoke `codex exec ... resume` instead of a fresh
    invocation. Deliberately narrower than chat_execution.ChatContinuationRequest
    (which also carries native_session_provider, meaningful at the
    executor-selection layer) -- at this layer the provider is implied by
    CodexRunner itself, and defining a second, codex_runner-local type
    here avoids codex_runner.py importing from chat_execution.py, which
    already imports from codex_runner.py.
    """

    native_session_id: str


@dataclass(frozen=True)
class CodexModelSelection:
    """Managed Chat Agent Model + Reasoning Selection ADR
    (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    section 8, section 21): the Run's already-validated
    requested_model/requested_reasoning_effort, narrowed to this runner's
    own module -- mirrors CodexContinuationRequest's own docstring exactly,
    including the same reason for not importing
    chat_execution.ChatModelSelection here instead (avoids the circular
    import: chat_execution.py already imports from this module).
    `model is None` means Provider Default (section 23): this runner falls
    back to its existing `_resolve_execution_mode()`/
    `EXECUTION_MODE_MODEL_ENV` chain unchanged.
    """

    model: str | None
    reasoning_effort: str | None


@dataclass(frozen=True)
class ProducedArtifact:
    """A single artifact an executor explicitly declares it produced.

    Part of the generic Artifact production contract (Artifacts Foundation
    Phase 1): an executor populates this itself, from its own knowledge of
    what it produced — never inferred by the platform scanning a git diff.
    working_tree_changed/git_changed_files_after below remain a separate,
    Codex-only diagnostic/approval signal; they are not an artifact source
    and this dataclass is never derived from them. Codex is the first real
    executor to populate this contract; other agents remain independent.
    """

    filename: str
    mime_type: str
    content: bytes


@dataclass(frozen=True)
class CodexRunResult:
    reply: str
    error: str | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    executor_started_at: datetime | None = None
    executor_completed_at: datetime | None = None
    executor_duration_ms: int | None = None
    executor_timeout_seconds: int | None = None
    executor_timed_out: bool = False
    stdout_tail: str = ""
    stderr_tail: str = ""
    git_status_before: str = ""
    git_diff_stat_before: str = ""
    git_changed_files_before: list[str] | None = None
    git_status_after: str = ""
    git_diff_stat_after: str = ""
    git_changed_files_after: list[str] | None = None
    working_tree_changed: bool = False
    changed_after_failure: bool = False
    requested_execution_mode: str = "Auto"
    resolved_codex_behavior: str = "auto"
    codex_model_flag_applied: bool = False
    codex_model: str | None = None
    execution_mode_fallback_reason: str | None = None
    # Managed Chat Agent Model + Reasoning Selection ADR section 8 (Level
    # 2): the exact model/effort this runner actually attempted to pass
    # at the process-launch attempt boundary, regardless of the eventual
    # outcome. `None` only when the process-launch attempt was never
    # reached at all (a pre-invocation failure, ADR section 26 Case A1) --
    # never a proxy for launch success. Shared across all four in-scope
    # runners' results, exactly like every other field on this dataclass.
    invoked_model: str | None = None
    invoked_reasoning_effort: str | None = None
    produced_artifacts: list[ProducedArtifact] | None = None
    # Chat Run Outcome Foundation Phase 1
    # (docs/decisions/chat-run-outcome-foundation-phase1-adr.md): Codex-only,
    # populated only on the successful-reply path in
    # _run_prompt_with_staging below. Every other runner constructs
    # CodexRunResult without these kwargs, so they default to None there --
    # no other runner file needs to change for the Codex-only boundary to
    # hold.
    outcome: str | None = None
    outcome_summary: str | None = None
    # Agent Tool Invocation Foundation (docs/decisions/
    # agent-tool-invocation-foundation-adr.md SS5.2): populated only on the
    # successful-reply path, after ProducedArtifact/Outcome stripping,
    # exactly like `outcome` above -- absent (None) for every runner/path
    # that never calls parse_tool_invocation_declarations().
    tool_invocations: list[ToolInvocationDeclaration] | None = None
    # Execution Continuity Foundation Phase 2 (docs/decisions/
    # execution-continuity-foundation-adr.md section 4.2): captured from
    # the Codex CLI's own `--json` event stream (the "thread.started"
    # event's `thread_id` field -- never the on-disk rollout format),
    # attempted on both the successful-reply path and the non-zero-exit
    # path below, since Codex can emit thread.started before a later
    # failure. A missing or malformed event degrades to None here --
    # never raises and never turns an otherwise successful reply into a
    # failure. native_session_provider is set only together with
    # native_session_id, exactly like the ADR requires of the persisted
    # chat_runs columns.
    native_session_id: str | None = None
    native_session_provider: str | None = None
    # Role Completion Reporting Epilogue
    # (docs/decisions/role-completion-reporting-epilogue-adr.md SS6.10):
    # the Reconciled Turn Text status of this turn's `reply` on the
    # successful-reply path -- distinguishes a genuinely empty provider
    # turn ("truly_empty") from a turn that emitted only valid structural
    # declarations ("declarations_only") from an ordinary prose reply
    # ("has_text"). None for every runner/path that has not been updated to
    # populate it (e.g. a raised/timeout/error path, or a runner not yet
    # migrated to the Reconciled Turn Text contract) -- callers MUST treat
    # None as "unknown; fall back to a plain reply-emptiness check", never
    # as "truly_empty".
    reconciled_text_status: ReconciledTurnTextStatus | None = None
    # Session-Scoped Stable Instruction Delivery ADR SS5.8/SS5.10: set only
    # by the Claude runner. `instruction_delivery_error` is the pre-provider
    # "the stable instructions could not be delivered" outcome (the provider
    # was never invoked); `provider_usage` is the machine-readable usage/cost
    # evidence the provider reported for this turn, where available. None for
    # every other runner/path.
    instruction_delivery_error: str | None = None
    provider_usage: dict | None = None
    # Size (characters) of the conversation/user input actually sent to the
    # provider this turn -- the before/after economics signal (ADR SS11.2).
    conversation_input_chars: int | None = None
    # Chat Console ADR SS19/SS20 (native_console only; None for every other
    # runner): HOW the provider process ended, so an exit code is never
    # misread. `backend_after_completion` = the completion barrier was
    # verified and the backend ended the process (no provider exit code
    # exists); `provider_exit` = the process ended on its own (real exit code
    # recorded); `provider_exit_after_completion` = it ended on its own after
    # the barrier; `backend_after_failure` / `backend_timeout` = the backend
    # ended it after a fail-closed outcome / the deadline. Diagnostic only
    # (log + tests); not persisted -- there is no column for it.
    provider_termination: str | None = None


@dataclass(frozen=True)
class CodexExecutionModeResolution:
    requested_mode: str
    resolved_behavior: str
    model_flag_applied: bool = False
    model: str | None = None
    fallback_reason: str | None = None


class CodexRunner:
    def __init__(self) -> None:
        self._command = os.getenv("CODEX_COMMAND", "codex")
        self._timeout_seconds = resolve_chat_execution_timeout_seconds(CODEX_TIMEOUT_SECONDS_ENV)

    async def run_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str] | None = None,
        execution_mode: str = "Auto",
        continuation: CodexContinuationRequest | None = None,
        # Role Execution Foundation (docs/decisions/
        # role-execution-foundation-adr.md SS3.6): optional, defaults to
        # None so every existing call site keeps its current behavior
        # unchanged. When provided and carrying a role, wraps the fully
        # augmented prompt in the [CraftCore Governance]/[User Task]
        # framing right before command construction -- see
        # _run_prompt_with_staging.
        governance: GovernanceSnapshot | None = None,
        # Managed Chat Agent Model + Reasoning Selection ADR section 21:
        # optional, defaults to None so every existing call site keeps
        # today's execution_mode/EXECUTION_MODE_MODEL_ENV behavior
        # unchanged (Provider Default, section 23). A non-None `.model`
        # always takes precedence over execution_mode-derived resolution.
        model_selection: CodexModelSelection | None = None,
        # Managed Chat Agent Model + Reasoning Selection ADR section 8,
        # Implementation Correction Cycle (Blocker 3): optional, defaults
        # to None so a caller that does not need durable Level 2 evidence
        # (e.g. no production call site omits it, but tests may) keeps
        # working. See InvocationRecorder's own docstring for the exact
        # call-timing contract.
        record_invocation: InvocationRecorder | None = None,
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")

        try:
            staging = create_staging_directory(cwd)
        except OSError:
            logger.exception("Codex artifact staging creation failed")
            return CodexRunResult(reply="", error="Failed to create Codex artifact staging directory.")

        try:
            return await self._run_prompt_with_staging(
                cwd=cwd,
                prompt=prompt,
                staging=staging,
                image_paths=image_paths,
                execution_mode=execution_mode,
                continuation=continuation,
                governance=governance,
                model_selection=model_selection,
                record_invocation=record_invocation,
            )
        finally:
            # Synchronous finally cleanup cannot be interrupted by the same
            # asyncio cancellation propagated from the awaited run.
            cleanup_staging_directory(staging)

    async def _run_prompt_with_staging(
        self,
        *,
        cwd: Path,
        prompt: str,
        staging: CodexArtifactStaging,
        image_paths: list[str] | None,
        execution_mode: str,
        continuation: CodexContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: CodexModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
    ) -> CodexRunResult:
        command_name = await self._resolve_command()
        if command_name is None:
            return CodexRunResult(reply="", error=f"Codex command not found: {self._command}")

        git_before = await _capture_git_snapshot(cwd)
        mode_resolution = _resolve_execution_mode(execution_mode)
        log_execution_mode_resolution = logger.warning if mode_resolution.fallback_reason else logger.info
        log_execution_mode_resolution(
            "Codex execution mode resolved requested_execution_mode=%s resolved_codex_behavior=%s model_flag_applied=%s codex_model=%s fallback_reason=%s",
            mode_resolution.requested_mode,
            mode_resolution.resolved_behavior,
            mode_resolution.model_flag_applied,
            mode_resolution.model or "",
            mode_resolution.fallback_reason or "",
        )
        executor_started_at = datetime.now(timezone.utc)
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # (Revision 4 re-review M4): the confined Codex process sees a
        # sandbox-local `--tmpfs /tmp`, so `--output-last-message` MUST NOT
        # point at host /tmp. It lives under the run's assigned private
        # Codex agent-state subtree, which is bind-mounted writable at the
        # same absolute path inside the sandbox -- so the path Codex writes
        # is exactly the path the backend reads below. Fresh, resume and
        # (implicitly) any other exec caller that relies on
        # `--output-last-message` use this same model.
        try:
            output_file = codex_run_output_path(cwd)
        except ProductRunConfinementError as exc:
            return _build_result(
                reply="",
                error=f"Failed to start Codex: {exc}",
                executor_started_at=executor_started_at,
                executor_completed_at=datetime.now(timezone.utc),
                timeout_seconds=self._timeout_seconds,
                git_before=git_before,
                git_after=await _capture_git_snapshot(cwd),
                mode_resolution=mode_resolution,
            )

        command = [
            command_name,
            "exec",
            "--cd",
            str(cwd),
            "--skip-git-repo-check",
            "--color",
            "never",
            "--output-last-message",
            str(output_file),
            # Execution Continuity Foundation Phase 2 (docs/decisions/
            # execution-continuity-foundation-adr.md section 4.2/9): the
            # supported, structured source for Codex's native session id
            # is the "thread.started" JSONL event this flag emits as the
            # first stdout line -- verified against the installed Codex
            # CLI during Phase 2 Discovery. Added unconditionally (fresh
            # and resume alike) so a fresh run's own session id is always
            # captured, not only a resumed one.
            "--json",
        ]
        # Managed Chat Agent Model + Reasoning Selection ADR section 21
        # item 1: an explicit `model_selection.model` always takes
        # precedence over execution_mode/EXECUTION_MODE_MODEL_ENV
        # resolution -- it is never additionally consulted for this Run.
        # Reasoning/effort (section 13) is passed via Codex's own
        # `-c model_reasoning_effort=<value>` config override (the same
        # key already present in this installation's ~/.codex/config.toml
        # -- Discovery, 2026-09-17), a config-override mechanism, not a
        # dedicated CLI flag -- Codex exposes no `--reasoning`/`--effort`
        # flag of its own.
        if model_selection is not None and model_selection.model is not None:
            invoked_model = model_selection.model
            invoked_reasoning_effort = model_selection.reasoning_effort
            command.extend(["--model", invoked_model])
            if invoked_reasoning_effort is not None:
                command.extend(["-c", f"model_reasoning_effort={invoked_reasoning_effort}"])
        else:
            invoked_reasoning_effort = None
            if mode_resolution.model_flag_applied and mode_resolution.model:
                invoked_model = mode_resolution.model
                command.extend(["--model", invoked_model])
            else:
                invoked_model = None
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # (Revision 4 re-review M5): every `codex exec` option -- including
        # each `--image <path>` -- is placed BEFORE the positional
        # prompt/resume portion, so the CraftCore launch boundary's sandbox
        # axis parser sees one deterministic grammar
        # (`codex exec [exec-options] <prompt>` /
        # `codex exec [exec-options] resume <session-id> <prompt>`) and
        # never has to interpret prompt text. Previously the images were
        # appended after the prompt, which let a prompt equal to "-s" /
        # "--sandbox" leak into the option region.
        for image_path in image_paths or []:
            command.extend(["--image", image_path])
        prompt_text = augment_prompt_with_outcome(
            augment_prompt_with_memory_catalog(
                augment_prompt_with_artifact_catalog(
                    augment_prompt_with_tool_catalog(
                        augment_prompt_with_tool_invocation(augment_prompt(prompt, staging.path))
                    ),
                    workspace_path=str(cwd),
                ),
                workspace_path=str(cwd),
            )
        )
        # Role Execution Foundation SS3.6: applied at the one shared point
        # common to Codex/Claude Code/Qwen Code -- immediately after this
        # runner's own augment_prompt_with_* chain (above), before command
        # construction (below) -- so that chain continues to apply only to
        # this [User Task] content, never to the governance section this
        # prepends.
        prompt_text = apply_governance_framing(prompt_text, governance)
        # Codex Provider-Launch ARG_MAX Correction (Discovery, 2026-09-11):
        # the fully governance-framed prompt can exceed Linux's per-argument
        # execve() limit (MAX_ARG_STRLEN, 32 pages) for a long role
        # contract, causing
        # "[Errno 7] Argument list too long" before the provider process
        # even starts. The installed Codex CLI's own documented contract
        # (`codex exec --help` / `codex exec resume --help`) reads the
        # PROMPT positional from stdin when it is exactly "-", so the actual
        # prompt text is delivered over stdin instead -- never placed in
        # argv. `resume`'s own PROMPT positional accepts the identical `-`
        # convention.
        if continuation is not None:
            # Execution Continuity Foundation Phase 2 section 4.3: --cd
            # stays on the parent `exec` command above -- `codex exec
            # resume` does not accept its own --cd (verified against the
            # installed Codex CLI during Phase 2 Discovery: `resume`'s own
            # --help lists no --cd/-C option at all, and passing it after
            # the `resume` token is a parse error). Every other flag
            # already built above is shared with `resume`'s own flag set
            # and needs no special handling.
            command.extend(["resume", continuation.native_session_id, "-"])
        else:
            command.append("-")

        process: asyncio.subprocess.Process | None = None
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # SS12.5: confined common launch boundary, or fail closed. The
        # wrapped argv below carries only the short "-" prompt marker --
        # the real prompt_text is sent through stdin.
        try:
            launch = confine_provider_launch(command, workspace_path=cwd, provider="codex")
        except (OSError, ProductRunConfinementError) as exc:
            output_file.unlink(missing_ok=True)
            executor_completed_at = datetime.now(timezone.utc)
            git_after = await _capture_git_snapshot(cwd)
            # Managed Chat Agent Model + Reasoning Selection ADR section 26
            # Case A1: confinement failed before the exact invocation was
            # ever fully built -- the process-launch attempt boundary was
            # never reached, so invoked_* stays None (never persisted).
            return _build_result(
                reply="",
                error=f"Failed to start Codex: {exc}",
                executor_started_at=executor_started_at,
                executor_completed_at=executor_completed_at,
                timeout_seconds=self._timeout_seconds,
                git_before=git_before,
                git_after=git_after,
                mode_resolution=mode_resolution,
            )

        # Managed Chat Agent Model + Reasoning Selection ADR section 8,
        # Implementation Correction Cycle (Blocker 3): `launch` above is
        # the exact, final, confined invocation about to be handed to the
        # subprocess-creation layer -- this is the process-launch attempt
        # boundary. invoked_model/invoked_reasoning_effort MUST be durably
        # recorded here, before create_subprocess_exec is ever called. If
        # this raises, the provider process is never launched -- the
        # exception propagates as a genuine pre-launch failure instead of
        # silently losing Level 2 evidence.
        if record_invocation is not None:
            await record_invocation(invoked_model, invoked_reasoning_effort)

        try:
            process = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(input=prompt_text.encode("utf-8")),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            output_file.unlink(missing_ok=True)
            executor_completed_at = datetime.now(timezone.utc)
            git_after = await _capture_git_snapshot(cwd)
            return _build_result(
                reply="",
                error=f"Codex timed out after {self._timeout_seconds} seconds.",
                executor_started_at=executor_started_at,
                executor_completed_at=executor_completed_at,
                timeout_seconds=self._timeout_seconds,
                timed_out=True,
                git_before=git_before,
                git_after=git_after,
                mode_resolution=mode_resolution,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await asyncio.shield(process.wait())
            output_file.unlink(missing_ok=True)
            raise
        except OSError as exc:
            output_file.unlink(missing_ok=True)
            executor_completed_at = datetime.now(timezone.utc)
            git_after = await _capture_git_snapshot(cwd)
            # Case A2: the launch attempt was made (invoked_* already
            # durably recorded above) but process creation itself failed.
            return _build_result(
                reply="",
                error=f"Failed to start Codex: {exc}",
                executor_started_at=executor_started_at,
                executor_completed_at=executor_completed_at,
                timeout_seconds=self._timeout_seconds,
                git_before=git_before,
                git_after=git_after,
                mode_resolution=mode_resolution,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        stdout = stdout_bytes.decode(errors="replace").strip()
        stderr = stderr_bytes.decode(errors="replace").strip()
        executor_completed_at = datetime.now(timezone.utc)
        git_after = await _capture_git_snapshot(cwd)

        # Execution Continuity Foundation Phase 2: attempted on both the
        # failure branch below and the success path further down -- Codex
        # can emit "thread.started" before a later failure (see
        # CodexRunResult.native_session_id's own docstring above), so
        # extraction happens once, from the raw --json stdout, regardless
        # of exit code.
        native_session_id = _extract_native_session_id(stdout)
        native_session_provider = NATIVE_SESSION_PROVIDER if native_session_id else None

        try:
            reply = output_file.read_text(encoding="utf-8").strip()
        finally:
            output_file.unlink(missing_ok=True)

        if process.returncode != 0:
            # stdout is now raw --json JSONL, not human-readable text --
            # prefer the agent's own last message text (if the stream
            # contains one) over the raw JSONL for this fallback, exactly
            # preserving prior behavior (raw stdout) when it doesn't.
            details = stderr or _extract_agent_message_text(stdout) or stdout
            if not details:
                details = f"Codex exited with code {process.returncode}."
            return _build_result(
                reply=reply,
                error=details,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
                executor_completed_at=executor_completed_at,
                timeout_seconds=self._timeout_seconds,
                git_before=git_before,
                git_after=git_after,
                mode_resolution=mode_resolution,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
                native_session_id=native_session_id,
                native_session_provider=native_session_provider,
            )

        # Role Completion Reporting Epilogue ADR SS6.4/SS6.4.1: the ordered
        # list of this turn's own Normalized Provider Text Events -- every
        # `item.completed`/`agent_message` `--json` JSONL event, in stream
        # order, not merely the last one. This replaces the prior
        # last-message-only source (`--output-last-message` /
        # `_extract_agent_message_text`'s single-event fallback), which is
        # exactly what let a `producedartifact`/`toolinvocation` declaration
        # present in an EARLIER event of the same turn be silently dropped
        # (the observed "symptom A" incident, SS3). `--output-last-message`
        # (`reply` above) is kept only as a last-resort fallback for the
        # defensive case where the JSONL stream itself yielded no
        # agent_message event at all.
        events = _extract_agent_message_events(stdout)
        if not events:
            events = [reply] if reply else ([stdout] if stdout else [])

        reconciled = build_reconciled_turn_text(events)
        try:
            collected = collect_declared_artifacts(
                staging, reconciled.produced_artifact_declarations
            )
        except Exception:
            logger.exception("Codex artifact staging processing failed")
            collected = []
        produced_artifacts = [
            ProducedArtifact(filename=item.filename, mime_type=item.mime_type, content=item.content)
            for item in collected
        ]

        if reconciled.status == "truly_empty":
            reply_text = "Codex completed without a response."
        elif reconciled.status == "declarations_only":
            reply_text = describe_declarations_only(
                "Codex", reconciled, [item.filename for item in collected]
            )
        else:
            reply_text = reconciled.text

        return _build_result(
            reply=reply_text,
            exit_code=process.returncode,
            stdout=stdout,
            stderr=stderr,
            executor_started_at=executor_started_at,
            executor_completed_at=executor_completed_at,
            timeout_seconds=self._timeout_seconds,
            git_before=git_before,
            git_after=git_after,
            mode_resolution=mode_resolution,
            invoked_model=invoked_model,
            invoked_reasoning_effort=invoked_reasoning_effort,
            produced_artifacts=produced_artifacts,
            outcome=reconciled.outcome,
            outcome_summary=reconciled.outcome_summary,
            tool_invocations=reconciled.tool_invocation_declarations,
            native_session_id=native_session_id,
            native_session_provider=native_session_provider,
            reconciled_text_status=reconciled.status,
        )

    async def run_prompt_async(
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
    ) -> CodexRunResult:
        return await self.run_prompt(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
            continuation=continuation,
            governance=governance,
            model_selection=model_selection,
            record_invocation=record_invocation,
        )

    async def _resolve_command(self) -> str | None:
        if shutil.which(self._command):
            return self._command

        if self._command != "ai":
            return None

        alias_target = await self._resolve_ai_alias()
        if alias_target and shutil.which(alias_target):
            return alias_target

        return None

    async def _resolve_ai_alias(self) -> str | None:
        try:
            process = await asyncio.create_subprocess_exec(
                "bash",
                "-ic",
                "alias ai",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, _ = await asyncio.wait_for(
                process.communicate(),
                timeout=5,
            )
        except (asyncio.TimeoutError, OSError):
            return None

        if process.returncode != 0:
            return None

        stdout = stdout_bytes.decode(errors="replace")
        _, _, value = stdout.partition("=")
        if not value:
            return None

        alias_body = value.strip().strip("'\"")
        for segment in reversed(alias_body.split("&&")):
            parts = shlex.split(segment.strip())
            if parts and parts[0] not in {"cd", "source", "."}:
                return parts[0]

        return None

    async def stream_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
    ) -> AsyncIterator[dict[str, str | int]]:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            yield {"type": "error", "message": f"Workspace does not exist: {cwd}"}
            return

        command = [
            self._command,
            "exec",
            "--cd",
            str(cwd),
            "--skip-git-repo-check",
            "--color",
            "never",
            # Codex Provider-Launch ARG_MAX Correction (Discovery,
            # 2026-09-11): the streaming path can receive the same
            # governance-framed/user prompt content as the non-streaming
            # path above and is equally exposed to Linux's per-argument
            # execve() limit. The "-" marker below makes Codex read the
            # actual prompt from stdin instead -- written after the process
            # starts, below.
            "-",
        ]

        yield {"type": "start", "message": "Codex session started."}

        try:
            # Generated Product Root & CraftCore Platform Self-Protection
            # ADR SS12.5: the WebSocket/streaming Codex path is confined
            # through the same common launch boundary, or fails closed.
            # The wrapped argv carries only the short "-" prompt marker --
            # the real prompt is sent through stdin below.
            launch = confine_provider_launch(command, workspace_path=cwd, provider="codex")
            process = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            yield {"type": "error", "message": f"Codex command not found: {self._command}"}
            return
        except ProductRunConfinementError as exc:
            yield {"type": "error", "message": f"Failed to start Codex: {exc}"}
            return
        except Exception as exc:
            yield {"type": "error", "message": f"Failed to start Codex: {exc}"}
            return

        queue: asyncio.Queue[dict[str, str | int]] = asyncio.Queue()

        async def read_stream(stream: asyncio.StreamReader | None, stream_name: str) -> None:
            if stream is None:
                return
            while True:
                chunk = await stream.readline()
                if not chunk:
                    break
                await queue.put(
                    {
                        "type": stream_name,
                        "data": chunk.decode(errors="replace"),
                    }
                )

        async def send_stdin() -> None:
            if process.stdin is None:
                return
            try:
                process.stdin.write(prompt.encode("utf-8"))
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                # Same tolerance as codex_acp_session.py._write_message:
                # the process may have already exited; stdout/stderr
                # draining still reports whatever it produced.
                pass
            finally:
                # Reached on every exit path -- including a cancelled
                # drain() -- so stdin is always closed exactly once.
                if not process.stdin.is_closing():
                    process.stdin.close()

        async def terminate_and_reap(other_tasks: tuple[asyncio.Task[None], ...]) -> None:
            """Shared abort path for both cancellation and an unexpected
            stdin failure: cancel whichever of `other_tasks` is still
            running, kill the child if it is still alive, then always
            await/reap it (`process.wait()` is safe to call again even if
            the child already exited), and finally await each task so none
            is left running or leaked.
            """
            for task in other_tasks:
                if not task.done():
                    task.cancel()
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await asyncio.shield(process.wait())
            for task in other_tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # Backpressure-deadlock fix: stdout/stderr readers are created
        # (scheduled) BEFORE the stdin-sender task, and all three run
        # concurrently as independent tasks rather than sequential awaits.
        # A large prompt can make Codex emit enough stdout/stderr to fill
        # the OS pipe buffer before it has consumed the whole prompt; if
        # nothing were draining stdout/stderr yet, Codex would stop
        # reading stdin and a bare, un-concurrent `await stdin.drain()`
        # would block forever, with the reader loop below never even
        # starting. Running all three as tasks means the polling loop's
        # own first `await` already yields control to the event loop, so
        # the readers get to run and keep draining stdout/stderr while
        # `send_stdin()` is still blocked inside `drain()`.
        stdout_task = asyncio.create_task(read_stream(process.stdout, "stdout"))
        stderr_task = asyncio.create_task(read_stream(process.stderr, "stderr"))
        stdin_task = asyncio.create_task(send_stdin())

        try:
            while True:
                # Implementation Review correction: observe an unexpected
                # stdin_task failure IMMEDIATELY, on every iteration --
                # never defer it until stdout/stderr also finish (they may
                # never finish on their own if the child stays alive and
                # keeps those pipes open). send_stdin() already swallows
                # BrokenPipeError/ConnectionResetError internally, so a
                # non-None exception here is always a genuine, unexpected
                # failure that must abort streaming now, not be waited out.
                if stdin_task.done() and not stdin_task.cancelled():
                    stdin_exc = stdin_task.exception()
                    if stdin_exc is not None:
                        await terminate_and_reap((stdout_task, stderr_task))
                        raise stdin_exc

                if stdin_task.done() and stdout_task.done() and stderr_task.done() and queue.empty():
                    break

                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.1)
                    yield item
                except asyncio.TimeoutError:
                    continue

            exit_code = await process.wait()
            yield {"type": "exit", "code": exit_code}
        except asyncio.CancelledError:
            # Mirrors _run_prompt_with_staging's own CancelledError
            # handling: terminate/reap the child, then stop every
            # background task so none is left running or leaked.
            await terminate_and_reap((stdin_task, stdout_task, stderr_task))
            raise


async def _capture_git_snapshot(cwd: Path) -> GitSnapshot:
    status_short = await _run_git_command(cwd, "status", "--short")
    diff_stat = await _run_git_command(cwd, "diff", "--stat")
    changed_files = _split_changed_files(await _run_git_command(cwd, "diff", "--name-only"))
    for path in _changed_files_from_status(status_short):
        if path not in changed_files:
            changed_files.append(path)
    return GitSnapshot(
        status_short=status_short,
        diff_stat=diff_stat,
        changed_files=changed_files,
    )


async def _run_git_command(cwd: Path, *args: str) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=str(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return f"[git {' '.join(args)} timed out after {GIT_COMMAND_TIMEOUT_SECONDS} seconds]"
    except OSError as exc:
        return f"[git {' '.join(args)} failed to start: {exc}]"

    stdout = stdout_bytes.decode(errors="replace").strip()
    stderr = stderr_bytes.decode(errors="replace").strip()
    if process.returncode != 0:
        return f"[git {' '.join(args)} exited with {process.returncode}: {stderr or stdout}]"
    return stdout


def _split_changed_files(value: str) -> list[str]:
    if value.startswith("[git "):
        return []
    return [line.strip() for line in value.splitlines() if line.strip()]


def _changed_files_from_status(value: str) -> list[str]:
    if value.startswith("[git "):
        return []

    files: list[str] = []
    for line in value.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            _, path = path.rsplit(" -> ", 1)
        if path:
            files.append(path)
    return files


def _iter_json_events(stdout: str):
    """Yield each parsed JSON object from one `--json` JSONL stdout
    stream, silently skipping any line that is blank or not a JSON
    object. Never raises -- a malformed or truncated stream degrades to
    fewer/no yielded events, never an exception.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(event, dict):
            yield event


def _extract_native_session_id(stdout: str) -> str | None:
    """Execution Continuity Foundation Phase 2 (docs/decisions/
    execution-continuity-foundation-adr.md section 4.2/9): the supported,
    structured source for Codex's native session/thread id is the first
    `--json` JSONL event of type "thread.started", never the on-disk
    rollout format (undocumented, evolving). Tolerant of a missing or
    malformed event: returns None rather than raising.
    """
    for event in _iter_json_events(stdout):
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
            if isinstance(thread_id, str) and thread_id:
                return thread_id
    return None


def _extract_agent_message_text(stdout: str) -> str | None:
    """Best-effort fallback text extracted from the `--json` JSONL
    stream's own "item.completed"/"agent_message" events, used only when
    --output-last-message came back empty (see the two `reply`/`details`
    fallbacks above and below). Before Phase 2 added `--json`, that
    fallback used raw stdout directly, which was human-readable text; now
    that stdout is JSONL, this keeps that fallback meaningful instead of
    surfacing a raw JSON blob. Returns None (falling through to the exact
    prior raw-stdout behavior) whenever no such event is present.
    """
    text: str | None = None
    for event in _iter_json_events(stdout):
        if event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "agent_message":
            continue
        candidate = item.get("text")
        if isinstance(candidate, str) and candidate:
            text = candidate
    return text


def _extract_agent_message_events(stdout: str) -> list[str]:
    """Role Completion Reporting Epilogue ADR SS6.4.1: the ordered list of
    this turn's Normalized Provider Text Events for Codex -- every
    `item.completed`/`agent_message` `--json` JSONL event's own `text`, in
    stream order (not only the last one, unlike `_extract_agent_message_text`
    above, which this function does not replace -- that one remains the
    non-normative error-detail fallback used on the non-zero-exit path).
    Tolerant of a missing/malformed/empty stream: returns an empty list
    rather than raising.
    """
    events: list[str] = []
    for event in _iter_json_events(stdout):
        if event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "agent_message":
            continue
        candidate = item.get("text")
        if isinstance(candidate, str) and candidate:
            events.append(candidate)
    return events


def _tail(value: str, limit: int = TAIL_LIMIT) -> str:
    if len(value) <= limit:
        return value
    return value[-limit:]


def _snapshot_changed(before: GitSnapshot, after: GitSnapshot) -> bool:
    return (
        before.status_short != after.status_short
        or before.diff_stat != after.diff_stat
        or (before.changed_files or []) != (after.changed_files or [])
    )


def _duration_ms(started_at: datetime, completed_at: datetime) -> int:
    return round((completed_at - started_at).total_seconds() * 1000)


def _resolve_execution_mode(execution_mode: str) -> CodexExecutionModeResolution:
    requested_mode = (execution_mode or "Auto").strip() or "Auto"
    canonical_mode = _canonical_execution_mode(requested_mode)
    if canonical_mode is None:
        return CodexExecutionModeResolution(
            requested_mode=requested_mode,
            resolved_behavior="auto",
            fallback_reason=f"Unsupported execution mode: {requested_mode}.",
        )

    if canonical_mode == "Auto":
        return CodexExecutionModeResolution(requested_mode=canonical_mode, resolved_behavior="auto")

    model_env_name = EXECUTION_MODE_MODEL_ENV[canonical_mode]
    configured_model = os.getenv(model_env_name, "").strip()
    if configured_model:
        return CodexExecutionModeResolution(
            requested_mode=canonical_mode,
            resolved_behavior="model",
            model_flag_applied=True,
            model=configured_model,
        )

    return CodexExecutionModeResolution(
        requested_mode=canonical_mode,
        resolved_behavior="auto",
        fallback_reason=f"No configured Codex model for {canonical_mode} mode.",
    )


def _canonical_execution_mode(execution_mode: str) -> str | None:
    normalized = execution_mode.strip().lower()
    for mode in ("Auto", "Best", "Economy", "Fast"):
        if normalized == mode.lower():
            return mode
    return None


def _build_result(
    *,
    reply: str,
    error: str | None = None,
    exit_code: int | None = None,
    stdout: str = "",
    stderr: str = "",
    executor_started_at: datetime,
    executor_completed_at: datetime,
    timeout_seconds: int,
    timed_out: bool = False,
    git_before: GitSnapshot,
    git_after: GitSnapshot,
    mode_resolution: CodexExecutionModeResolution | None = None,
    produced_artifacts: list[ProducedArtifact] | None = None,
    outcome: str | None = None,
    outcome_summary: str | None = None,
    tool_invocations: list[ToolInvocationDeclaration] | None = None,
    native_session_id: str | None = None,
    native_session_provider: str | None = None,
    reconciled_text_status: ReconciledTurnTextStatus | None = None,
    invoked_model: str | None = None,
    invoked_reasoning_effort: str | None = None,
) -> CodexRunResult:
    if mode_resolution is None:
        mode_resolution = CodexExecutionModeResolution(requested_mode="Auto", resolved_behavior="auto")

    working_tree_changed = _snapshot_changed(git_before, git_after)
    failed = bool(error) or timed_out or (exit_code is not None and exit_code != 0)
    return CodexRunResult(
        reply=reply,
        error=error,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        executor_started_at=executor_started_at,
        executor_completed_at=executor_completed_at,
        executor_duration_ms=_duration_ms(executor_started_at, executor_completed_at),
        executor_timeout_seconds=timeout_seconds,
        executor_timed_out=timed_out,
        stdout_tail=_tail(stdout),
        stderr_tail=_tail(stderr),
        git_status_before=git_before.status_short,
        git_diff_stat_before=git_before.diff_stat,
        git_changed_files_before=git_before.changed_files or [],
        git_status_after=git_after.status_short,
        git_diff_stat_after=git_after.diff_stat,
        git_changed_files_after=git_after.changed_files or [],
        working_tree_changed=working_tree_changed,
        changed_after_failure=working_tree_changed and failed,
        requested_execution_mode=mode_resolution.requested_mode,
        resolved_codex_behavior=mode_resolution.resolved_behavior,
        codex_model_flag_applied=mode_resolution.model_flag_applied,
        codex_model=mode_resolution.model,
        execution_mode_fallback_reason=mode_resolution.fallback_reason,
        invoked_model=invoked_model,
        invoked_reasoning_effort=invoked_reasoning_effort,
        produced_artifacts=produced_artifacts,
        outcome=outcome,
        outcome_summary=outcome_summary,
        tool_invocations=tool_invocations,
        native_session_id=native_session_id,
        native_session_provider=native_session_provider,
        reconciled_text_status=reconciled_text_status,
    )
