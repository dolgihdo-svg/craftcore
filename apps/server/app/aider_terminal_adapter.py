import shutil

from .agent_execution import RuntimeLaunchRequest, UnsupportedAgentExecutionError
from .agent_model_config import resolve_agent_model


AIDER_RUNTIME_MODEL = "deepseek/deepseek-chat"


class AiderRuntimeAdapter:
    """Builds the interactive Aider CLI command for the Runtime PTY.

    Aider Runtime Phase 1 is Runtime-only: there is no chat executor and no
    prompt is pre-seeded. The caller applies the workspace cwd via Popen,
    so this adapter only resolves the CLI binary and returns a fixed argv.
    """

    def build_command(self, request: RuntimeLaunchRequest) -> list[str]:
        resolved = shutil.which("aider")
        if resolved is None:
            raise UnsupportedAgentExecutionError(
                f"Aider command not found: 'aider' (agent_id={request.agent_id!r} "
                f"provider_id={request.provider_id!r})."
            )
        return [
            resolved,
            "--no-auto-commits",
            "--model",
            resolve_agent_model("AIDER_RUNTIME_MODEL", AIDER_RUNTIME_MODEL),
        ]
