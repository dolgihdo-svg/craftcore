from dataclasses import dataclass
from typing import Protocol


class AgentExecutionError(Exception):
    """Base error for the agent execution layer."""


class UnsupportedAgentExecutionError(AgentExecutionError):
    """Raised when no execution adapter is registered for an agent/provider pair."""


@dataclass(frozen=True)
class RuntimeLaunchRequest:
    session_id: str
    project_id: str
    workspace_id: str
    agent_id: str
    provider_id: str
    workspace_path: str
    command: list[str]


class AgentExecutionAdapter(Protocol):
    def build_command(self, request: RuntimeLaunchRequest) -> list[str]: ...


class UnsupportedAgentExecutionAdapter:
    """Default adapter: always refuses to build a launch command."""

    def build_command(self, request: RuntimeLaunchRequest) -> list[str]:
        raise UnsupportedAgentExecutionError(
            f"No execution adapter is implemented yet for agent_id={request.agent_id!r} "
            f"provider_id={request.provider_id!r}."
        )


class AgentExecutionRegistry:
    """Maps (agent_id, provider_id) to a provider-specific execution adapter.

    Only resolves or validates a launch command; it never spawns a process
    and knows nothing about PTY handles, chats, or Capability Packs.
    """

    def __init__(self) -> None:
        self._adapters: dict[tuple[str, str], AgentExecutionAdapter] = {}
        self._default_adapter: AgentExecutionAdapter = UnsupportedAgentExecutionAdapter()

    def register(self, agent_id: str, provider_id: str, adapter: AgentExecutionAdapter) -> None:
        self._adapters[(agent_id, provider_id)] = adapter

    def is_supported(self, agent_id: str, provider_id: str) -> bool:
        return (agent_id, provider_id) in self._adapters

    def resolve_adapter(self, request: RuntimeLaunchRequest) -> AgentExecutionAdapter:
        return self._adapters.get((request.agent_id, request.provider_id), self._default_adapter)

    def build_command(self, request: RuntimeLaunchRequest) -> list[str]:
        return self.resolve_adapter(request).build_command(request)


default_execution_registry = AgentExecutionRegistry()
