import shutil

from .agent_execution import RuntimeLaunchRequest, UnsupportedAgentExecutionError


class MimoRuntimeAdapter:
    """Builds the bare interactive Mimo CLI command for the Runtime PTY.

    This is a separate execution mode from Mimo chat (mimo_runner.py /
    chat_execution.py), which uses `mimo run` with pipes and communicate()
    — a one-shot, non-interactive batch invocation. The Runtime instead
    launches the bare interactive `mimo` CLI (no subcommand), which is
    documented as `mimo [project]` and starts the mimocode TUI by default;
    it expects a real terminal (PTY), same as Codex's own bare interactive
    CLI.

    build_command() never reads workspace/session details from the
    request: the working directory is already applied by the caller via
    Popen(cwd=...), so no positional project path is needed here, and no
    prompt is pre-seeded. Deliberately does not import anything from
    chat_execution.py or mimo_runner.py — the two execution modes stay
    independent.
    """

    def build_command(self, request: RuntimeLaunchRequest) -> list[str]:
        resolved = shutil.which("mimo")
        if resolved is None:
            raise UnsupportedAgentExecutionError(
                f"Mimo command not found: 'mimo' (agent_id={request.agent_id!r} "
                f"provider_id={request.provider_id!r})."
            )
        return [resolved]
