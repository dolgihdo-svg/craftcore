from dataclasses import dataclass

from .agent_discovery import discover_agent_runtime
from .agent_execution import AgentExecutionRegistry, default_execution_registry
from .agent_registry import AgentMetadata, AgentProviderProfile, get_agent
from .mimo_auth import check_mimo_authentication

AGENT_STATUS_READY = "ready"
AGENT_STATUS_UNAVAILABLE = "unavailable"

# Mimo is currently the only agent with a live authentication check
# (mimo_auth.check_mimo_authentication). Every other agent still uses the
# static registry flag. This is intentionally a single hardcoded branch, not
# a generic authentication framework, because there is only one live
# authentication primitive today.
_MIMO_AGENT_ID = "mimo-code"


@dataclass(frozen=True)
class AgentProviderStatus:
    provider_id: str
    installed: bool
    authenticated: bool
    terminal_supported: bool
    runtime_available: bool


@dataclass(frozen=True)
class AgentStatus:
    agent_id: str
    installed: bool
    authenticated: bool
    status: str
    selectable: bool
    runtime_available: bool
    last_check: str | None
    providers: tuple[AgentProviderStatus, ...]


async def resolve_agent_status(
    agent: AgentMetadata,
    *,
    execution_registry: AgentExecutionRegistry = default_execution_registry,
) -> AgentStatus:
    """Combine static registry metadata, live discovery, and execution/terminal
    support into one computed status. Never raises: discover_agent_runtime
    already handles a missing binary or a failed check safely, and so does
    check_mimo_authentication for Mimo.
    """
    discovery = await discover_agent_runtime(agent)
    installed = discovery.installed

    if agent.id == _MIMO_AGENT_ID:
        authenticated = installed and (await check_mimo_authentication()).authenticated
        live_authenticated_for_providers: bool | None = authenticated
    else:
        authenticated = agent.authenticated and installed
        live_authenticated_for_providers = None

    status = AGENT_STATUS_READY if installed and authenticated else AGENT_STATUS_UNAVAILABLE
    selectable = (
        installed
        and authenticated
        and status == AGENT_STATUS_READY
        and _has_chat_capable_provider(agent)
    )

    providers = tuple(
        _resolve_provider_status(
            provider,
            agent_id=agent.id,
            installed=installed,
            live_authenticated=live_authenticated_for_providers,
            execution_registry=execution_registry,
        )
        for provider in agent.providers
    )
    runtime_available = any(provider.runtime_available for provider in providers)

    return AgentStatus(
        agent_id=agent.id,
        installed=installed,
        authenticated=authenticated,
        status=status,
        selectable=selectable,
        runtime_available=runtime_available,
        last_check=discovery.checked_at,
        providers=providers,
    )


def _has_chat_capable_provider(agent: AgentMetadata) -> bool:
    # execution_supported is the sole, independent source of truth for chat
    # capability. It is not combined with runtime_type: a provider's chat
    # and terminal capability are independent (a provider can be chat-only,
    # terminal-only, both, or neither).
    return any(provider.execution_supported for provider in agent.providers)


def _resolve_provider_status(
    provider: AgentProviderProfile,
    *,
    agent_id: str,
    installed: bool,
    live_authenticated: bool | None,
    execution_registry: AgentExecutionRegistry,
) -> AgentProviderStatus:
    if live_authenticated is not None:
        authenticated = live_authenticated
    else:
        authenticated = provider.authenticated and installed
    return AgentProviderStatus(
        provider_id=provider.id,
        installed=installed,
        authenticated=authenticated,
        terminal_supported=provider.terminal_supported,
        runtime_available=execution_registry.is_supported(agent_id, provider.id),
    )


async def is_selectable_agent(
    agent_id: str,
    *,
    execution_registry: AgentExecutionRegistry = default_execution_registry,
) -> bool:
    """Selectability means installed + authenticated + ready + at least one
    execution_supported (chat-capable) provider (the only execution path
    POST /api/chat actually uses today). It is intentionally independent of
    runtime_available (execution adapter registration), so an agent is not
    made unselectable just because its Runtime adapter has not been wired
    up yet.
    """
    agent = get_agent(agent_id)
    if agent is None:
        return False
    status = await resolve_agent_status(agent, execution_registry=execution_registry)
    return status.selectable
