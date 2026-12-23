import shutil

from .agent_execution import RuntimeLaunchRequest, UnsupportedAgentExecutionError


class GeminiRuntimeAdapter:
    """Builds the bare interactive Gemini CLI command for the Runtime PTY.

    This is a separate execution mode from Gemini chat (gemini_runner.py /
    chat_execution.py), which uses `gemini -p` with pipes and communicate()
    — a one-shot, non-interactive batch invocation. The Runtime instead
    launches the bare interactive `gemini` CLI (no subcommand, no query
    positional), which defaults to its own interactive TUI per `gemini
    --help` ("Defaults to interactive mode"); it expects a real terminal
    (PTY), same as Codex's, Mimo's, and Claude's own bare interactive CLIs.

    build_command() never reads workspace/session details from the
    request: the working directory is already applied by the caller via
    Popen(cwd=...), so no workspace argument is needed here, and no prompt
    is pre-seeded. Deliberately does not import anything from
    chat_execution.py or gemini_runner.py — the two execution modes stay
    independent.
    """

    def build_command(self, request: RuntimeLaunchRequest) -> list[str]:
        resolved = shutil.which("gemini")
        if resolved is None:
            raise UnsupportedAgentExecutionError(
                f"Gemini command not found: 'gemini' (agent_id={request.agent_id!r} "
                f"provider_id={request.provider_id!r})."
            )
        return [resolved]
