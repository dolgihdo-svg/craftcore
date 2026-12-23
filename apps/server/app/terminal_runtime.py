from fastapi import APIRouter

from .agent_execution import default_execution_registry
from .agent_registry import AgentProviderProfile, get_agent, list_agents
from .agent_status import resolve_agent_status
from .models import (
    TerminalAuthCapability,
    TerminalCapabilitiesResponse,
    TerminalCapability,
    TerminalProviderCapability,
)

TERMINAL_RUNTIME_FOUNDATION_REASON = "Terminal Runtime Foundation is not implemented yet."

# The diagnostic provider is a Phase 1 vertical-slice fixture, not a real
# agent: it proves the PTY/WebSocket streaming chain end to end without
# granting terminal capability to any real agent (Codex, Mimo, etc.). It is
# deliberately not part of agent_registry.py / list_agents(), so it never
# appears in /api/agents, the Agents overlay, or the chat agent selector.
DIAGNOSTIC_AGENT_ID = "diagnostic"
DIAGNOSTIC_PROVIDER_ID = "terminal-preview"
DIAGNOSTIC_TERMINAL_REASON = (
    "Diagnostic terminal preview: a fixed, safe, non-agent PTY command used to validate "
    "the live terminal streaming foundation. Not a real agent or provider."
)

router = APIRouter(prefix="/api/terminal", tags=["terminal"])


def provider_auth_state(provider: AgentProviderProfile) -> str:
    """Static-registry-only seed value for TerminalProviderCapability.auth.

    This is never used to gate anything: terminal_sessions.py's session
    creation validation only reads capability.terminal.supported/
    start_supported, never capability.auth (see
    _validate_terminal_provider_is_authenticated in terminal_sessions.py,
    which enforces authentication using the live
    agent_status.resolve_agent_status() computation instead — the same
    single source of truth GET /api/agents and Chat selectability use).
    build_terminal_capabilities() stays synchronous and keeps using this
    static value internally; get_terminal_capabilities() (the actual GET
    /api/terminal/capabilities endpoint) corrects it to the live value
    before returning, via _with_live_auth_state below, so the one external
    consumer of this field is accurate without making this whole module's
    internal, synchronous capability-shape computation async.
    """
    if provider.authenticated:
        return "authenticated"
    if not provider.auth_required:
        return "not_required"
    return "required"


def build_terminal_capabilities() -> TerminalCapabilitiesResponse:
    return TerminalCapabilitiesResponse(
        providers=[
            build_terminal_provider_capability(agent_id=agent.id, provider=provider)
            for agent in list_agents()
            for provider in agent.providers
        ]
        + [build_diagnostic_terminal_capability()]
    )


def build_diagnostic_terminal_capability() -> TerminalProviderCapability:
    """The one hardcoded Phase 1 diagnostic provider (see module docstring constants above)."""
    return TerminalProviderCapability(
        agent_id=DIAGNOSTIC_AGENT_ID,
        provider_id=DIAGNOSTIC_PROVIDER_ID,
        runtime_type="diagnostic_shell",
        configured=True,
        auth=TerminalAuthCapability(required=False, state="not_required"),
        terminal=TerminalCapability(
            supported=True,
            start_supported=True,
            websocket_supported=True,
            pty_supported=True,
            session_supported=True,
        ),
        reason=DIAGNOSTIC_TERMINAL_REASON,
    )


def build_terminal_provider_capability(
    *,
    agent_id: str,
    provider: AgentProviderProfile,
) -> TerminalProviderCapability:
    # terminal_supported is an independent capability flag, not derived from
    # runtime_type: a provider can be chat-only, terminal-only, both, or
    # neither. runtime_type below stays a descriptive label only.
    terminal_supported = provider.terminal_supported
    # The sub-flags reflect whether a real Runtime adapter is actually
    # registered for this (agent_id, provider_id) pair — generic for every
    # current and future adapter, not derived from terminal_supported alone.
    # A provider can be marked terminal_supported=True in agent_registry.py
    # before an adapter exists for it; only a registered adapter can really
    # start/stream/session a PTY.
    adapter_registered = default_execution_registry.is_supported(agent_id, provider.id)
    return TerminalProviderCapability(
        agent_id=agent_id,
        provider_id=provider.id,
        runtime_type=provider.runtime_type,
        configured=provider.configured,
        auth=TerminalAuthCapability(
            required=provider.auth_required,
            state=provider_auth_state(provider),
        ),
        terminal=TerminalCapability(
            supported=terminal_supported,
            start_supported=adapter_registered,
            websocket_supported=adapter_registered,
            pty_supported=adapter_registered,
            session_supported=adapter_registered,
        ),
        reason=(
            TERMINAL_RUNTIME_FOUNDATION_REASON
            if terminal_supported
            else "Provider does not use a terminal runtime."
        ),
    )


@router.get("/capabilities")
async def get_terminal_capabilities() -> TerminalCapabilitiesResponse:
    capabilities = build_terminal_capabilities()
    return TerminalCapabilitiesResponse(
        providers=[await _with_live_auth_state(capability) for capability in capabilities.providers]
    )


async def _with_live_auth_state(capability: TerminalProviderCapability) -> TerminalProviderCapability:
    """Correct capability.auth.state to the live value computed by
    agent_status.resolve_agent_status() — the same single source of truth
    GET /api/agents and Console session creation
    (_validate_terminal_provider_is_authenticated in terminal_sessions.py)
    both use — instead of the static-registry-only value
    build_terminal_capabilities() computed internally. Response shape is
    unchanged; only capability.auth.state's value can change.

    The diagnostic fixture has no registry agent and no live status to
    derive from — returned unchanged, same as it always has been.
    """
    agent = get_agent(capability.agent_id)
    if agent is None:
        return capability

    status = await resolve_agent_status(agent)
    provider_status = next(
        (provider for provider in status.providers if provider.provider_id == capability.provider_id), None
    )
    if provider_status is None:
        return capability

    if provider_status.authenticated:
        live_state = "authenticated"
    elif not capability.auth.required:
        live_state = "not_required"
    else:
        live_state = "required"

    if live_state == capability.auth.state:
        return capability
    return capability.model_copy(update={"auth": capability.auth.model_copy(update={"state": live_state})})
