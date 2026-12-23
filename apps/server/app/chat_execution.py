from collections.abc import Callable
from dataclasses import dataclass

from .aider_runner import AiderRunner
from .chat_console_stream import ConsoleStream
from .claude_runner import ClaudeContinuationRequest, ClaudeModelSelection, ClaudeRunner
from .codex_runner import (
    CodexContinuationRequest,
    CodexModelSelection,
    CodexRunner,
    CodexRunResult,
    InvocationRecorder,
)
from .gemini_runner import GeminiModelSelection, GeminiRunner
from .mimo_runner import MimoRunner
from .qwen_code_runner import QwenCodeRunner, QwenContinuationRequest, QwenModelSelection
from .role_execution import GovernanceSnapshot
from .stable_instruction_set import StableInstructionSet

CODEX_AGENT_ID = "codex"
MIMO_AGENT_ID = "mimo-code"
CLAUDE_AGENT_ID = "claude_code"
GEMINI_AGENT_ID = "gemini_cli"
AIDER_AGENT_ID = "aider"
QWEN_AGENT_ID = "qwen_code"


@dataclass(frozen=True)
class ChatModelSelection:
    """Managed Chat Agent Model + Reasoning Selection ADR
    (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    section 8, section 21): the exact, already-validated Run evidence
    (`requested_model`/`requested_reasoning_effort`) a Run's runner
    invocation must honor, threaded uniformly to all six executors'
    run_prompt() the same way `continuation`/`governance` already are.
    `model is None` means Provider Default (section 23) -- the runner
    falls back to its existing execution_mode/ENV resolution chain
    unchanged (section 21 item 2). An explicit `model` always takes
    precedence over that chain (section 21 item 1); executors for
    out-of-scope agents (MiMo, Aider) accept and ignore this, exactly as
    they already do for `continuation`/`governance`.
    """

    model: str | None
    reasoning_effort: str | None


@dataclass(frozen=True)
class ChatContinuationRequest:
    """Execution Continuity Foundation Phase 2 (docs/decisions/
    execution-continuity-foundation-adr.md): a small, explicit value
    object carrying an already-validated Codex continuation target
    through ChatExecutionRouter to the one executor that can act on it
    (CodexChatExecutor). Every other executor's run_prompt() accepts and
    ignores it -- the same shape execution_mode already uses today,
    flowing uniformly to all six executors even though only some use it
    meaningfully. Callers are expected to have already validated the full
    identity/parent-linkage tuple (ADR section 4.4/4.5) before
    constructing this -- ChatExecutor/ChatExecutionRouter do not
    re-validate it.
    """

    native_session_id: str
    native_session_provider: str


class UnsupportedChatAgentError(Exception):
    """Raised when a chat's selected_agent has no chat execution path wired in yet."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"No chat execution path is implemented yet for agent_id={agent_id!r}.")
        self.agent_id = agent_id


class ChatExecutor:
    """Runs a single chat prompt and returns a CodexRunResult-shaped reply."""

    async def run_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        # Execution Continuity Foundation Phase 2: optional, defaults to
        # None so every executor keeps its current behavior unless it
        # explicitly forwards this to a runner that understands it
        # (CodexChatExecutor only, below). Uniform across all six
        # executors -- the same shape execution_mode already has.
        continuation: ChatContinuationRequest | None = None,
        # Role Execution Foundation (docs/decisions/
        # role-execution-foundation-adr.md SS3.6): optional, defaults to
        # None so every executor keeps its current behavior unless it
        # explicitly forwards this to a runner that understands it
        # (CodexChatExecutor/ClaudeChatExecutor/QwenCodeChatExecutor only,
        # below) -- uniform across all six executors, the same shape
        # `continuation` already has.
        governance: GovernanceSnapshot | None = None,
        model_selection: ChatModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        # Session-Scoped Stable Instruction Delivery ADR (Slice 1, Claude
        # only): the rendered SIS for a `native_system` Run. Only
        # ClaudeChatExecutor accepts it; the router passes it only when it
        # is not None, so every other executor's signature is unchanged.
        stable_instructions: StableInstructionSet | None = None,
        # Chat Console ADR SS7 item 3 (Claude and Codex): `native_console` Runs
        # carry their Run-level console stream; passed only when set.
        execution_path: str | None = None,
        console: ConsoleStream | None = None,
        turn_kind: str = "turn",
    ) -> CodexRunResult:
        raise NotImplementedError


class CodexChatExecutor(ChatExecutor):
    """Delegates to the existing Codex execution path, unchanged.

    Takes a zero-arg provider rather than a fixed CodexRunner instance so
    that reassigning the module-level codex runner (as tests do) still
    takes effect on the next call.
    """

    def __init__(
        self,
        codex_runner_provider: Callable[[], CodexRunner],
        native_console_runner_provider: Callable[[], CodexRunner] | None = None,
    ) -> None:
        self._codex_runner_provider = codex_runner_provider
        # Chat Console ADR SS13: the Codex `native_console` runner coexists with
        # the (untouched) headless `codex exec` runner; absent => not wired.
        self._native_console_runner_provider = native_console_runner_provider

    async def run_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        continuation: ChatContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ChatModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        # SIS ADR SS19.3: a native_system Run carries its SIS only on the
        # `native_console` path (app-server `developerInstructions`); headless
        # `codex exec` stays `conversation_legacy` and never receives one.
        stable_instructions: StableInstructionSet | None = None,
        execution_path: str | None = None,
        console: ConsoleStream | None = None,
        turn_kind: str = "turn",
    ) -> CodexRunResult:
        if stable_instructions is not None and execution_path != "native_console":
            # Never a silent drop of a mandatory native channel (ADR SS19.3, I7).
            message = "the Codex headless path has no native instruction channel"
            return CodexRunResult(reply="", error=message, instruction_delivery_error=message)
        native_kwargs = {"stable_instructions": stable_instructions} if stable_instructions is not None else {}
        if execution_path == "native_console":
            if self._native_console_runner_provider is None:
                # Never a silent fall back to headless once a Run is established.
                return CodexRunResult(
                    reply="", error="Failed to start Codex: the native_console runner is not available."
                )
            return await self._native_console_runner_provider().run_prompt_async(
                workspace_path=workspace_path,
                prompt=prompt,
                image_paths=image_paths,
                execution_mode=execution_mode,
                continuation=(
                    CodexContinuationRequest(native_session_id=continuation.native_session_id)
                    if continuation is not None
                    else None
                ),
                governance=governance,
                model_selection=(
                    CodexModelSelection(
                        model=model_selection.model, reasoning_effort=model_selection.reasoning_effort
                    )
                    if model_selection is not None
                    else None
                ),
                record_invocation=record_invocation,
                console=console,
                turn_kind=turn_kind,
                **native_kwargs,
            )
        codex_runner = self._codex_runner_provider()
        # Execution Continuity Foundation Phase 2: the one executor that
        # actually acts on `continuation` -- translated into the narrower,
        # codex_runner-local CodexContinuationRequest (see its own
        # docstring for why that is a separate type).
        codex_continuation = (
            CodexContinuationRequest(native_session_id=continuation.native_session_id)
            if continuation is not None
            else None
        )
        # Managed Chat Agent Model + Reasoning Selection ADR: translated
        # into the narrower, codex_runner-local CodexModelSelection --
        # mirrors the `continuation` translation immediately above.
        codex_model_selection = (
            CodexModelSelection(model=model_selection.model, reasoning_effort=model_selection.reasoning_effort)
            if model_selection is not None
            else None
        )
        return await codex_runner.run_prompt_async(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
            continuation=codex_continuation,
            governance=governance,
            model_selection=codex_model_selection,
            record_invocation=record_invocation,
        )


class MimoChatExecutor(ChatExecutor):
    """Delegates to the Mimo execution path (mimo_runner.MimoRunner).

    Registered behind ChatExecutionRouter as Mimo's real chat execution path.
    mimo-code's "mimo-auto" provider is a chat_executor in agent_registry.py,
    so is_selectable_agent("mimo-code") can be True and POST /api/chats can
    create a chat with selected_agent="mimo-code" that reaches this executor.

    Takes a zero-arg provider (matching CodexChatExecutor) so reassigning the
    module-level Mimo runner still takes effect on the next call.
    """

    def __init__(self, mimo_runner_provider: Callable[[], MimoRunner]) -> None:
        self._mimo_runner_provider = mimo_runner_provider

    async def run_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        continuation: ChatContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ChatModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
    ) -> CodexRunResult:
        # Execution Continuity Foundation Phase 2: Codex-only. `continuation`
        # is accepted for interface uniformity (see ChatExecutor.run_prompt)
        # and deliberately unused -- MimoRunner is not extended with any
        # continuation support by this phase. Role Execution Foundation:
        # `governance` is likewise accepted and deliberately unused --
        # Mimo is not one of this phase's governance-delivery-capable
        # providers (ADR SS3.11), and main.py never resolves a non-None
        # snapshot for it.
        mimo_runner = self._mimo_runner_provider()
        return await mimo_runner.run_prompt_async(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
        )


class ClaudeChatExecutor(ChatExecutor):
    """Delegates to the Claude execution path (claude_runner.ClaudeRunner).

    Registered behind ChatExecutionRouter as Claude's real chat execution
    path. claude_code's "claude-cli" provider is a chat_executor in
    agent_registry.py, so is_selectable_agent("claude_code") can be True and
    POST /api/chats can create a chat with selected_agent="claude_code" that
    reaches this executor.

    Takes a zero-arg provider (matching CodexChatExecutor/MimoChatExecutor)
    so reassigning the module-level Claude runner still takes effect on the
    next call.
    """

    def __init__(
        self,
        claude_runner_provider: Callable[[], ClaudeRunner],
        native_console_runner_provider: Callable[[], ClaudeRunner] | None = None,
    ) -> None:
        self._claude_runner_provider = claude_runner_provider
        # Chat Console ADR SS12.13: the `native_console` runner coexists with
        # the (untouched) headless runner; absent => the path is not wired.
        self._native_console_runner_provider = native_console_runner_provider

    async def run_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        continuation: ChatContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ChatModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        stable_instructions: StableInstructionSet | None = None,
        execution_path: str | None = None,
        console: ConsoleStream | None = None,
        turn_kind: str = "turn",
    ) -> CodexRunResult:
        if execution_path == "native_console":
            return await self._run_native_console(
                workspace_path=workspace_path,
                prompt=prompt,
                image_paths=image_paths,
                execution_mode=execution_mode,
                continuation=continuation,
                governance=governance,
                model_selection=model_selection,
                record_invocation=record_invocation,
                stable_instructions=stable_instructions,
                console=console,
                turn_kind=turn_kind,
            )
        claude_runner = self._claude_runner_provider()
        # Execution Continuity Foundation Phase 3: the second executor that
        # acts on `continuation` -- translated into the narrower,
        # claude_runner-local ClaudeContinuationRequest (see its own
        # docstring for why that is a separate type), mirroring
        # CodexChatExecutor's own translation above exactly.
        claude_continuation = (
            ClaudeContinuationRequest(native_session_id=continuation.native_session_id)
            if continuation is not None
            else None
        )
        claude_model_selection = (
            ClaudeModelSelection(model=model_selection.model, reasoning_effort=model_selection.reasoning_effort)
            if model_selection is not None
            else None
        )
        native_kwargs = {"stable_instructions": stable_instructions} if stable_instructions is not None else {}
        return await claude_runner.run_prompt_async(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
            continuation=claude_continuation,
            governance=governance,
            model_selection=claude_model_selection,
            record_invocation=record_invocation,
            **native_kwargs,
        )


    async def _run_native_console(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        continuation: ChatContinuationRequest | None,
        governance: GovernanceSnapshot | None,
        model_selection: ChatModelSelection | None,
        record_invocation: InvocationRecorder | None,
        stable_instructions: StableInstructionSet | None,
        console: ConsoleStream | None,
        turn_kind: str,
    ) -> CodexRunResult:
        if self._native_console_runner_provider is None:
            # Never a silent fall back to headless once a Run is established.
            return CodexRunResult(
                reply="", error="Failed to start Claude: the native_console runner is not available."
            )
        runner = self._native_console_runner_provider()
        return await runner.run_prompt_async(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
            continuation=(
                ClaudeContinuationRequest(native_session_id=continuation.native_session_id)
                if continuation is not None
                else None
            ),
            governance=governance,
            model_selection=(
                ClaudeModelSelection(model=model_selection.model, reasoning_effort=model_selection.reasoning_effort)
                if model_selection is not None
                else None
            ),
            record_invocation=record_invocation,
            stable_instructions=stable_instructions,
            console=console,
            turn_kind=turn_kind,
        )


class GeminiChatExecutor(ChatExecutor):
    """Delegates to the Gemini execution path (gemini_runner.GeminiRunner).

    Registered behind ChatExecutionRouter as Gemini's real chat execution
    path. gemini_cli's "gemini-cli" provider is a chat_executor in
    agent_registry.py, so is_selectable_agent("gemini_cli") can be True and
    POST /api/chats can create a chat with selected_agent="gemini_cli" that
    reaches this executor.

    Takes a zero-arg provider (matching CodexChatExecutor/MimoChatExecutor/
    ClaudeChatExecutor) so reassigning the module-level Gemini runner still
    takes effect on the next call.
    """

    def __init__(self, gemini_runner_provider: Callable[[], GeminiRunner]) -> None:
        self._gemini_runner_provider = gemini_runner_provider

    async def run_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        continuation: ChatContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ChatModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
    ) -> CodexRunResult:
        # Execution Continuity Foundation Phase 2: Codex-only. `continuation`
        # is accepted for interface uniformity (see ChatExecutor.run_prompt)
        # and deliberately unused -- Gemini CLI is out of this phase's scope.
        # Role Execution Foundation SS3.11: `governance` is likewise
        # accepted and deliberately unused -- a role-governed request
        # against a Gemini-selected Chat fails closed in main.py before a
        # ChatRun/provider invocation exists, so `governance` is always
        # None by the time this executor is ever reached.
        # Managed Chat Agent Model + Reasoning Selection ADR section 32:
        # Gemini CLI uses the same explicit-model architecture as the
        # three mandatory providers -- `model_selection` IS forwarded.
        gemini_runner = self._gemini_runner_provider()
        gemini_model_selection = (
            GeminiModelSelection(model=model_selection.model, reasoning_effort=model_selection.reasoning_effort)
            if model_selection is not None
            else None
        )
        return await gemini_runner.run_prompt_async(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
            model_selection=gemini_model_selection,
            record_invocation=record_invocation,
        )


class AiderChatExecutor(ChatExecutor):
    """Delegates to the Aider execution path (aider_runner.AiderRunner).

    Aider Chat Executor Wiring Phase 2 (wiring only): registering this
    executor in ChatExecutionRouter does not make Aider chat-selectable --
    that remains governed entirely by agent_registry.py's
    execution_supported flag for "aider-cli" (checked independently by
    is_selectable_agent before a chat can even be created), which stays
    False until the Activation Gate in
    docs/decisions/aider-chat-executor-foundation-phase1-adr.md SS17
    passes. This class only makes selected_agent="aider" resolvable
    instead of raising UnsupportedChatAgentError, for a chat that already
    has that agent selected.

    Takes a zero-arg provider (matching CodexChatExecutor/MimoChatExecutor/
    ClaudeChatExecutor/GeminiChatExecutor) so reassigning the module-level
    Aider runner still takes effect on the next call.
    """

    def __init__(self, aider_runner_provider: Callable[[], AiderRunner]) -> None:
        self._aider_runner_provider = aider_runner_provider

    async def run_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        continuation: ChatContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ChatModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
    ) -> CodexRunResult:
        # Execution Continuity Foundation Phase 2: Codex-only. `continuation`
        # is accepted for interface uniformity (see ChatExecutor.run_prompt)
        # and deliberately unused -- Aider is out of this phase's scope.
        # Role Execution Foundation: `governance` is likewise accepted and
        # deliberately unused -- Aider is not a governance-delivery-capable
        # provider in this phase (ADR SS3.11).
        aider_runner = self._aider_runner_provider()
        return await aider_runner.run_prompt_async(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
        )


class QwenCodeChatExecutor(ChatExecutor):
    """Delegates to the Qwen Code CLI execution path (qwen_code_runner.QwenCodeRunner).

    Qwen Code Chat Executor Wiring Phase E1 (wiring only): registering this
    executor in ChatExecutionRouter does not make Qwen chat-selectable --
    that remains governed entirely by agent_registry.py's
    execution_supported flag for "qwen-code-cli" (checked independently by
    is_selectable_agent before a chat can even be created), which stays
    False until the Activation Gate in
    docs/decisions/qwen-code-chat-executor-foundation-phase1-adr.md SS9
    passes. This class only makes selected_agent="qwen_code" resolvable
    instead of raising UnsupportedChatAgentError, for a chat that already
    has that agent selected.

    Takes a zero-arg provider (matching CodexChatExecutor/MimoChatExecutor/
    ClaudeChatExecutor/GeminiChatExecutor/AiderChatExecutor) so reassigning
    the module-level Qwen runner still takes effect on the next call.
    """

    def __init__(
        self,
        qwen_runner_provider: Callable[[], QwenCodeRunner],
        native_console_runner_provider: Callable[[], QwenCodeRunner] | None = None,
    ) -> None:
        self._qwen_runner_provider = qwen_runner_provider
        # Chat Console ADR Revision 5.0 SS5.13: the Qwen `native_console` runner
        # coexists with the (untouched) headless runner; absent => not wired.
        self._native_console_runner_provider = native_console_runner_provider

    async def run_prompt(
        self,
        *,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        continuation: ChatContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ChatModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        # SIS ADR SS19.4: a native_system Run carries its SIS on either path (the
        # runner delivers it through the identity file); passed only then, so a
        # `conversation_legacy` call is identical to before. The three kwargs
        # below are passed by the router ONLY for a `native_console` Run.
        stable_instructions: StableInstructionSet | None = None,
        execution_path: str | None = None,
        console: ConsoleStream | None = None,
        turn_kind: str = "turn",
    ) -> CodexRunResult:
        native_kwargs = {"stable_instructions": stable_instructions} if stable_instructions is not None else {}
        if execution_path == "native_console":
            if self._native_console_runner_provider is None:
                # Never a silent fall back to headless once a Run is established.
                return CodexRunResult(
                    reply="", error="Failed to start Qwen: the native_console runner is not available."
                )
            return await self._native_console_runner_provider().run_prompt_async(
                workspace_path=workspace_path,
                prompt=prompt,
                image_paths=image_paths,
                execution_mode=execution_mode,
                continuation=(
                    QwenContinuationRequest(native_session_id=continuation.native_session_id)
                    if continuation is not None
                    else None
                ),
                governance=governance,
                model_selection=(
                    QwenModelSelection(model=model_selection.model, reasoning_effort=model_selection.reasoning_effort)
                    if model_selection is not None
                    else None
                ),
                record_invocation=record_invocation,
                console=console,
                turn_kind=turn_kind,
                **native_kwargs,
            )
        qwen_runner = self._qwen_runner_provider()
        # Execution Continuity Foundation Phase 4: the one place that
        # translates the generic, executor-selection-layer
        # ChatContinuationRequest into the narrower, qwen_code_runner-local
        # QwenContinuationRequest -- mirrors CodexChatExecutor's/
        # ClaudeChatExecutor's own translation exactly.
        qwen_continuation = (
            QwenContinuationRequest(native_session_id=continuation.native_session_id)
            if continuation is not None
            else None
        )
        qwen_model_selection = (
            QwenModelSelection(model=model_selection.model, reasoning_effort=model_selection.reasoning_effort)
            if model_selection is not None
            else None
        )
        return await qwen_runner.run_prompt_async(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
            continuation=qwen_continuation,
            governance=governance,
            model_selection=qwen_model_selection,
            record_invocation=record_invocation,
            **native_kwargs,
        )


class ChatExecutionRouter:
    """Resolves the executor for a chat message by selected_agent.

    Fails explicitly (UnsupportedChatAgentError) for any agent without a
    registered executor; never silently falls back to Codex.
    """

    def __init__(self, executors: dict[str, ChatExecutor]) -> None:
        self._executors = dict(executors)

    def resolve(self, selected_agent: str) -> ChatExecutor:
        executor = self._executors.get(selected_agent)
        if executor is None:
            raise UnsupportedChatAgentError(selected_agent)
        return executor

    async def run_prompt(
        self,
        *,
        selected_agent: str,
        workspace_path: str,
        prompt: str,
        image_paths: list[str],
        execution_mode: str,
        continuation: ChatContinuationRequest | None = None,
        governance: GovernanceSnapshot | None = None,
        model_selection: ChatModelSelection | None = None,
        record_invocation: InvocationRecorder | None = None,
        stable_instructions: StableInstructionSet | None = None,
        execution_path: str | None = None,
        console: ConsoleStream | None = None,
        turn_kind: str = "turn",
    ) -> CodexRunResult:
        executor = self.resolve(selected_agent)
        # Only a native-SIS Run (Claude, Slice 1) ever carries this; absent
        # otherwise, so every other executor is called exactly as before.
        native_kwargs = {"stable_instructions": stable_instructions} if stable_instructions is not None else {}
        if execution_path == "native_console":
            # Chat Console ADR: only a `native_console` Run carries these.
            native_kwargs.update(execution_path=execution_path, console=console, turn_kind=turn_kind)
        return await executor.run_prompt(
            workspace_path=workspace_path,
            prompt=prompt,
            image_paths=image_paths,
            execution_mode=execution_mode,
            continuation=continuation,
            governance=governance,
            model_selection=model_selection,
            record_invocation=record_invocation,
            **native_kwargs,
        )
