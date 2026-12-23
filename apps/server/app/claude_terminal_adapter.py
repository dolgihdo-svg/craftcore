import shutil

from .agent_execution import RuntimeLaunchRequest, UnsupportedAgentExecutionError


class ClaudeRuntimeAdapter:
    """Builds the bare interactive Claude CLI command for the Runtime PTY.

    This is a separate execution mode from Claude chat (claude_runner.py /
    chat_execution.py), which uses `claude -p` with pipes and communicate()
    — a one-shot, non-interactive batch invocation. The Runtime instead
    launches the bare interactive `claude` CLI (no subcommand), which starts
    Claude Code's own interactive TUI by default; it expects a real terminal
    (PTY), same as Codex's and Mimo's own bare interactive CLIs.

    build_command() never reads workspace/session details from the
    request: the working directory is already applied by the caller via
    Popen(cwd=...), so no workspace argument is needed here, and no prompt
    is pre-seeded. Deliberately does not import anything from
    chat_execution.py or claude_runner.py — the two execution modes stay
    independent.
    """

    def build_command(self, request: RuntimeLaunchRequest) -> list[str]:
        resolved = shutil.which("claude")
        if resolved is None:
            raise UnsupportedAgentExecutionError(
                f"Claude command not found: 'claude' (agent_id={request.agent_id!r} "
                f"provider_id={request.provider_id!r})."
            )
        return [resolved]
