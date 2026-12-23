import os
import shutil

from .agent_execution import RuntimeLaunchRequest, UnsupportedAgentExecutionError


class CodexRuntimeAdapter:
    """Builds the bare interactive Codex CLI command for the Runtime PTY.

    This is a separate execution mode from Codex chat (codex_runner.py /
    chat_execution.py), which uses `codex exec` with pipes and
    communicate() — a one-shot, non-interactive batch invocation. The
    Runtime instead launches the bare interactive `codex` CLI (no
    subcommand), which is what Codex's own --help describes as being
    "forwarded to the interactive CLI" and expects a real terminal (PTY).

    build_command() never reads workspace/session details from the
    request: the working directory is already applied by the caller via
    Popen(cwd=...), so no --cd is needed here, and no prompt is
    pre-seeded. Deliberately does not import anything from
    chat_execution.py or codex_runner.py — the two execution modes stay
    independent.
    """

    def build_command(self, request: RuntimeLaunchRequest) -> list[str]:
        command_name = os.getenv("CODEX_COMMAND", "codex")
        resolved = shutil.which(command_name)
        if resolved is None:
            raise UnsupportedAgentExecutionError(
                f"Codex command not found: {command_name!r} (agent_id={request.agent_id!r} "
                f"provider_id={request.provider_id!r})."
            )
        return [resolved]
