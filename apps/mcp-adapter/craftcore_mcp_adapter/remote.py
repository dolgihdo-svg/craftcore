"""Process entry point for the remote transport: `python -m
craftcore_mcp_adapter.remote` / the `craftcore-mcp-adapter-remote` console
script.

Starts the Streamable HTTP MCP transport (docs/decisions/
craftcore-mcp-integration-phase2-remote-claude-chat-adr.md SS5.3/SS5.4) --
a second, independent long-lived process, using the identical
`craftcore_mcp_adapter` package and the identical `build_server()` function
the stdio entry point (`__main__.py`, unmodified by this module) already
uses. Binds to loopback only; performs no TLS of its own (SS5.4/SS5.8: TLS
termination is a reverse-proxy responsibility, not provisioned here). Exits
with a clear error, before ever starting the transport, if the required
Workspace configuration, the bearer credential, or (docs/decisions/
craftcore-mcp-integration-phase3-oauth-authentication-adr.md SS5.5) any
part of the OAuth authentication boundary is missing (fail-closed).

Phase 3 (Accepted -- Revision 1) adds a second, additive authentication
mechanism on top of Phase 2's static bearer credential: a minimal,
single-operator OAuth 2.1 Authorization Server, colocated at this same
origin, built entirely on the pinned `mcp==1.29.0` SDK's own OAuth
provider/route machinery (`craftcore_mcp_adapter.remote_oauth`). Phase 2's
bearer credential is preserved and reused inside the new provider, not
replaced (SS5.9).
"""

from __future__ import annotations

import sys

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyHttpUrl, AnyUrl

from .backend_client import BackendClient
from .config import REMOTE_HOST, load_remote_config
from .remote_oauth import CraftCoreOAuthProvider, OAuthStateStore, register_consent_route
from .server import build_server


def main() -> None:
    try:
        config = load_remote_config()
    except RuntimeError as exc:
        print("MCP bootstrap unavailable or configuration invalid; startup refused.", file=sys.stderr)
        raise SystemExit(78) from None

    try:
        state_store = OAuthStateStore(config.oauth.state_file, contexts=config.oauth.contexts)
    except Exception:
        print("MCP OAuth state unavailable or incompatible; startup refused.", file=sys.stderr)
        raise SystemExit(78) from None
    client = BackendClient(config.adapter.backend_url)

    # Phase 3 ADR SS5.3: issuer_url is the same public origin already
    # serving /mcp; resource_server_url is the canonical MCP resource URI
    # (RFC 8707/MCP-spec canonical-URI guidance: no trailing slash).
    issuer_url = AnyHttpUrl(config.oauth.public_url)
    resource_url = AnyHttpUrl(f"{config.oauth.public_url}/mcp")

    # Phase 6 ADR SS5.3/SS5.7: a small, fixed, enumerable set of
    # independent, statically pre-registered clients -- Claude Chat
    # (unchanged from Phase 3) and ChatGPT (new). Each client's own
    # `token_endpoint_auth_method` is a code-level constant set here, at
    # construction, not read from configuration (SS5.3) -- both currently
    # known clients use `client_secret_post`.
    claude_oauth_client = OAuthClientInformationFull(
        client_id=config.oauth.claude_client.client_id,
        client_secret=config.oauth.claude_client.client_secret,
        redirect_uris=[AnyUrl(uri) for uri in config.oauth.claude_client.redirect_uris],
        token_endpoint_auth_method="client_secret_post",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
    )
    chatgpt_oauth_client = OAuthClientInformationFull(
        client_id=config.oauth.chatgpt_client.client_id,
        client_secret=config.oauth.chatgpt_client.client_secret,
        redirect_uris=[AnyUrl(uri) for uri in config.oauth.chatgpt_client.redirect_uris],
        token_endpoint_auth_method="client_secret_post",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
    )

    oauth_provider = CraftCoreOAuthProvider(
        clients=[claude_oauth_client, chatgpt_oauth_client],
        authorize_passphrase=config.oauth.authorize_passphrase,
        bearer_token=config.bearer_token,
        resource_url=str(resource_url),
        state_store=state_store,
    )

    # SS5.3: Dynamic Client Registration is not enabled -- POST /register is
    # never routed. SS5.7: revocation is enabled -- POST /revoke lets the
    # operator invalidate a specific leaked token without restarting.
    auth_settings = AuthSettings(
        issuer_url=issuer_url,
        resource_server_url=resource_url,
        client_registration_options=ClientRegistrationOptions(enabled=False),
        revocation_options=RevocationOptions(enabled=True),
    )

    # SS5.6/Acceptance Criterion 1: build_server() itself is unmodified
    # except for its two additive parameter pairs -- the remote entry point
    # is the only caller that passes include_platform_global_tools=False
    # and (SS5.4) auth_server_provider=/auth=.
    mcp = build_server(
        config.adapter,
        client,
        include_platform_global_tools=False,
        auth_server_provider=oauth_provider,
        auth=auth_settings,
    )

    # SS5.5: registers the consent page as an unauthenticated custom_route,
    # the only place in the whole request path that ever sees the
    # authorize passphrase. Must happen before mcp.run() below, which is
    # what actually builds the Starlette app from the accumulated route list.
    register_consent_route(mcp, oauth_provider)

    # The loopback port (SS5.4) is a FastMCP `Settings`-only concern that
    # `build_server()` deliberately does not accept as a parameter (only
    # the parameters above are authorized). Configured here, directly on
    # the already-built `FastMCP` object, before `mcp.run()` is called --
    # the same private-attribute-access pattern `server.py`'s own module
    # docstring already establishes and justifies for Resources, applied
    # here to the SDK's only extension point for a pre-constructed
    # `FastMCP` instance.
    mcp.settings.port = config.port
    mcp.settings.host = REMOTE_HOST

    # Independent Implementation Review, Finding 1 (Phase 2): FastMCP.__init__
    # (SDK) auto-enables DNS-rebinding-protection host/origin allowlisting
    # whenever it is constructed with a loopback `host` -- always true here
    # (SS5.4, `REMOTE_HOST = "127.0.0.1"`) -- restricting the `Host` header
    # to `127.0.0.1`/`localhost`/`::1`. SS5.8's own guidance is for the
    # reverse-proxy `location` blocks to be structurally identical to the
    # existing `/api/` block, which forwards the real public Host
    # unmodified (`proxy_set_header Host $host;`); without this, every real
    # Claude Chat request would otherwise be rejected `421` before reaching
    # any auth gate's own handler dispatch. DNS-rebinding protection
    # defends a browser tricked into treating a rebound hostname as
    # same-origin with an *unauthenticated* localhost server -- not this
    # deployment's actual threat model: every request still requires a
    # valid bearer credential (static, or OAuth-issued) before any
    # Tool/Resource handler runs, and SS2 states the caller is Anthropic's
    # own server-to-server connector or browser-redirect flow, not an
    # untrusted browser probing localhost directly.
    mcp.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
