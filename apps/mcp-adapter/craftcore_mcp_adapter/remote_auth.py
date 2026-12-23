"""Bearer-token verification for the remote (Streamable HTTP) transport.

Per docs/decisions/craftcore-mcp-integration-phase2-remote-claude-chat-adr.md
SS5.5: a single, static, operator-configured bearer credential, verified
inside the MCP adapter process using the SDK's own `token_verifier`
mechanism, before any Tool/Resource handler executes. This module owns
exactly that one comparison -- no OAuth, no per-caller identity, no scopes.
"""

from __future__ import annotations

import secrets

from mcp.server.auth.provider import AccessToken, TokenVerifier

# SS5.5: "What the credential authenticates: the connector/operator holding
# it ... not a Workspace selector." This client_id is a fixed label, not a
# real per-caller identity -- the SDK's AccessToken model requires one, but
# this architecture has exactly one credential and does not distinguish
# who presents it.
_OPERATOR_CLIENT_ID = "craftcore-mcp-remote-operator"


class StaticBearerTokenVerifier(TokenVerifier):
    """Accepts exactly one pre-configured bearer token, compared in
    constant time (`secrets.compare_digest`) over exact UTF-8 bytes to
    support Unicode secrets without normalization or trimming."""

    def __init__(self, expected_token: str) -> None:
        self._expected_token = expected_token

    async def verify_token(self, token: str) -> AccessToken | None:
        if not secrets.compare_digest(
            token.encode("utf-8"), self._expected_token.encode("utf-8")
        ):
            return None
        return AccessToken(token=token, client_id=_OPERATOR_CLIENT_ID, scopes=[])
