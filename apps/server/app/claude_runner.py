"""Runs one Claude Code CLI chat turn (batch/print mode) and returns a
CodexRunResult-shaped reply.

This is the Claude analogue of codex_runner.CodexRunner / mimo_runner.MimoRunner,
kept as its own module so ClaudeChatExecutor (chat_execution.py) can delegate to
it the same way CodexChatExecutor/MimoChatExecutor delegate to their runners.

Artifact output is supported through a Claude-owned staging directory. Validated
image attachments are supplied through Claude Code's stream-json input contract.
Text-only turns also deliver the fully augmented prompt through stdin (Provider
Prompt Transport / ARG_MAX Parity) -- never as an argv element -- reusing the
same stdin-payload/communicate() mechanism the image path already used.
"""

import asyncio
import base64
import json
import logging
import shutil
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from .chat_execution_timeout import resolve_chat_execution_timeout_seconds
from .path_safety import is_path_inside_directory
from .product_run_confinement import (
    ProductRunConfinementError,
    confine_provider_launch,
    path_is_readable_in_confinement,
)
from .claude_artifact_producer import (
    ClaudeArtifactStaging,
    augment_prompt,
    cleanup_staging_directory,
    collect_declared_artifacts,
    create_staging_directory,
    dynamic_staging_block,
)
from .codex_outcome_declaration import (
    augment_prompt as augment_prompt_with_outcome,
)
from .tool_invocation_catalog import augment_prompt as augment_prompt_with_tool_catalog
from .tool_invocation_declaration import (
    ToolInvocationDeclaration,
    augment_prompt as augment_prompt_with_tool_invocation,
)
from .workspace_memory_catalog import (
    augment_prompt as augment_prompt_with_memory_catalog,
    dynamic_catalog_block as dynamic_memory_block,
)
from .workspace_artifact_catalog import (
    augment_prompt as augment_prompt_with_artifact_catalog,
    dynamic_catalog_block,
)
from .codex_runner import CodexRunResult, InvocationRecorder, ProducedArtifact
from .role_execution import GovernanceSnapshot, apply_governance_framing, frame_user_task
from .stable_instruction_set import (
    InstructionDeliveryUnavailable,
    MaterializedInstructionFile,
    StableInstructionSet,
    materialize_instruction_file,
    remove_instruction_file,
    reverify_instruction_file,
)
from .reconciled_turn_text import build_reconciled_turn_text, describe_declarations_only

CLAUDE_EXECUTABLE = "claude"
CLAUDE_CHAT_TIMEOUT_SECONDS_ENV = "CLAUDE_CHAT_TIMEOUT_SECONDS"
TAIL_LIMIT = 4000
CLAUDE_IMAGE_MEDIA_TYPES = {
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
}

# `claude --help` (v2.1.201) lists --permission-mode choices as: acceptEdits,
# auto, bypassPermissions, manual, dontAsk, plan. This batch/print invocation
# has no terminal attached, so it can never answer an interactive approval
# prompt — "manual" (and the default mode) would hang until the timeout
# killed it. acceptEdits is the safest non-bypass choice available: it
# auto-approves file-edit actions (the class of action a coding chat turn is
# expected to make) while leaving the CLI's own gating in place for anything
# riskier than an edit, unlike bypassPermissions, which disables all gating
# outright and must never be used for unconfined Claude execution. The one
# accepted exception is applied outside this runner, see the block below.
CLAUDE_PERMISSION_MODE = "acceptEdits"
# Managed Coding-Agent Development Environment ADR (Accepted): acceptEdits is
# only the runner's own baseline. Ordinary development commands (go, gofmt,
# python3 ...) would still hit the unanswerable CLI prompt, so the common
# confinement launch boundary (product_run_confinement.
# _apply_claude_permission_axis) intentionally raises the axis to
# bypassPermissions, and sets IS_SANDBOX=1 (Claude refuses that mode for uid 0
# otherwise), ONLY for a non-interactive print-mode process already placed
# inside the built CraftCore confinement. The confinement -- not Claude's own
# permission prompt -- is the security boundary.

# Execution Continuity Foundation Phase 3 (docs/decisions/
# execution-continuity-foundation-adr.md section 4.2/9): the immutable
# provider identity ClaudeRunner stamps CodexRunResult.native_session_provider
# with -- "claude-code", the literal value the ADR's own closed value set
# names (section 4.2: "codex, claude-code, qwen-code today"), matching
# chat_runs.native_session_provider's closed value set. Deliberately NOT
# the same string as chat_execution.CLAUDE_AGENT_ID ("claude_code",
# underscore): the ADR requires native_session_provider to be an
# immutable provenance stamp on the native session itself, independent
# of chats.selected_agent's own, separately-configured agent identifier
# (ADR section 4.2, "native_session_provider is the field that stays
# true regardless of what chats.selected_agent says later"). Implementation
# Review correction (blocking finding): the prior revision of this file
# used CLAUDE_AGENT_ID's own literal here, collapsing that intentional
# separation -- corrected by main.py's explicit
# _AGENT_NATIVE_SESSION_PROVIDER_MAP, not by string equality between the
# two identifiers. Defined as its own literal here -- not imported from
# chat_execution.py -- for the exact reason codex_runner.NATIVE_SESSION_PROVIDER
# is defined locally there: chat_execution.py already imports from
# claude_runner.py, so the reverse import would be a cycle.
NATIVE_SESSION_PROVIDER = "claude-code"

logger = logging.getLogger("ai_platform.claude_runner")


@dataclass(frozen=True)
class ClaudeContinuationRequest:
    """Execution Continuity Foundation Phase 3: the smallest input this
    runner needs to invoke `claude -p ... --resume <id>` instead of a fresh
    invocation. Deliberately narrower than chat_execution.ChatContinuationRequest
    (which also carries native_session_provider, meaningful at the
    executor-selection layer) -- at this layer the provider is implied by
    ClaudeRunner itself, mirroring codex_runner.CodexContinuationRequest's
    own docstring exactly, including the same reason for not importing
    chat_execution.ChatContinuationRequest here instead.
    """

    native_session_id: str


@dataclass(frozen=True)
class ClaudeModelSelection:
    """Managed Chat Agent Model + Reasoning Selection ADR
    (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    section 8, section 21, section 30): the Run's already-validated
    requested_model/requested_reasoning_effort, narrowed to this runner's
    own module -- mirrors CodexModelSelection's own docstring exactly,
    including the same circular-import reason. `model is None` means
    Provider Default (section 23): unlike Codex, Claude Code has no
    execution_mode/ENV fallback mechanism today (ADR section 42 item 2),
    so Provider Default simply means no `--model`/`--effort` flag is
    passed at all -- the installed CLI's own default applies.
    """

    model: str | None
    reasoning_effort: str | None


@dataclass(frozen=True)
class ClaudeJsonResult:
    reply: str | None
    is_error: bool = False
    error: str | None = None
    is_json_result: bool = False
    # Session-Scoped Stable Instruction Delivery ADR SS5.10: the provider's
    # own machine-readable usage evidence for this turn (usage / modelUsage /
    # total_cost_usd), where the result object carries it.
    provider_usage: dict | None = None


def _extract_provider_usage(payload: dict) -> dict | None:
    usage = {
        key: payload[key]
        for key in ("usage", "modelUsage", "total_cost_usd", "num_turns")
        if payload.get(key) is not None
    }
    return usage or None


def parse_claude_json_result(stdout: str) -> ClaudeJsonResult:
    """Extract the assistant reply from `claude -p --output-format json`.

    Claude Code's `--output-format json` documents a single JSON result
    object (not a line-delimited event stream like Mimo's `--format json`),
    with the final assistant text under "result" and a boolean "is_error"
    that can be true even when the process itself exits 0 (for example a
    safety refusal reported through the result envelope rather than a
    non-zero exit code). Falls back to the raw stdout as the reply if the
    output cannot be parsed as a JSON object at all, the same tolerant
    fallback CodexRunner already applies when its own output file is empty.
    """
    stripped = stdout.strip()
    if not stripped:
        return ClaudeJsonResult(reply=None)

    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return ClaudeJsonResult(reply=stripped)

    if not isinstance(payload, dict):
        return ClaudeJsonResult(reply=stripped)

    is_error = bool(payload.get("is_error"))
    result = payload.get("result")
    reply = result if isinstance(result, str) and result else None

    if is_error:
        return ClaudeJsonResult(
            reply=None,
            is_error=True,
            error=reply or "Claude reported an error.",
            is_json_result=True,
            provider_usage=_extract_provider_usage(payload),
        )

    return ClaudeJsonResult(reply=reply, is_json_result=True, provider_usage=_extract_provider_usage(payload))


def parse_claude_stream_json_result(stdout: str) -> ClaudeJsonResult:
    """Extract the final result event from Claude Code's JSONL output."""
    for line in reversed(stdout.splitlines()):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("type") == "result":
            return parse_claude_json_result(line)
    return ClaudeJsonResult(reply=None)


def _extract_native_session_id_from_json_stdout(stdout: str) -> str | None:
    """Execution Continuity Foundation Phase 3 (docs/decisions/
    execution-continuity-foundation-adr.md section 4.2/9): the supported,
    structured source for Claude's native session id, for the text/`claude
    -p --output-format json` path, is the top-level "session_id" field of
    the single JSON object printed to stdout. Phase 3 Discovery verified
    live against the installed Claude CLI that this field is present both
    on a successful result (`is_error:false`) and on an application-level
    error result (`is_error:true`) -- including cases where the process
    itself exits non-zero, as long as a native session was actually
    created/loaded before the failure. Tolerant of empty, non-JSON, or
    malformed stdout: returns None rather than raising, mirroring
    codex_runner._extract_native_session_id's own contract.
    """
    stripped = stdout.strip()
    if not stripped:
        return None
    try:
        payload = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    session_id = payload.get("session_id")
    if isinstance(session_id, str) and session_id:
        return session_id
    return None


def _extract_native_session_id_from_stream_json_stdout(stdout: str) -> str | None:
    """Same contract as _extract_native_session_id_from_json_stdout above,
    for the `--output-format stream-json` JSONL stream used by the image
    attachment path. Phase 3 Discovery found "session_id" present on every
    event in the stream, including the very first ("system"/init) event --
    not only the final "result" event -- so this scans every line rather
    than only the last one, tolerant of blank or malformed lines
    interleaved with valid ones, and returns the last valid occurrence
    found (the id is stable across the whole stream, so any valid
    occurrence is equally correct; taking the last mirrors
    parse_claude_stream_json_result's own "final event" convention).
    """
    session_id: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        candidate = payload.get("session_id")
        if isinstance(candidate, str) and candidate:
            session_id = candidate
    return session_id


def build_claude_stream_input(*, prompt: str, image_paths: list[str]) -> bytes:
    """Build one Agent SDK user-message event with images before text."""
    content: list[dict[str, object]] = []
    for image_path in image_paths:
        path = Path(image_path)
        media_type = CLAUDE_IMAGE_MEDIA_TYPES.get(path.suffix.lower())
        if media_type is None:
            raise ValueError(f"Unsupported Claude image type: {path.suffix or '<none>'}")
        content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": base64.b64encode(path.read_bytes()).decode("ascii"),
                },
            }
        )
    content.append({"type": "text", "text": prompt})
    event = {"type": "user", "message": {"role": "user", "content": content}}
    return (json.dumps(event, separators=(",", ":")) + "\n").encode()


class ClaudeRunner:
    def __init__(self) -> None:
        self._timeout_seconds = resolve_chat_execution_timeout_seconds(CLAUDE_CHAT_TIMEOUT_SECONDS_ENV)

    async def run_prompt_async(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str] | None = None,
        execution_mode: str = "Auto",
        # Execution Continuity Foundation Phase 3: optional, defaults to
        # None so every existing call site keeps its current fresh-invocation
        # behavior unchanged -- mirrors CodexRunner.run_prompt_async's own
        # continuation parameter.
        continuation: ClaudeContinuationRequest | None = None,
        # Role Execution Foundation (docs/decisions/
        # role-execution-foundation-adr.md SS3.6): mirrors
        # CodexRunner.run_prompt_async's own `governance` parameter exactly.
        governance: GovernanceSnapshot | None = None,
        # Managed Chat Agent Model + Reasoning Selection ADR section 21,
        # section 30: optional, defaults to None (Provider Default,
        # section 23 -- no `--model`/`--effort` flag passed at all).
        model_selection: ClaudeModelSelection | None = None,
        # Managed Chat Agent Model + Reasoning Selection ADR section 8,
        # Implementation Correction Cycle (Blocker 3): see
        # codex_runner.InvocationRecorder's own docstring for the exact
        # call-timing contract this runner honors identically.
        record_invocation: InvocationRecorder | None = None,
        # Session-Scoped Stable Instruction Delivery ADR SS5.5 (Slice 1):
        # when given, this launch is in `native_system` mode -- the full
        # SIS goes through `--append-system-prompt-file` (with
        # `--system-prompt-snapshot off`) and the conversation input
        # carries ONLY dynamic content. None = `conversation_legacy`,
        # today's behavior exactly.
        stable_instructions: StableInstructionSet | None = None,
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")

        try:
            staging = create_staging_directory(cwd)
        except OSError:
            logger.exception("Claude artifact staging creation failed")
            return CodexRunResult(reply="", error="Failed to create Claude artifact staging directory.")

        instruction_file: MaterializedInstructionFile | None = None
        if stable_instructions is not None:
            # ADR SS5.3/SS5.8 steps 2/4: an ephemeral, content-addressed
            # file outside every Workspace, hash-verified after writing.
            # Failure is a pre-provider `instruction_delivery_unavailable`
            # -- never a silent fallback to conversation delivery.
            try:
                instruction_file = materialize_instruction_file(stable_instructions)
            except InstructionDeliveryUnavailable as exc:
                cleanup_staging_directory(staging)
                return CodexRunResult(
                    reply="", error=exc.message, instruction_delivery_error=exc.message
                )

        metrics: dict[str, int] = {}
        try:
            result = await self._run_prompt_with_staging(
                cwd=cwd,
                prompt=prompt,
                staging=staging,
                image_paths=image_paths,
                execution_mode=execution_mode,
                continuation=continuation,
                governance=governance,
                model_selection=model_selection,
                record_invocation=record_invocation,
                stable_instructions=stable_instructions,
                instruction_file=instruction_file,
                metrics=metrics,
            )
            if "conversation_input_chars" in metrics:
                result = replace(result, conversation_input_chars=metrics["conversation_input_chars"])
            return result
        finally:
            # Synchronous finally cleanup cannot be interrupted by the same
            # asyncio cancellation propagated from the awaited run.
            cleanup_staging_directory(staging)
            remove_instruction_file(instruction_file)

    async def _run_prompt_with_staging(
        self,
        *,
        cwd: Path,
        prompt: str,
        staging: ClaudeArtifactStaging,
        image_paths: list[str] | None,
        execution_mode: str,
        continuation: ClaudeContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ClaudeModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        stable_instructions: StableInstructionSet | None = None,
        instruction_file: MaterializedInstructionFile | None = None,
        metrics: dict[str, int] | None = None,
    ) -> CodexRunResult:
        executable_path = shutil.which(CLAUDE_EXECUTABLE)
        if executable_path is None:
            return CodexRunResult(reply="", error=f"Claude command not found: {CLAUDE_EXECUTABLE}")

        # No workspace/dir flag: unlike Codex (--cd) and Mimo (--dir), Claude
        # has no equivalent primary-working-directory flag in `claude
        # --help`; it relies on the process cwd, set below via
        # Popen(cwd=...), the same way the bare interactive Runtime launch
        # does in claude_terminal_adapter.py.
        if stable_instructions is not None:
            # Session-Scoped Stable Instruction Delivery ADR SS5.7 (I4):
            # native mode -- every stable block (governance, AGENTS.md,
            # role, policy, Tool catalog, Tool Invocation, Outcome, static
            # Producer/Artifact rules) is in the SIS delivered natively and
            # is NOT repeated here. The conversation input is only the
            # dynamic content: the operator message / Tool Result / PEO
            # result / epilogue request (`prompt`), this invocation's
            # staging path, and the current recent-Artifact list, under
            # the preserved [User Task] separator for a governed Run.
            dynamic_prompt = (
                f"{prompt}\n\n{dynamic_staging_block(staging.path)}\n\n"
                f"{dynamic_catalog_block(str(cwd))}\n\n"
                f"{dynamic_memory_block(str(cwd))}"
            )
            augmented_prompt = frame_user_task(dynamic_prompt, governance)
        else:
            augmented_prompt = augment_prompt_with_outcome(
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
            # Role Execution Foundation SS3.6: same shared framing point as
            # codex_runner.py -- see that call site's own comment.
            augmented_prompt = apply_governance_framing(augmented_prompt, governance)
        if metrics is not None:
            metrics["conversation_input_chars"] = len(augmented_prompt)
        native_instruction_flags: list[str] = []
        if stable_instructions is not None:
            if instruction_file is None:
                return self._instruction_delivery_failure(
                    "the stable instruction file was not materialized for this launch"
                )
            # ADR SS5.5: host-authoritative on EVERY invocation (initial,
            # resume, continuation, PEO-resume, epilogue, forced-final);
            # `snapshot off` makes each request's effective system text
            # depend only on this launch's flags, never on a snapshot an
            # earlier launch or an external action recorded.
            native_instruction_flags = [
                "--append-system-prompt-file",
                str(instruction_file.path),
                "--system-prompt-snapshot",
                "off",
            ]
        # Provider Prompt Transport / ARG_MAX Parity: `stream_input` below
        # is now set (non-None) on BOTH branches -- the text-only branch
        # also delivers its prompt through stdin. `uses_stream_json_output`
        # is the correct, still branch-exclusive signal for which output
        # format/parser/session-id extractor applies; `stream_input is not
        # None` must never be used for that decision anymore.
        uses_stream_json_output = bool(image_paths)
        stream_input: bytes | None = None
        # Managed Chat Agent Model + Reasoning Selection ADR section 21
        # item 1, section 30: an explicit model_selection.model always
        # takes precedence -- Claude Code has no execution_mode/ENV
        # fallback of its own to override (ADR section 42 item 2), so
        # Provider Default (model_selection is None or .model is None)
        # simply omits both flags, letting the installed CLI's own
        # default apply. `--model`/`--effort` are real, separate CLI
        # flags (Discovery, 2026-09-17: `claude --help`), not a
        # config-override trick like Codex's.
        invoked_model = model_selection.model if model_selection is not None else None
        invoked_reasoning_effort = model_selection.reasoning_effort if model_selection is not None else None
        model_flags: list[str] = []
        if invoked_model is not None:
            model_flags.extend(["--model", invoked_model])
        if invoked_reasoning_effort is not None:
            model_flags.extend(["--effort", invoked_reasoning_effort])
        if image_paths:
            try:
                stream_input = build_claude_stream_input(
                    prompt=augmented_prompt,
                    image_paths=image_paths,
                )
            except (OSError, ValueError) as exc:
                return CodexRunResult(reply="", error=f"Failed to attach image for Claude: {exc}")
            command = [
                executable_path,
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
                "--permission-mode",
                CLAUDE_PERMISSION_MODE,
            ]
            command.extend(model_flags)
            command.extend(native_instruction_flags)
            if continuation is not None:
                # Execution Continuity Foundation Phase 3 (docs/decisions/
                # execution-continuity-foundation-adr.md section 4.3): the
                # image/stream-json path has no positional prompt (the
                # prompt travels over stdin instead), so --resume simply
                # joins the rest of this branch's flags -- verified live
                # against the installed Claude CLI during Phase 3 Discovery
                # that --resume <id> combines cleanly with
                # --input-format/--output-format stream-json in this order.
                command.extend(["--resume", continuation.native_session_id])
        else:
            command = [
                executable_path,
                "-p",
                "--output-format",
                "json",
                "--permission-mode",
                CLAUDE_PERMISSION_MODE,
            ]
            command.extend(model_flags)
            command.extend(native_instruction_flags)
            if continuation is not None:
                # Execution Continuity Foundation Phase 3 section 4.3:
                # --resume <id> still precedes the prompt -- only the
                # prompt's own transport (below) changes.
                command.extend(["--resume", continuation.native_session_id])
            # Provider Prompt Transport / ARG_MAX Parity: augmented_prompt
            # (governance framing + this file's own augment_prompt_with_*
            # chain) can exceed Linux's per-argument execve() limit
            # (MAX_ARG_STRLEN) for a managed-machine working role, exactly
            # like the already-fixed Codex incident ("fix: pass Codex
            # prompts through stdin", eafeecd). `claude -p`'s own default
            # `--input-format text` reads the prompt from stdin when no
            # positional prompt argument is given -- confirmed live
            # against the installed Claude CLI. Never appended to argv;
            # reuses the exact same stream_input/communicate(input=...)
            # mechanism the image/stream-json branch above already uses.
            stream_input = augmented_prompt.encode("utf-8")
        executor_started_at = datetime.now(timezone.utc)

        process: asyncio.subprocess.Process | None = None
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # SS12.5: every CraftCore-managed native provider launch bound to a
        # product Workspace goes through the common confinement boundary,
        # or fails closed (caught below as a structural error).
        try:
            launch = confine_provider_launch(command, workspace_path=cwd, provider="claude")
        except (OSError, ProductRunConfinementError) as exc:
            # Managed Chat Agent Model + Reasoning Selection ADR section 26
            # Case A1: confinement failed before the process-launch attempt
            # boundary was ever reached -- invoked_* stays None.
            return self._build_result(
                reply="",
                error=f"Failed to start Claude: {exc}",
                executor_started_at=executor_started_at,
            )

        if stable_instructions is not None:
            # ADR SS5.8 steps 4/5: the final launch argv structurally
            # carries the native flag, the file is readable INSIDE the
            # confinement and not agent-writable, and its hash still equals
            # the established identity -- else fail before the provider.
            delivery_problem = _native_delivery_problem(
                launch, instruction_file, stable_instructions
            )
            if delivery_problem is not None:
                return self._instruction_delivery_failure(delivery_problem)

        # Managed Chat Agent Model + Reasoning Selection ADR section 8,
        # Implementation Correction Cycle (Blocker 3): `launch` is the
        # exact, final invocation about to be handed to the subprocess-
        # creation layer -- durably record invoked_* here, before
        # create_subprocess_exec is ever called. A raised exception here
        # prevents the provider process from ever being launched.
        if record_invocation is not None:
            await record_invocation(invoked_model, invoked_reasoning_effort)

        try:
            process = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                stdin=asyncio.subprocess.PIPE if stream_input is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(input=stream_input),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
            return self._build_result(
                reply="",
                error=f"Claude timed out after {self._timeout_seconds} seconds.",
                executor_started_at=executor_started_at,
                timed_out=True,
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
            raise
        except OSError as exc:
            # Case A2: the launch attempt was made (invoked_* already
            # durably recorded above) but process creation itself failed.
            return self._build_result(
                reply="",
                error=f"Failed to start Claude: {exc}",
                executor_started_at=executor_started_at,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        stdout = stdout_bytes.decode(errors="replace").strip()
        stderr = stderr_bytes.decode(errors="replace").strip()

        # Execution Continuity Foundation Phase 3 (docs/decisions/
        # execution-continuity-foundation-adr.md section 4.2/9): attempted
        # once, from the raw stdout, regardless of exit code -- Phase 3
        # Discovery verified live that Claude can print a JSON/JSONL result
        # containing "session_id" even when the process itself exits
        # non-zero (an application-level failure after the native session
        # was already created), mirroring codex_runner.py's own
        # "extract once, use on both the failure and success branch" shape.
        # A missing/malformed/empty stdout degrades to None here -- it
        # never raises and never changes exit_code/error.
        native_session_id = (
            _extract_native_session_id_from_stream_json_stdout(stdout)
            if uses_stream_json_output
            else _extract_native_session_id_from_json_stdout(stdout)
        )
        native_session_provider = NATIVE_SESSION_PROVIDER if native_session_id else None

        if process.returncode != 0:
            details = stderr or stdout or f"Claude exited with code {process.returncode}."
            return self._build_result(
                reply="",
                error=details,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
                native_session_id=native_session_id,
                native_session_provider=native_session_provider,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        parsed = (
            parse_claude_stream_json_result(stdout)
            if uses_stream_json_output
            else parse_claude_json_result(stdout)
        )
        if parsed.is_error:
            return self._build_result(
                reply="",
                error=parsed.error,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
                native_session_id=native_session_id,
                native_session_provider=native_session_provider,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
                provider_usage=parsed.provider_usage,
            )

        if not parsed.reply:
            return self._build_result(
                reply="",
                error="Claude completed without any text output.",
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                executor_started_at=executor_started_at,
                native_session_id=native_session_id,
                native_session_provider=native_session_provider,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        # Role Completion Reporting Epilogue ADR SS6.4/SS6.10: Claude Code's
        # `--output-format json`/`stream-json` result already resolves to
        # ONE assembled text field per turn (`parsed.reply`), so it is
        # itself already the turn's one Normalized Provider Text Event --
        # this reuses the shared, provider-neutral event-local declaration
        # extraction and prose-reconciliation contract as a singleton-event
        # list, purely so the same symptom-A fix (declaration-only replies
        # must never surface as "Claude completed without a response.")
        # applies identically to Codex/Claude/Gemini.
        reconciled = build_reconciled_turn_text([parsed.reply])
        collected = []
        if parsed.is_json_result:
            try:
                collected = collect_declared_artifacts(
                    staging, reconciled.produced_artifact_declarations
                )
            except Exception:
                logger.exception("Claude artifact staging processing failed")
        produced_artifacts = [
            ProducedArtifact(filename=item.filename, mime_type=item.mime_type, content=item.content)
            for item in collected
        ]

        if reconciled.status == "declarations_only":
            reply_text = describe_declarations_only(
                "Claude", reconciled, [item.filename for item in collected]
            )
        else:
            # "truly_empty" cannot occur here (parsed.reply was already
            # confirmed non-empty above); "has_text" uses the reconciled
            # prose directly.
            reply_text = reconciled.text or "Claude completed without a response."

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
            native_session_id=native_session_id,
            native_session_provider=native_session_provider,
            reconciled_text_status=reconciled.status,
            invoked_model=invoked_model,
            invoked_reasoning_effort=invoked_reasoning_effort,
            provider_usage=parsed.provider_usage,
        )

    def _instruction_delivery_failure(self, message: str) -> CodexRunResult:
        """ADR SS5.8: a pre-provider refusal -- the provider process was never
        launched (and no invocation was recorded).
        """
        return CodexRunResult(reply="", error=message, instruction_delivery_error=message)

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
        # Execution Continuity Foundation Phase 3: both default to None so
        # every existing caller (timeout/CancelledError/OSError branches,
        # none of which observe any stdout) keeps writing None exactly as
        # before.
        native_session_id: str | None = None,
        native_session_provider: str | None = None,
        reconciled_text_status=None,
        # Managed Chat Agent Model + Reasoning Selection ADR section 8:
        # every call site below is reached only after command construction
        # (this runner has no pre-invocation failure branch of its own
        # besides the ones that return a bare CodexRunResult directly,
        # before this method is ever called) -- so every caller passes
        # the same invoked_model/invoked_reasoning_effort computed once in
        # _run_prompt_with_staging.
        invoked_model: str | None = None,
        invoked_reasoning_effort: str | None = None,
        provider_usage: dict | None = None,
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
            native_session_id=native_session_id,
            native_session_provider=native_session_provider,
            reconciled_text_status=reconciled_text_status,
            invoked_model=invoked_model,
            invoked_reasoning_effort=invoked_reasoning_effort,
            provider_usage=provider_usage,
        )


def _native_delivery_problem(
    launch,
    instruction_file: MaterializedInstructionFile | None,
    stable_instructions: StableInstructionSet,
) -> str | None:
    """ADR SS5.8 steps 4-5 for the final, confined launch. Returns a problem
    description or None."""
    if instruction_file is None:
        return "the stable instruction file was not materialized for this launch"
    argv = list(launch.argv)
    if str(instruction_file.path) not in argv or "--append-system-prompt-file" not in argv:
        return "the launch command does not carry the native instruction flag"
    confinement = getattr(launch, "confinement", None)
    if confinement is not None:
        # Readable inside the sandbox, and not inside an agent-writable root.
        if not path_is_readable_in_confinement(instruction_file.path, confinement):
            return "the instruction file is not readable inside the confinement"
        resolved = instruction_file.path.resolve()
        for writable in confinement.writable_roots:
            if is_path_inside_directory(resolved, writable):
                return "the instruction file lies inside an agent-writable tree"
    try:
        reverify_instruction_file(instruction_file, stable_instructions.identity.stable_instruction_set_hash)
    except InstructionDeliveryUnavailable as exc:
        return exc.message
    return None


def _tail(value: str, limit: int = TAIL_LIMIT) -> str:
    if len(value) <= limit:
        return value
    return value[-limit:]
