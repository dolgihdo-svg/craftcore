"""Runs one Qwen Code CLI chat turn (headless `--output-format json` mode)
and returns a CodexRunResult-shaped reply.

This is the Qwen analogue of claude_runner.ClaudeRunner / mimo_runner.py /
codex_runner.py. Qwen Code Chat Executor Foundation Phase A
(docs/decisions/qwen-code-chat-executor-foundation-phase1-adr.md)
establishes this runner seam only: command construction, subprocess
lifecycle, process-group cancellation, and a minimal success-path result
parser. There is no QwenCodeChatExecutor and no ChatExecutionRouter
registration yet, and `agent_registry.py` is not touched by this phase --
`execution_supported` for a future `qwen-code-cli` provider stays `False`
throughout, exactly like every other phase of this platform's Activation
Gate discipline.

Qwen Code Chat Executor Foundation Phase B adds result normalization on
top of that seam: success / provider_error / auth_error /
invalid_configuration classification, and the confirmed
`is_error:false`-despite-a-real-provider-auth-failure trap is now closed
(`stats.models.*.api.totalErrors` is cross-checked, not just
`subtype`/`is_error`). `permission_denials`, when present, is carried as
a diagnostic signal only -- never treated as an error by itself. This
classification is local to this module (no shared, cross-agent
`AgentResultNormalizer` is introduced -- a single consumer does not
justify one). `working_tree_changed` diagnostics remain out of scope
(Phase D). This module recognizes only evidence-backed shapes, each
traced to a real captured fixture; anything unrecognized is returned as a
generic, safe error -- never guessed at as a successful reply.

Text-only for this phase: image_paths is accepted only so this runner
satisfies the same ChatExecutor-facing signature as the other runners. No
image flag is ever appended to the Qwen command in this phase -- the
Activation Gate probe never exercised or confirmed image support.

Plain-text structured-output fallback (Real Agent Artifact Producer Phase 4,
Qwen Code Inline-Content Architecture -- Plain-Text Structured-Output
Fallback -- see docs/decisions/real-agent-artifact-producer-phase4-qwen-
code-plain-text-fallback-adr.md, Accepted, Revision 1): one narrow, exact-
signature-gated exception to the fail-closed classification above. When
the installed Qwen Code CLI reports the exact known "model produced plain
text instead of calling structured_output" `error_during_execution`
failure, and the model's full answer text is still independently
recoverable from the chronologically last `type=="assistant"` event in the
same stdout, that text is returned as an ordinary successful, text-only
result -- never a retried or re-executed model call, and never a
fabricated Artifact. Every other classification path above is unchanged.

Artifact output (Real Agent Artifact Producer Phase 4, Qwen Code
Inline-Content Artifact Producer Architecture -- see docs/decisions/
real-agent-artifact-producer-phase4-qwen-code-inline-content-adr.md) is
delivered inline, base64-encoded, inside the model's own schema-validated
structured response -- never through a filesystem staging directory, and
never through `write_file`/`edit`/shell: those tools are available for ordinary
Workspace work (Revision 2, SS19.2), but Artifact delivery stays exclusively
the schema's `artifact` field. A fixed
`--json-schema` flag registers the CLI's own `structured_output` tool,
requiring every response (file or not) to conform to
`qwen_artifact_producer.ARTIFACT_RESPONSE_SCHEMA`. This supersedes the
earlier write_file/staging direction (Qwen Code Supersession ADR), now
Historical: three independent, live-evidence-backed investigations found
that direction closed, not merely paused, and the CLI's own documented
`--json-schema` mechanism resolves the problem without reopening any of
the risk those investigations found unacceptable.

Native Chat continuity (Execution Continuity Foundation Phase 4, see
docs/decisions/execution-continuity-foundation-adr.md): this runner
captures Qwen's native `session_id` (present on every event of the
`--output-format json` stream, from the initial `system`/`init` event
onward) whenever it is observable in stdout, independent of whether the
same stdout is later classified as a success or an error kind, and
accepts an optional `QwenContinuationRequest` that invokes exact native
resume (`-r <session_id>`) instead of a fresh invocation. Capture and
result classification are separate concerns: this phase never weakens or
redesigns the existing success/provider_error/auth_error/
invalid_configuration classification above to make room for continuity.
"""

import asyncio
import json
import logging
import os
import shutil
import signal
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .agent_model_config import resolve_agent_model
from .chat_execution_timeout import resolve_chat_execution_timeout_seconds
from .path_safety import is_path_inside_directory
from .product_run_confinement import (
    ProductRunConfinementError,
    confine_provider_launch,
    path_is_readable_in_confinement,
)
from .vault_secret_store import DEEPSEEK_API_KEY, VaultSecretUnavailableError, resolve_standard_secret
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
from .workspace_artifact_catalog import (
    augment_prompt as augment_prompt_with_artifact_catalog,
    dynamic_catalog_block,
)
from .workspace_memory_catalog import (
    augment_prompt as augment_prompt_with_memory_catalog,
    dynamic_catalog_block as dynamic_memory_block,
)
from .codex_runner import CodexRunResult, InvocationRecorder, ProducedArtifact
from .role_execution import GovernanceSnapshot, apply_governance_framing, frame_user_task
from .stable_instruction_set import (
    QWEN_SYSTEM_IDENTITY_ENV,
    InstructionDeliveryUnavailable,
    MaterializedInstructionFile,
    StableInstructionSet,
    materialize_instruction_file,
    remove_instruction_file,
    reverify_instruction_file,
)
from .qwen_artifact_producer import (
    augment_prompt,
    build_json_schema_argument,
    extract_artifact,
)

QWEN_EXECUTABLE = "qwen"
# Fixed Phase 1 default/provider: DeepSeek only, no generic provider
# selection. QWEN_CHAT_MODEL remains the static fallback and an operator
# may override it through the environment variable of the same name.
QWEN_CHAT_MODEL = "deepseek-v4-flash"
QWEN_CHAT_BASE_URL = "https://api.deepseek.com/v1"
QWEN_CHAT_TIMEOUT_SECONDS_ENV = "QWEN_CHAT_TIMEOUT_SECONDS"
TAIL_LIMIT = 4000
# Execution Continuity Foundation Phase 4 (docs/decisions/
# execution-continuity-foundation-adr.md section 4.2/9): the immutable
# provider identity CodexRunResult.native_session_provider is stamped
# with once a native Qwen session id is captured -- matches
# chat_runs.native_session_provider's closed value set. Deliberately NOT
# the same string as chat_execution.QWEN_AGENT_ID ("qwen_code",
# underscore) -- mirrors claude_runner.NATIVE_SESSION_PROVIDER's own
# reasoning exactly: main.py's explicit _AGENT_NATIVE_SESSION_PROVIDER_MAP
# is the single place that translates between the two, never string
# equality or a mechanical underscore-to-hyphen transform. Defined as its
# own literal here -- not imported from chat_execution.py -- for the same
# reason codex_runner.NATIVE_SESSION_PROVIDER and
# claude_runner.NATIVE_SESSION_PROVIDER are each defined locally: chat_
# execution.py already imports from this module, so the reverse import
# would be a cycle.
NATIVE_SESSION_PROVIDER = "qwen-code"
# Chat Run Cancellation Foundation Phase 1: how long to wait for the whole
# process group to exit after each signal before escalating, mirroring
# mimo_runner.py's/pty_process.py's own default.
PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS = 3.0

logger = logging.getLogger("ai_platform.qwen_code_runner")

# Result Normalization Policy (ADR SS6, Phase B).
_KIND_SUCCESS = "success"
_KIND_PROVIDER_ERROR = "provider_error"
_KIND_AUTH_ERROR = "auth_error"
_KIND_INVALID_CONFIGURATION = "invalid_configuration"

# Evidence-only marker list (Qwen Activation Gate probe, phase2_default.stdout.json
# / phase2_truedefault.stdout.json): the one real `subtype=="error_during_execution"`
# message text observed so far is "No auth type is selected. Please configure an
# auth type (e.g. via settings or `--auth-type`) before running in non-interactive
# mode." Deliberately kept to this single confirmed marker rather than guessing at
# additional wording no live run has ever produced -- extend only when a new
# real error_during_execution shape is captured.
_AUTH_ERROR_MARKERS: tuple[str, ...] = ("auth type",)

# Plain-Text Structured-Output Fallback (docs/decisions/real-agent-
# artifact-producer-phase4-qwen-code-plain-text-fallback-adr.md, Accepted,
# Revision 1, SS2.2-SS2.3): the exact, currently-observed literal prefix
# owned by the installed @qwen-code/qwen-code@0.15.10 CLI -- not a
# documented, versioned, or semver-stable error code. An upstream CLI
# upgrade could change this wording without notice; per the ADR's named,
# accepted risk this fallback then simply stops activating (degrading
# safely back to today's existing fail-closed behavior), it does not
# misclassify more broadly. A future CLI version upgrade requires explicit
# regression verification of this specific literal (ADR SS2.5).
EXACT_KNOWN_QWEN_PLAIN_TEXT_STRUCTURED_OUTPUT_PREFIX = (
    "Model produced plain text instead of calling the structured_output "
    "tool as required by --json-schema"
)

# Fixed, platform-controlled command policy (ADR SS5; Real Agent Artifact
# Producer Phase 4, Qwen Code Inline-Content Artifact Producer
# Architecture SS2.1 item 2): always present, never derived from, or
# overridable by, chat prompt content or function input.
# `--approval-mode default` was confirmed live (Qwen Activation Gate
# probe) to block write_file/run_shell_command without hanging in
# headless mode; `--yolo`/`auto-edit` are never used here -- the same
# unattended-auto-approval risk that froze Aider Chat. This flag set
# deliberately carries no `--allowed-tools` entry: Agent Capability Parity
# (inline-content ADR Revision 2 SS19.2, Managed Coding-Agent Development
# Environment ADR Revision 3 D.3) supersedes the earlier "shell stays
# unauthorized" rule, and the whole-tool allow rules for `run_shell_command`,
# `monitor`, `edit` and `write_file` are added only by the confined launch
# boundary (`product_run_confinement._apply_qwen_permission_axis`), never
# here, so they exist only inside the confinement. `--json-schema` (added separately below, as its own small,
# fixed, platform-controlled argv value -- never the prompt itself, which
# travels through stdin, see Provider Prompt Transport / ARG_MAX Parity
# above) is what makes file delivery possible instead.
_QWEN_FIXED_FLAGS: tuple[str, ...] = (
    "--output-format",
    "json",
    "--approval-mode",
    "default",
    "--auth-type",
    "openai",
    # PEO Enforcement Foundation (docs/decisions/
    # peo-enforcement-foundation-adr.md SS5.13, Q-D): CraftCore MUST NOT
    # rely on Qwen's implicit chat-recording default. `--chat-recording`
    # explicitly enables session persistence for BOTH the initial turn and
    # every `-r <id>` resume turn (fixed flags are always appended), so a
    # PEO pause always has a resumable native session to resume. Verified
    # against the installed Qwen 0.15.10: the flag is a yargs boolean
    # (`--chat-recording  Enable chat recording to disk. If false, chat
    # history is not saved and --continue/--resume will not work.`) and
    # the bare form parses cleanly composed after `--auth-type openai` and
    # before `-r <id>`.
    "--chat-recording",
)


@dataclass(frozen=True)
class QwenContinuationRequest:
    """Execution Continuity Foundation Phase 4: the smallest input this
    runner needs to invoke `qwen ... -r <id>` instead of a fresh
    invocation. Deliberately narrower than
    chat_execution.ChatContinuationRequest (which also carries
    native_session_provider, meaningful at the executor-selection layer)
    -- at this layer the provider is implied by QwenCodeRunner itself,
    mirroring codex_runner.CodexContinuationRequest's and
    claude_runner.ClaudeContinuationRequest's own docstrings exactly,
    including the same reason for not importing
    chat_execution.ChatContinuationRequest here instead.
    """

    native_session_id: str


@dataclass(frozen=True)
class QwenModelSelection:
    """Managed Chat Agent Model + Reasoning Selection ADR
    (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    section 8, section 21, section 31): the Run's already-validated
    requested_model/requested_reasoning_effort, narrowed to this runner's
    own module -- mirrors CodexModelSelection's/ClaudeModelSelection's own
    docstrings exactly, including the same circular-import reason.
    `model is None` means Provider Default (section 23): falls back to
    the existing `resolve_agent_model("QWEN_CHAT_MODEL", ...)` chain
    unchanged. `reasoning_effort` is accepted for interface uniformity
    but never applied -- Discovery, 2026-09-17: neither the installed
    `qwen` CLI (`qwen --help` exposes no reasoning/effort flag) nor
    DeepSeek's OpenAI-compatible endpoint this runner talks to exposes a
    separate reasoning/effort axis; the Model Catalog correctly reports
    an empty `supported_reasoning_effort_values` for every Qwen model, so
    backend validation (ADR section 20) already rejects any non-`None`
    effort before this runner is ever reached.
    """

    model: str | None
    reasoning_effort: str | None


@dataclass(frozen=True)
class _QwenParsedResult:
    """Phase B result classification (ADR SS6).

    `kind` is one of `_KIND_SUCCESS`, `_KIND_PROVIDER_ERROR`,
    `_KIND_AUTH_ERROR`, or `_KIND_INVALID_CONFIGURATION`. `reply` carries
    the extracted assistant text, only ever populated for `_KIND_SUCCESS`
    -- under the inline-content architecture, this is
    `structured_result["reply"]`, not the CLI event's raw `result` string
    (ADR SS2.5: "the extracted reply field becomes the chat message text
    in every respect that parsed.reply serves today"). `structured_result`
    carries the full schema-conformant dict (`reply` and `artifact`) for
    `_KIND_SUCCESS` only, so the caller can independently validate and
    extract `artifact` (SS2.6) -- this module performs no artifact
    validation itself. The one exception is the Plain-Text Structured-
    Output Fallback (real-agent-artifact-producer-phase4-qwen-code-plain-
    text-fallback-adr.md): on that one recovered path, `kind` is still
    `_KIND_SUCCESS` and `reply` is the recovered assistant text, but
    `structured_result` stays `None` -- no schema-conformant payload was
    ever produced, and none is fabricated. `message` carries a safe, human-readable
    explanation for every non-success kind. `permission_denials` is
    diagnostic-only metadata (ADR SS8/SS11 of the earlier staging
    decision, unchanged by this one): its presence never changes `kind`
    by itself -- a run that completed successfully after having one or
    more tool calls denied under `--approval-mode default` is still
    `_KIND_SUCCESS`.
    """

    kind: str
    reply: str | None = None
    structured_result: dict | None = None
    message: str | None = None
    permission_denials: tuple[dict, ...] = ()


def identity_file_delivery_problem(
    launch,
    instruction_file: MaterializedInstructionFile | None,
    stable_instructions: StableInstructionSet,
) -> str | None:
    """ADR SS5.8 steps 4-5 / SS19.4 for the final, confined Qwen launch (both
    execution paths). Returns a problem description or None."""
    if instruction_file is None:
        return "the stable instruction file was not materialized for this launch"
    if (launch.env or {}).get(QWEN_SYSTEM_IDENTITY_ENV) != str(instruction_file.path):
        return "the launch environment does not carry the native instruction file variable"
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


class QwenCodeRunner:
    def __init__(self) -> None:
        self._timeout_seconds = resolve_chat_execution_timeout_seconds(QWEN_CHAT_TIMEOUT_SECONDS_ENV)

    async def run_prompt_async(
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
        # Session-Scoped Stable Instruction Delivery ADR SS19.4: when given, this
        # launch is in `native_system` mode -- the full SIS goes through the
        # identity file named by `QWEN_SYSTEM_IDENTITY_MD` and the conversation
        # input carries ONLY dynamic content. None = `conversation_legacy`,
        # today's behavior exactly.
        stable_instructions: StableInstructionSet | None = None,
    ) -> CodexRunResult:
        instruction_file: MaterializedInstructionFile | None = None
        if stable_instructions is not None:
            # ADR SS5.3/SS5.8 steps 2/4: an ephemeral, content-addressed file
            # outside every Workspace, hash-verified after writing. Failure is a
            # pre-provider `instruction_delivery_unavailable` -- never a silent
            # fallback to conversation delivery.
            try:
                instruction_file = materialize_instruction_file(stable_instructions)
            except InstructionDeliveryUnavailable as exc:
                return CodexRunResult(reply="", error=exc.message, instruction_delivery_error=exc.message)
        try:
            return await self._run_prompt(
                workspace_path=workspace_path,
                prompt=prompt,
                image_paths=image_paths,
                execution_mode=execution_mode,
                continuation=continuation,
                governance=governance,
                model_selection=model_selection,
                record_invocation=record_invocation,
                stable_instructions=stable_instructions,
                instruction_file=instruction_file,
            )
        finally:
            # Synchronous, so a cancellation of the awaited run cannot skip it.
            remove_instruction_file(instruction_file)

    async def _run_prompt(
        self,
        *,
        stable_instructions: StableInstructionSet | None,
        instruction_file: MaterializedInstructionFile | None,
        workspace_path: str,
        prompt: str,
        image_paths: list[str] | None = None,
        execution_mode: str = "Auto",
        # Execution Continuity Foundation Phase 4: optional, defaults to
        # None so every existing call site keeps its current fresh-
        # invocation behavior unchanged -- mirrors
        # CodexRunner.run_prompt_async's/ClaudeRunner.run_prompt_async's
        # own continuation parameter.
        continuation: QwenContinuationRequest | None = None,
        # Role Execution Foundation (docs/decisions/
        # role-execution-foundation-adr.md SS3.6): mirrors
        # CodexRunner.run_prompt_async's/ClaudeRunner.run_prompt_async's
        # own `governance` parameter exactly.
        governance: GovernanceSnapshot | None = None,
        # Managed Chat Agent Model + Reasoning Selection ADR section 21,
        # section 31: optional, defaults to None (Provider Default,
        # section 23 -- the existing resolve_agent_model() ENV/default
        # chain applies unchanged).
        model_selection: QwenModelSelection | None = None,
        # Managed Chat Agent Model + Reasoning Selection ADR section 8,
        # Implementation Correction Cycle (Blocker 3): see
        # codex_runner.InvocationRecorder's own docstring for the exact
        # call-timing contract this runner honors identically.
        record_invocation: InvocationRecorder | None = None,
    ) -> CodexRunResult:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.exists() or not cwd.is_dir():
            return CodexRunResult(reply="", error=f"Workspace does not exist: {cwd}")

        executable_path = shutil.which(QWEN_EXECUTABLE)
        if executable_path is None:
            return CodexRunResult(reply="", error=f"Qwen command not found: {QWEN_EXECUTABLE}")

        # Secure Credentials Vault Foundation Phase 1 ADR §5.8.2: the
        # canonical DeepSeek Standard Secret is resolved server-side (Vault
        # first, transitional env fallback only when no Vault record
        # exists) and injected below into this one child's `base_env` only.
        # A stored-but-unresolvable record fails this run closed (§5.8.3).
        try:
            api_key = await resolve_standard_secret(DEEPSEEK_API_KEY, env_var="DEEPSEEK_API_KEY") or ""
        except VaultSecretUnavailableError:
            return CodexRunResult(
                reply="",
                error="The stored DeepSeek API Key could not be resolved for Qwen Code CLI.",
            )
        if not api_key:
            return CodexRunResult(
                reply="",
                error="DEEPSEEK_API_KEY is not configured for Qwen Code CLI.",
            )

        # Provider Prompt Transport / ARG_MAX Parity (Implementation,
        # 2026-09-12): the governed prompt (governance framing + this
        # file's own augment_prompt chain, including the structured-output
        # instruction) is no longer bound into a `--prompt=<value>` argv
        # element -- it can exceed Linux's per-argument execve() limit
        # (MAX_ARG_STRLEN) for a managed-machine working role, exactly like
        # the already-fixed Codex incident ("fix: pass Codex prompts
        # through stdin", eafeecd). The installed Qwen Code CLI's own
        # bundled source (Discovery, 2026-09-12) confirms piped stdin is a
        # first-class, CLI-recognized prompt input in this exact headless
        # shape (`--output-format json`, no `--prompt`/positional query,
        # stdin not a TTY): its own `--json-schema` argument-validation
        # explicitly accepts "piped via stdin" as an alternative to
        # `-p`/positional, and its non-interactive body prepends stdin
        # content to the (now empty) `--prompt`/positional value before
        # dispatch. The historical flag-name-collision risk this comment
        # block used to document (a prompt of literally "--yolo" or
        # "--debug" being reinterpreted as that flag by Qwen's yargs
        # parser) is moot once the prompt is never an argv token at all --
        # stdin content is never re-parsed as CLI flags.
        # `--json-schema=<value>` still uses the `=`-bound single-argv
        # form (confirmed live: the CLI's yargs parser accepts an inline
        # JSON literal this way, with no `@file` reference and no new
        # filesystem write) -- it is a small, platform-controlled, fixed
        # schema, never proportional to prompt/user content.
        #
        # Chat Run Outcome Foundation Phase 5 (Qwen Code CLI Parity) SS3.3:
        # composed in the opposite relative order from every other
        # participating agent. Elsewhere (Codex/Claude/MiMo/Gemini), the
        # Outcome instruction wraps *outside* the artifact instruction, so
        # its own text is simply the last thing appended. For Qwen,
        # `qwen_artifact_producer.augment_prompt()` is not just another
        # declaration instruction -- it establishes the whole
        # `--json-schema` output contract and states the general rule that
        # any other fenced-block instruction's content belongs inside the
        # `reply` string value. That rule must stay the last thing the
        # model reads so it governs the newly added Outcome instruction
        # too, so the Outcome instruction is composed *inside* (first),
        # not outside, `qwen_artifact_producer.augment_prompt()`.
        # Agent Tool Invocation Foundation: the Outcome/Tool Invocation/
        # Workspace Artifact instructions are composed *inside*
        # (innermost), never outside, qwen_artifact_producer.augment_prompt(),
        # so its own fenced `reply` rule stays the last instruction the
        # model reads. Role Execution Foundation (docs/decisions/
        # role-execution-foundation-adr.md SS3.6): governance framing is
        # applied strictly *outside* this entire existing chain's output --
        # the same shared point Codex/Claude use, right after their own
        # augment_prompt_with_* chain and before command construction. Only
        # inert `[/User Task]` markup follows qwen_artifact_producer's own
        # instruction inside the governed prompt, so its "last thing the
        # model reads" invariant is preserved.
        if stable_instructions is not None:
            # SIS ADR SS19.4 (I4): `native_system` -- every stable block, including
            # the structured-output instruction above, is in the SIS delivered
            # through the identity file and is NOT repeated here. The input is
            # only the dynamic content: the operator message / Tool Result / PEO
            # result / epilogue request (`prompt`), the current Artifact list and
            # the Memory block, under the preserved [User Task] separator for a
            # governed Run.
            qwen_governed_prompt = frame_user_task(
                f"{prompt}\n\n{dynamic_catalog_block(str(cwd))}\n\n{dynamic_memory_block(str(cwd))}",
                governance,
            )
        else:
            qwen_augmented_prompt = augment_prompt(
                augment_prompt_with_outcome(
                    augment_prompt_with_memory_catalog(
                        augment_prompt_with_artifact_catalog(
                            augment_prompt_with_tool_catalog(augment_prompt_with_tool_invocation(prompt)),
                            workspace_path=str(cwd),
                        ),
                        workspace_path=str(cwd),
                    )
                )
            )
            qwen_governed_prompt = apply_governance_framing(qwen_augmented_prompt, governance)
        # Managed Chat Agent Model + Reasoning Selection ADR section 21
        # item 1, section 31: an explicit model_selection.model always
        # takes precedence over resolve_agent_model()'s ENV/default chain
        # -- it is never additionally consulted for this Run.
        invoked_model = (
            model_selection.model
            if model_selection is not None and model_selection.model is not None
            else resolve_agent_model("QWEN_CHAT_MODEL", QWEN_CHAT_MODEL)
        )
        # See QwenModelSelection's own docstring: no reasoning/effort
        # mechanism exists for Qwen Code CLI/DeepSeek today.
        invoked_reasoning_effort = None
        command = [
            executable_path,
            "-m",
            invoked_model,
            f"--json-schema={build_json_schema_argument()}",
        ]
        command.extend(_QWEN_FIXED_FLAGS)
        if continuation is not None:
            # Execution Continuity Foundation Phase 4 (docs/decisions/
            # execution-continuity-foundation-adr.md section 4.3): exact
            # native resume -- confirmed live by Phase 4 Discovery that
            # `-r <session_id>` composes cleanly appended after this exact
            # fixed-flag/`--json-schema` production command shape (the
            # prompt itself no longer occupies an argv position at all --
            # Provider Prompt Transport / ARG_MAX Parity, above). Never
            # `-c`/`--continue` (implicit "latest session for
            # the current project" -- exactly the ambiguous mechanism the
            # accepted ADR rejects), never `--session-id` (assigns a NEW
            # session id for this run rather than resuming an existing
            # one), and never any filesystem/mtime/session-picker-based
            # selection -- `-r <id>` targets only the exact native session
            # CraftCore has already identity- and workspace-validated
            # (ADR section 4.4/4.5) before constructing this request.
            command.extend(["-r", continuation.native_session_id])

        # OPENAI_API_KEY/OPENAI_BASE_URL only -- never --openai-api-key,
        # which would place the credential in argv, visible to any local
        # `ps` listing (confirmed avoidable and confirmed working via env
        # vars during the Activation Gate probe). No other env var is
        # added or removed; the rest of the process environment is
        # inherited unchanged, exactly like every other runner.
        env = dict(os.environ)
        env["OPENAI_API_KEY"] = api_key
        env["OPENAI_BASE_URL"] = QWEN_CHAT_BASE_URL

        executor_started_at = datetime.now(timezone.utc)

        process: asyncio.subprocess.Process | None = None
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # SS12.5: confined common launch boundary, or fail closed. `env`
        # carries the provider-specific OPENAI_* auth inputs; the
        # sanitizer keeps exactly those (category B) and drops the rest.
        try:
            launch = confine_provider_launch(
                command,
                workspace_path=cwd,
                provider="qwen",
                base_env=env,
                **(
                    {"qwen_system_identity_file": instruction_file.path}
                    if stable_instructions is not None and instruction_file is not None
                    else {}
                ),
            )
        except (OSError, ProductRunConfinementError) as exc:
            # Managed Chat Agent Model + Reasoning Selection ADR section 26
            # Case A1: confinement failed before the process-launch attempt
            # boundary was ever reached -- invoked_* stays None.
            return self._build_result(
                reply="",
                error=f"Failed to start Qwen: {exc}",
                executor_started_at=executor_started_at,
            )

        if stable_instructions is not None:
            # ADR SS5.8 steps 4/5, SS19.4: the final launch environment carries the
            # identity-file variable, the file is readable INSIDE the confinement
            # and not agent-writable, and its hash still equals the established
            # identity -- else fail before the provider.
            delivery_problem = identity_file_delivery_problem(launch, instruction_file, stable_instructions)
            if delivery_problem is not None:
                return CodexRunResult(reply="", error=delivery_problem, instruction_delivery_error=delivery_problem)

        # Managed Chat Agent Model + Reasoning Selection ADR section 8,
        # Implementation Correction Cycle (Blocker 3): `launch` is the
        # exact, final invocation about to be handed to the subprocess-
        # creation layer -- durably record invoked_* here, before
        # create_subprocess_exec is ever called.
        if record_invocation is not None:
            await record_invocation(invoked_model, invoked_reasoning_effort)

        try:
            # start_new_session=True is required, not optional -- the
            # Qwen Activation Gate cancellation probe confirmed a real
            # qwen(node) -> bash -> sleep process tree when a shell tool
            # is invoked, and a plain SIGINT to only the tracked root PID
            # left bash/sleep alive for a confirmed 2+ second window
            # after the parent was already gone. This makes the process
            # (and any shell-tool descendant it spawns) the leader of its
            # own new process group, so cancellation can reach both via
            # os.killpg -- the same fix already proven for Mimo.
            process = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                # Provider Prompt Transport / ARG_MAX Parity: the governed
                # prompt now travels through stdin, not argv (see the
                # command-construction comment above).
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(input=qwen_governed_prompt.encode("utf-8")),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            await _terminate_process_group(process)
            return self._build_result(
                reply="",
                error=f"Qwen timed out after {self._timeout_seconds} seconds.",
                executor_started_at=executor_started_at,
                timed_out=True,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )
        except asyncio.CancelledError:
            # Shielded so a second cancellation arriving while this
            # cleanup is in flight cannot abandon it before the process
            # group is actually confirmed gone -- mirrors mimo_runner.py
            # exactly.
            await asyncio.shield(_terminate_process_group(process))
            raise
        except OSError as exc:
            # Case A2: the launch attempt was made (invoked_* already
            # durably recorded above) but process creation itself failed.
            return self._build_result(
                reply="",
                error=f"Failed to start Qwen: {exc}",
                executor_started_at=executor_started_at,
                invoked_model=invoked_model,
                invoked_reasoning_effort=invoked_reasoning_effort,
            )

        stdout = _normalize(stdout_bytes.decode(errors="replace"))
        stderr = _normalize(stderr_bytes.decode(errors="replace"))

        # Execution Continuity Foundation Phase 4 (docs/decisions/
        # execution-continuity-foundation-adr.md section 4.2/9): attempted
        # unconditionally and independently of _parse_qwen_result() below --
        # Phase 4 Discovery confirmed live that `session_id` remains
        # observable in stdout even when the very same stdout is classified
        # as a non-success kind (the confirmed is_error:false/
        # totalErrors>0 provider-error trap was reproduced live with a
        # resume already in progress). Native-session capture and result
        # classification are separate concerns; this extraction never
        # influences, and is never influenced by, `parsed.kind`. A missing
        # or malformed session_id degrades to None here -- it never raises
        # and never turns an otherwise successful reply into a failure.
        native_session_id = _extract_native_session_id(stdout)
        native_session_provider = NATIVE_SESSION_PROVIDER if native_session_id else None

        # Agent Capability Parity (Qwen inline-content ADR Revision 2 SS19.4 /
        # Managed Coding-Agent Development Environment ADR D.12): the minimal
        # shell-registration diagnostic -- which tools Qwen actually exposed
        # in its `system`/`init` event. Names only; never prompts, env or
        # credentials. Diagnostic signal, never changes the result.
        init_tools = _extract_init_tool_names(stdout)
        if init_tools is not None:
            logger.info(
                "qwen_init_tools count=%d shell_registered=%s names=%s",
                len(init_tools),
                "run_shell_command" in init_tools,
                ",".join(init_tools),
            )

        parsed = _parse_qwen_result(stdout)
        if parsed.permission_denials:
            # Diagnostic signal only (ADR SS8/SS11) -- never changes
            # `kind`/success by itself. Logged, not surfaced through
            # CodexRunResult: that shared result type stays unchanged in
            # this phase (ADR SS3, "Explicitly unchanged by this
            # decision").
            logger.info(
                "qwen_permission_denials count=%d tools=%s",
                len(parsed.permission_denials),
                ",".join(
                    sorted({str(denial.get("tool_name", "?")) for denial in parsed.permission_denials})
                ),
            )

        if parsed.kind != _KIND_SUCCESS:
            details = parsed.message or stderr or stdout or f"Qwen exited with code {process.returncode}."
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

        # Real Agent Artifact Producer Phase 4 (Qwen Code Inline-Content
        # Artifact Producer Architecture) SS2.1 item 4, SS2.6: parsed only
        # on this confirmed-success path (produced_artifacts is populated
        # only on a fully successful Qwen execution, matching every other
        # producer's success-only population rule). `extract_artifact`
        # itself never raises -- an artifact that fails any integrity
        # check is rejected (logged, diagnostic only), degrading to a
        # text-only reply. The try/except here is the same mandatory,
        # fail-safe wrapper the earlier staging implementation used
        # around `collect_declared_artifacts()`: it keeps an unexpected
        # exception from propagating and failing an otherwise-successful
        # Qwen Chat Run, mirroring mimo_runner.py's identical guard.
        artifact, rejection = None, None
        # Set on every _KIND_SUCCESS path except the Plain-Text
        # Structured-Output Fallback (real-agent-artifact-producer-phase4-
        # qwen-code-plain-text-fallback-adr.md SS2.6), where it stays
        # `None` by design -- this guard already, unmodified, keeps
        # `produced_artifacts` empty for that path without any new
        # artifact-suppression logic.
        if parsed.structured_result is not None:
            try:
                artifact, rejection = extract_artifact(parsed.structured_result)
            except Exception:
                logger.exception("Qwen artifact extraction failed")
                artifact, rejection = None, None
        if rejection is not None:
            logger.warning("qwen_artifact_rejected reason=%s", rejection.reason)
        produced_artifacts = [artifact] if artifact is not None else []

        # Agent Tool Invocation Foundation: parsed directly from
        # `structured_result["reply"]`, same reasoning as the Outcome parse
        # just below -- Qwen's artifact is a separate schema field, never
        # text embedded in `reply`, so there is no ProducedArtifact
        # stripping step for this parse to follow either.
        tool_invocation_reply, tool_invocations = parse_tool_invocation_declarations(parsed.reply or "")

        # Chat Run Outcome Foundation Phase 5 (Qwen Code CLI Parity) SS3.4:
        # parsed directly from `structured_result["reply"]`
        # (`parsed.reply`), not after a ProducedArtifact-stripping step --
        # unlike Codex/Claude/MiMo/Gemini, Qwen's artifact is a separate
        # schema field (`structured_result["artifact"]`, handled above),
        # never text embedded in `reply`, so there is no stripping step
        # for this parse to follow. A missing or malformed declaration
        # degrades to outcome=None here -- it never raises and never
        # changes exit_code/error, so it can never turn this successful
        # run into a failure.
        reply, outcome, outcome_summary = parse_outcome_declaration(tool_invocation_reply)

        return self._build_result(
            reply=reply,
            error="",
            exit_code=process.returncode,
            stdout=stdout,
            stderr=stderr,
            executor_started_at=executor_started_at,
            produced_artifacts=produced_artifacts,
            outcome=outcome,
            outcome_summary=outcome_summary,
            tool_invocations=tool_invocations,
            native_session_id=native_session_id,
            native_session_provider=native_session_provider,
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
        # Execution Continuity Foundation Phase 4: both default to None so
        # every existing caller (timeout/CancelledError/OSError branches,
        # none of which observe any stdout) keeps writing None exactly as
        # before -- mirrors claude_runner.ClaudeRunner._build_result's own
        # two continuity parameters.
        native_session_id: str | None = None,
        native_session_provider: str | None = None,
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
            native_session_id=native_session_id,
            native_session_provider=native_session_provider,
            invoked_model=invoked_model,
            invoked_reasoning_effort=invoked_reasoning_effort,
        )


async def _terminate_process_group(
    process: asyncio.subprocess.Process | None,
    timeout_seconds: float = PROCESS_GROUP_TERMINATION_TIMEOUT_SECONDS,
) -> None:
    """Terminate the whole process group `process` was started in.

    Local reimplementation of mimo_runner.py's own
    _terminate_process_group() shape (SIGTERM, wait, escalate to SIGKILL
    only if the group is still alive) -- not imported, mirroring how this
    platform already keeps each runner's own subprocess-lifecycle code
    self-contained rather than sharing it across agents. Requires the
    caller to have started `process` with start_new_session=True.
    """
    if process is None or process.returncode is not None:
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
    time this is called, the same tolerance mimo_runner.py's own
    _signal_process_group() already applies.
    """
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _parse_qwen_result(stdout: str) -> _QwenParsedResult:
    """Phase B result classification (ADR SS6), extended by the
    inline-content Artifact Producer Architecture (SS2.1 item 4, SS2.5) to
    extract `structured_result` on the success path.

    Confirmed live (Qwen Activation Gate probe; re-confirmed live by the
    bounded checksum-algorithm experiment against the fixed `--json-schema`
    command): a completed invocation's stdout is a JSON array of events
    (buffered `--output-format json`), whose terminal element has
    `type=="result"`.

    Classification, in the order applied:
    1. `invalid_configuration` -- stdout is empty, is not valid JSON, has
       no `type=="result"` event, that event's `result` field is empty, or
       (new) that event claims `subtype=="success"` but carries no
       schema-conformant `structured_result` dict with a string `reply`
       field -- the CLI's own `--json-schema`/Ajv enforcement makes the
       latter case not expected in practice, but this parser fails closed
       rather than guessing at a reply from a shape it has no positive
       evidence for. A non-`success` `subtype` for which no more specific
       classification applies also lands here, since Phase B only has
       real, captured evidence for one specific non-success shape
       (auth_error, below) -- anything else stays fail-closed rather than
       being guessed at.
    2. `auth_error` -- `subtype=="error_during_execution"` and the error
       message matches `_AUTH_ERROR_MARKERS`.
    2a. `success` (Plain-Text Structured-Output Fallback -- real-agent-
        artifact-producer-phase4-qwen-code-plain-text-fallback-adr.md,
        Accepted, Revision 1) -- evaluated only when clause 2 above did
        not already match. Requires `result_event` to actually be the
        terminal (last) element of `events` -- `events[-1] is
        result_event`, checked by identity -- in addition to the six-
        clause predicate: `subtype=="error_during_execution"`, `is_error
        is True`, and `error.message` starts with the exact, literal
        `EXACT_KNOWN_QWEN_PLAIN_TEXT_STRUCTURED_OUTPUT_PREFIX` (ADR SS2.3
        Condition A -- a fully-conjunctive predicate; anchored
        `startswith()` only, never substring matching), combined with a
        non-empty, recoverable text from the chronologically last
        `type=="assistant"` event in `events` (ADR SS2.3 Condition B,
        SS2.4). A matching result followed by any later event (of any
        type) never satisfies Condition A -- that later event, and any
        text it might contain, is never inspected or recovered
        (Independent Implementation Review Must Fix). `structured_result`
        stays `None` on this one path -- no schema-conformant payload was
        ever produced, and none is fabricated (SS2.6). If Condition A
        holds but no such text is recoverable, classification falls
        through to clause 1 (fail-closed), unchanged.
    3. `provider_error` -- `subtype=="success"` (or `is_error==false`)
       but summed `stats.models.*.api.totalErrors > 0`. This is the fix
       for the confirmed live trap: a genuine DeepSeek 401 can surface
       with `subtype:"success"`/`is_error:false` and the provider's own
       error text embedded in `result` as if it were an ordinary reply.
    4. `success` -- `subtype=="success"`, non-empty `result`,
       `totalErrors == 0`, and a schema-conformant `structured_result`.

    `permission_denials`, when present on the result event, is attached
    to the returned `_QwenParsedResult` regardless of which kind above
    was reached -- it is diagnostic metadata (ADR SS8/SS11), not a
    classification input.
    """
    if not stdout:
        # No message here (not "Qwen completed without any output.") --
        # deliberately lets the call site's own stderr/stdout/exit-code
        # fallback chain surface real stderr diagnostics when present
        # (confirmed live: some pre-flight failures, e.g. a missing API
        # key, put their only real error text on stderr with stdout
        # completely empty). A canned message here would otherwise always
        # win over that real diagnostic text.
        return _QwenParsedResult(kind=_KIND_INVALID_CONFIGURATION, message=None)

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        # Confirmed live: some pre-flight failures (e.g. a missing API
        # key with an explicit --auth-type) bypass the JSON formatter
        # entirely and emit plain text instead, despite
        # --output-format json being requested. Falling back to the raw
        # text as a safe error message, never as a reply.
        #
        # Bounded, not the full raw `stdout` (Qwen Robustness fix,
        # confirmed live: a mid-generation Qwen CLI crash after a long
        # tool-use transcript left a ~440KB unterminated JSON array on
        # stdout, which this branch previously returned verbatim as
        # `message` -- that value propagates all the way through
        # `result.error` -> `_format_executor_failure_reply()` ->
        # `chat_runs.error` -> the frontend chat bubble with no bound
        # anywhere in that chain). Reuses the same `_tail()`/`TAIL_LIMIT`
        # bound already applied to `stdout_tail`/`stderr_tail` below,
        # rather than inventing a second truncation scheme -- this is a
        # diagnostic message, not the reply, so the same tail-oriented
        # bound (most CLI error text lands at the end of stdout) is
        # sufficient here too. Fail-closed classification is unchanged:
        # this still returns `_KIND_INVALID_CONFIGURATION`, never a
        # fabricated success.
        return _QwenParsedResult(kind=_KIND_INVALID_CONFIGURATION, message=_tail(stdout))

    events = payload if isinstance(payload, list) else [payload]

    result_event: dict | None = None
    for event in events:
        if isinstance(event, dict) and event.get("type") == "result":
            result_event = event

    if result_event is None:
        return _QwenParsedResult(
            kind=_KIND_INVALID_CONFIGURATION, message="Qwen completed without a result event."
        )

    permission_denials = tuple(result_event.get("permission_denials") or ())

    subtype = result_event.get("subtype")
    if subtype != "success":
        error_field = result_event.get("error")
        message = error_field.get("message") if isinstance(error_field, dict) else None
        message = message or result_event.get("result") or "Qwen reported a non-success result."
        if subtype == "error_during_execution" and _looks_like_auth_error(message):
            return _QwenParsedResult(kind=_KIND_AUTH_ERROR, message=message, permission_denials=permission_denials)
        if _is_terminal_plain_text_structured_output_failure(events, result_event):
            recovered_text = _recover_last_assistant_text(events)
            if recovered_text is not None:
                # Bounded diagnostic only (ADR SS2.7): establishes that the
                # known failure signature occurred and CraftCore recovered
                # a text-only response, and the recovered length -- never
                # the full recovered model text. `warning`, not `info`,
                # deliberately: this module's logger
                # ("ai_platform.qwen_code_runner") is never configured
                # with its own handler/level -- neither by this app nor by
                # uvicorn's own LOGGING_CONFIG, which only sets up the
                # "uvicorn"/"uvicorn.error"/"uvicorn.access" loggers -- so
                # its effective level is Python's built-in root default of
                # WARNING. An `info()` call here is silently discarded
                # before reaching any handler (confirmed live: Browser
                # Verification found no journal entry after a real
                # fallback activation); `warning()`, matching this same
                # module's existing `qwen_artifact_rejected` precedent
                # just above, reaches the process's stderr through
                # Python's logging.lastResort handler and is captured by
                # the deployed systemd journal exactly as that precedent
                # already is -- no global logging configuration change.
                logger.warning(
                    "qwen_plain_text_structured_output_fallback_recovered recovered_length=%d",
                    len(recovered_text),
                )
                return _QwenParsedResult(
                    kind=_KIND_SUCCESS,
                    reply=recovered_text,
                    structured_result=None,
                    permission_denials=permission_denials,
                )
        return _QwenParsedResult(
            kind=_KIND_INVALID_CONFIGURATION, message=message, permission_denials=permission_denials
        )

    reply = result_event.get("result")
    if not reply:
        return _QwenParsedResult(
            kind=_KIND_INVALID_CONFIGURATION,
            message="Qwen completed without a text reply.",
            permission_denials=permission_denials,
        )

    if _sum_total_errors(result_event.get("stats")) > 0:
        # The confirmed is_error:false / subtype:"success" trap: the
        # provider's own error text is sitting in `result` exactly as if
        # it were a normal reply. Never returned as `reply`.
        return _QwenParsedResult(kind=_KIND_PROVIDER_ERROR, message=reply, permission_denials=permission_denials)

    structured_result = result_event.get("structured_result")
    if not isinstance(structured_result, dict) or not isinstance(structured_result.get("reply"), str):
        # `--json-schema` is always part of this platform's fixed command
        # (ADR SS2.1 item 1) -- a genuine success without a schema-
        # conformant structured_result has no positive evidence backing
        # it. Fail closed rather than falling back to the raw `result`
        # text, which is a JSON-serialized string, not the chat reply.
        return _QwenParsedResult(
            kind=_KIND_INVALID_CONFIGURATION,
            message="Qwen completed without a schema-conformant structured reply.",
            permission_denials=permission_denials,
        )

    return _QwenParsedResult(
        kind=_KIND_SUCCESS,
        reply=structured_result["reply"],
        structured_result=structured_result,
        permission_denials=permission_denials,
    )


def _extract_init_tool_names(stdout: str) -> list[str] | None:
    """Tool names from the `type=="system"`, `subtype=="init"` event of the
    `--output-format json` array, or None when no such event (or no `tools`
    list in it) is observable. Tolerant of every malformed shape; never raises.
    Entries may be plain strings or objects with a `name` field.
    """
    if not stdout:
        return None
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        events = _recover_leading_json_array_events(stdout)
        if events is None:
            return None
    else:
        events = payload if isinstance(payload, list) else [payload]

    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("type") != "system" or event.get("subtype") != "init":
            continue
        tools = event.get("tools")
        if not isinstance(tools, list):
            return None
        names: list[str] = []
        for tool in tools:
            if isinstance(tool, str):
                names.append(tool)
            elif isinstance(tool, dict) and isinstance(tool.get("name"), str):
                names.append(tool["name"])
        return sorted(set(names))
    return None


def _extract_native_session_id(stdout: str) -> str | None:
    """Execution Continuity Foundation Phase 4 (docs/decisions/
    execution-continuity-foundation-adr.md section 4.2/9): the supported,
    structured source for Qwen's native session id is the top-level
    `session_id` field, present on every event of the `--output-format
    json` event array. Phase 4 Discovery verified live against the
    installed Qwen Code CLI that this field is present from the very
    first (`type=="system"`, `subtype=="init"`) event onward, remains
    unchanged through every later event including the terminal
    `type=="result"` event, and remains observable even when that same
    result event is independently classified as a non-success kind by
    `_parse_qwen_result()` (the confirmed is_error:false/totalErrors>0
    provider-error trap, reproduced live with a resume already in
    progress).

    Deliberately independent of `_parse_qwen_result()`'s own JSON parsing
    and classification -- this function performs its own defensive parse
    so a native session id stays observable regardless of what kind the
    same stdout is later classified as, and reads only this one
    structured field. It is never inferred from `~/.qwen` project
    directories, filenames, timestamps, process ids, or "most recent
    session" ordering of any kind -- only this CLI-emitted field is
    authoritative.

    Tolerant of every malformed shape: empty stdout, non-JSON stdout, a
    JSON value that is not an array of objects (or a single bare object),
    an event without a `session_id` field, or a `session_id` that is not
    a non-empty string all return `None` rather than raising -- mirrors
    codex_runner._extract_native_session_id's and
    claude_runner._extract_native_session_id_from_json_stdout's own
    contract exactly.

    Independent Implementation Review correction (blocking finding): this
    no longer takes "the last non-empty occurrence found" -- that was
    unsafe last-wins behavior. Every event's `session_id` is collected
    into the *set* of distinct valid non-empty string values actually
    observed in this one stdout. Exactly one distinct value (repeated any
    number of times) is returned as-is. Two or more genuinely different
    values observed in the same structured output is a contradiction --
    CraftCore cannot safely determine which native session actually owns
    this execution -- and this fails closed to `None`, exactly like "no
    session_id observed at all," never first-wins, last-wins, timestamp-
    based, or event-type-preferential selection. Phase 4 Discovery never
    observed this contradiction live (the id was identical on every event
    in every real capture), but the extractor must not assume that holds
    for every future response and silently pick one identity over another
    when it does not.

    Qwen Robustness fix (confirmed live: a mid-generation Qwen CLI crash
    left a valid `session_id`-bearing prefix followed by an incomplete/
    unterminated tail value): when the whole-string `json.loads()` fails,
    this falls back to `_recover_leading_json_array_events()` rather than
    returning `None` immediately, so a `session_id` already observed on
    one or more complete leading events is still captured. That recovery
    itself returns `None` for anything not shaped like a JSON array (e.g.
    plain pre-flight error text), preserving this function's existing
    behavior for every previously-`None` case that was never a truncated
    JSON array to begin with.
    """
    if not stdout:
        return None
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        # Qwen Robustness fix (confirmed live): a mid-generation Qwen CLI
        # crash can leave stdout as a JSON array whose leading events are
        # each complete, valid JSON -- including the very first
        # `system`/`init` event, which is exactly where `session_id` first
        # appears -- but whose *tail* is an incomplete/unterminated value
        # because the process died before finishing it. A single
        # `json.loads()` over the whole string fails closed on that one
        # incomplete tail value, discarding an already-valid, already-
        # observed session_id along with it. `_recover_leading_json_array_events()`
        # re-parses only the complete leading events (via the same
        # `json.JSONDecoder` this module already uses elsewhere, one
        # top-level array element at a time) and returns `None` itself
        # whenever `stdout` is not even shaped like a JSON array -- this
        # never invents or infers a session id, it only tolerates a
        # malformed/truncated tail *after* one or more genuinely complete,
        # already-parsed events.
        events = _recover_leading_json_array_events(stdout)
        if events is None:
            return None
    else:
        events = payload if isinstance(payload, list) else [payload]

    distinct_session_ids: set[str] = set()
    for event in events:
        if not isinstance(event, dict):
            continue
        candidate = event.get("session_id")
        if isinstance(candidate, str) and candidate:
            distinct_session_ids.add(candidate)

    if len(distinct_session_ids) != 1:
        return None
    return next(iter(distinct_session_ids))


def _recover_leading_json_array_events(stdout: str) -> list[object] | None:
    """Best-effort recovery for a truncated/malformed `--output-format
    json` stream, used only by `_extract_native_session_id()` above when a
    single `json.loads(stdout)` over the whole string has already failed.

    `stdout` is expected to be a JSON array of events (`_parse_qwen_result`'s
    own documented shape). Walks that array from its opening `[` decoding
    one top-level value at a time with `json.JSONDecoder.raw_decode()` --
    the same stdlib primitive `json.loads()` itself uses internally, not a
    new parser -- and stops at, discarding, the first value that fails to
    decode (an incomplete/unterminated value at the point a Qwen CLI crash
    cut the stream off). Returns the list of complete values decoded
    before that point, which may be empty when even the very first event
    is incomplete.

    Returns `None`, not an empty list, when `stdout` (stripped) does not
    even start with `[` -- that shape (e.g. plain pre-flight error text) is
    not this recovery's concern and must keep returning `None` from the
    caller exactly as before this fix, never fall through to treating
    arbitrary text as "zero recovered events."

    Independent Implementation Review correction (blocking finding): this
    enforces the JSON array separator grammar exactly, character by
    character, rather than skipping over any run of `" \t\n\r,"` between
    elements. After a decoded element, only JSON whitespace is skipped;
    what follows must be exactly one `,` (then the next element) or `]`
    (array end) -- a missing comma (e.g. `"} {"`), a duplicated comma
    (`",,"`), or any other malformed/incomplete separator stops recovery
    immediately, discarding nothing already collected but never advancing
    past that boundary to decode -- and thus never recover session data
    from -- anything beyond it. Confirmed live against both counter-
    examples the review reproduced: `[{"type":"system"} {"session_id":
    "later-id"}]` (missing comma) and `[{"type":"system"},,{"session_id":
    "later-id"}]` (duplicated comma) now both stop after the first
    element and never reach `"later-id"`.
    """
    stripped = stdout.strip()
    if not stripped.startswith("["):
        return None

    decoder = json.JSONDecoder()
    length = len(stripped)
    index = 1  # past the opening "["
    events: list[object] = []

    def _skip_json_whitespace(position: int) -> int:
        while position < length and stripped[position] in " \t\n\r":
            position += 1
        return position

    while True:
        index = _skip_json_whitespace(index)
        if index >= length or stripped[index] == "]":
            break
        try:
            value, index = decoder.raw_decode(stripped, index)
        except json.JSONDecodeError:
            break
        events.append(value)

        index = _skip_json_whitespace(index)
        if index >= length or stripped[index] == "]":
            break
        if stripped[index] != ",":
            # Missing/invalid separator (e.g. two elements with no comma
            # between them) -- stop here, never skip forward to reach a
            # later element.
            break
        index = _skip_json_whitespace(index + 1)
        if index < length and stripped[index] == ",":
            # Duplicated comma -- also a malformed separator. Stop before
            # attempting to decode whatever follows it.
            break
    return events


def _looks_like_auth_error(message: str | None) -> bool:
    if not message:
        return False
    lowered = message.lower()
    return any(marker in lowered for marker in _AUTH_ERROR_MARKERS)


def _is_known_plain_text_structured_output_failure(result_event: dict) -> bool:
    """Condition A (Plain-Text Structured-Output Fallback ADR SS2.3): an
    exact, fully-conjunctive, six-clause predicate. Every clause below is
    required, not optional -- there is no "or" branch and no fallback for
    a missing or non-`True` `is_error`. Returns `False`, never raises, if
    any single clause does not hold; the caller's existing fail-closed
    classification then applies unchanged. Deliberately independent of,
    and disjoint from, `_looks_like_auth_error()` (SS2.3).
    """
    if result_event.get("type") != "result":
        return False
    if result_event.get("subtype") != "error_during_execution":
        return False
    if result_event.get("is_error") is not True:
        return False
    error_field = result_event.get("error")
    if not isinstance(error_field, dict):
        return False
    message = error_field.get("message")
    if not isinstance(message, str):
        return False
    return message.startswith(EXACT_KNOWN_QWEN_PLAIN_TEXT_STRUCTURED_OUTPUT_PREFIX)


def _is_terminal_plain_text_structured_output_failure(events: list, result_event: dict) -> bool:
    """Condition A's own "terminal event" requirement (Plain-Text
    Structured-Output Fallback ADR SS2.3: "Let `result_event` be the
    terminal event"), enforced independently of the six-clause predicate
    above (Independent Implementation Review Must Fix).

    `result_event` is resolved by the caller as the last `type=="result"`
    event found anywhere in `events` -- that alone does not prove it is
    the actual terminal (last) element of the array. A matching result
    followed by any later event (another `assistant`, `system`, `tool`,
    unknown, or even another `result`) is, by the ADR's own definition,
    not a terminal event at all, so this returns `False` for that shape
    regardless of whether the six clauses below would otherwise hold --
    the classifier must fail closed on that malformed/non-terminal stream
    shape rather than guess at a reply from it. Identity (`is`), not
    equality, is used deliberately: `result_event` must be the exact same
    object as `events[-1]`, not merely an equal-looking one.
    """
    if not events or events[-1] is not result_event:
        return False
    return _is_known_plain_text_structured_output_failure(result_event)


def _recover_last_assistant_text(events: list) -> str | None:
    """Condition B / assistant text recovery semantics (Plain-Text
    Structured-Output Fallback ADR SS2.3 Condition B, SS2.4).

    Selects the event at the highest array index whose `type=="assistant"`
    -- the chronologically last such event, chosen unconditionally by
    position alone, never pre-filtered or reconsidered based on whether it
    (or any other assistant event) contains text (Must Fix 2). Extracts
    text only from that one event's `message.content` blocks whose
    `type=="text"`, concatenated in array order with no separator
    (mirroring the CLI's own `extractTextFromBlocks()`), then strips
    leading/trailing whitespace.

    Returns `None` -- never an earlier event's text -- when no `assistant`
    event exists at all, or when the selected last event yields an empty
    string after stripping, even if an earlier `assistant` event held
    non-empty text (SS8 item 6a).
    """
    last_assistant_event: dict | None = None
    for event in events:
        if isinstance(event, dict) and event.get("type") == "assistant":
            last_assistant_event = event

    if last_assistant_event is None:
        return None

    message = last_assistant_event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return None

    text_parts = [
        block.get("text")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    recovered = "".join(text_parts).strip()
    return recovered or None


def _sum_total_errors(stats: object) -> int:
    if not isinstance(stats, dict):
        return 0
    models = stats.get("models")
    if not isinstance(models, dict):
        return 0
    total = 0
    for model_stats in models.values():
        if not isinstance(model_stats, dict):
            continue
        api = model_stats.get("api")
        if not isinstance(api, dict):
            continue
        errors = api.get("totalErrors")
        if isinstance(errors, int):
            total += errors
    return total


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _tail(value: str, limit: int = TAIL_LIMIT) -> str:
    if len(value) <= limit:
        return value
    return value[-limit:]
