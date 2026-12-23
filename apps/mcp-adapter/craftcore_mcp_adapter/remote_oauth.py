"""OAuth 2.1 Authorization Server, colocated with the existing Resource
Server (docs/decisions/craftcore-mcp-integration-phase3-oauth-authentication-adr.md,
Accepted -- Revision 1; client-registration cardinality narrowly extended
by docs/decisions/craftcore-mcp-integration-phase6-oauth-multi-client-adr.md,
Accepted -- Revision 2).

Implements the provider class (SS5.3-SS5.9) this record authorizes,
holding a small, fixed, enumerable collection of independent, statically
pre-registered OAuth clients (Phase 6 ADR SS5.3 -- was exactly one before
this record), a browser-rendered shared-passphrase consent gate in front
of code issuance (SS5.5, unchanged, gates every client identically), and a
small untracked local file store for the clients' live tokens (SS5.8).
Every protocol/cryptographic behavior (PKCE verification,
redirect_uri/client_id/scope validation, RFC 8414/9728 metadata, the
`/authorize` and `/token` routes themselves) is unmodified SDK behavior
(`mcp.server.auth.routes`/`handlers`) -- this module supplies only the
provider's own decision points and the consent page the SDK's own
`authorize()` extension point defers to.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import stat
import tempfile
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.fastmcp import FastMCP
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .remote_auth import StaticBearerTokenVerifier

# SS5.7: "a policy, with exact durations left to Implementation to tune, not
# architecturally fixed by this record." Chosen once here, not
# operator-configurable -- these are ordinary security-policy constants,
# not per-deployment facts like the Workspace binding or the public origin.
ACCESS_TOKEN_TTL_SECONDS = 60 * 60  # 1 hour
REFRESH_TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
AUTHORIZATION_CODE_TTL_SECONDS = 10 * 60  # 10 minutes (RFC 6749 SS10.5: short-lived)
PENDING_GRANT_TTL_SECONDS = 10 * 60  # the consent step's own short window

CONSENT_PATH = "/authorize/consent"


def _now() -> float:
    return time.time()


@dataclass
class _PendingGrant:
    """One in-flight `/authorize` request awaiting the consent passphrase
    (SS5.5). Process memory only, like the authorization codes it produces
    -- a restart mid-flight is rare and self-recoverable by retrying the
    grant from Claude Chat's own UI (SS5.8, an accepted cost)."""

    client_id: str
    redirect_uri: Any
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    state: str | None
    scopes: list[str]
    resource: str | None
    expires_at: float


class OAuthStateStore:
    """The Option K (SS5.8) local, untracked file: holds every currently-
    valid OAuth-issued access/refresh token, so a routine
    `Restart=on-failure` restart (already normal for this service) does not
    silently invalidate an already-connected Claude Chat session (SS4
    Option I's rejected failure mode). Authorization codes are never
    persisted here -- they live only in `CraftCoreOAuthProvider`'s own
    process memory (SS5.8).

    The pre-registered client record itself is not duplicated into this
    file: it is fully and deterministically reconstructed from process
    the backend's consistent Settings/Vault snapshot on every start
    (`remote.py`); durable generation/context binding protects its grants, so
    nothing about the client record is actually at risk of the loss this
    file protects against for the two token kinds below.
    """

    def __init__(self, path: str, *, contexts: dict | None = None) -> None:
        self._path = Path(path)
        self._contexts = contexts or {}
        self._lock = asyncio.Lock()
        self._access_tokens = {}
        self._refresh_tokens = {}
        self._check_parent()
        self._load()

    def _check_parent(self):
        st=self._path.parent.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.geteuid()
                or stat.S_IMODE(st.st_mode)!=0o700):
            raise RuntimeError("OAuth state directory is unsafe.")
        for parent in self._path.parent.parents:
            st=parent.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
                raise RuntimeError("OAuth state directory is unsafe.")

    def _load(self):
        try:
            fd=os.open(self._path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        except FileNotFoundError:
            return
        except OSError:
            raise RuntimeError("OAuth state unavailable.") from None
        try:
            with os.fdopen(fd,"rb") as f:
                st=os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or stat.S_IMODE(st.st_mode)!=0o600 or st.st_nlink!=1 or st.st_size>16*1024*1024:
                    raise RuntimeError("OAuth state unavailable.")
                raw=json.loads(f.read(16*1024*1024+1))
        except (ValueError,OSError):
            raise RuntimeError("OAuth state unavailable.") from None
        if isinstance(raw,dict):
            # Never adopt legacy unbound grants. A regrant writes the new format.
            return
        if not isinstance(raw,list) or len(raw)!=2 or raw[0]!="craftcore-oauth-state-v2" or not isinstance(raw[1],dict):
            raise RuntimeError("OAuth state reader incompatible.")
        body=raw[1]
        if set(body)!={"access","refresh"} or not all(isinstance(v,dict) for v in body.values()):
            raise RuntimeError("OAuth state reader incompatible.")
        self._access_tokens={t:r for t,r in body["access"].items() if self._compatible(r)}
        self._refresh_tokens={t:r for t,r in body["refresh"].items() if self._compatible(r)}

    def _compatible(self,record):
        if not isinstance(record,dict):
            return False
        context=self._contexts.get(record.get("client_id"))
        return (context is not None and record.get("context")==context
                and isinstance(record.get("expires_at"),(int,float))
                and isinstance(record.get("scopes"),list))

    def _bind(self,record):
        context=self._contexts.get(record["client_id"])
        if context is None:
            raise RuntimeError("OAuth state context missing.")
        return dict(record,context=dict(context))

    def _save_locked(self):
        self._check_parent()
        payload=json.dumps(["craftcore-oauth-state-v2",{"access":self._access_tokens,"refresh":self._refresh_tokens}])
        temp=None
        try:
            fd,temp=tempfile.mkstemp(prefix=".oauth-",dir=self._path.parent)
            # mkstemp uses O_EXCL/0600, before the first plaintext byte.
            with os.fdopen(fd,"w") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp,self._path)
            temp=None
            directory=os.open(self._path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            raise RuntimeError("OAuth state could not be saved.") from None
        finally:
            if temp is not None:
                try:
                    os.unlink(temp)
                except OSError:
                    pass

    async def put_access_token(self, token: str, record: dict[str, Any]) -> None:
        async with self._lock:
            self._access_tokens[token] = self._bind(record)
            self._save_locked()

    async def get_access_token(self, token: str) -> dict[str, Any] | None:
        async with self._lock:
            record = self._access_tokens.get(token)
            if record is None or not self._compatible(record):
                return None
            if record["expires_at"] < _now():
                del self._access_tokens[token]
                self._save_locked()
                return None
            return record

    async def delete_access_token(self, token: str) -> None:
        async with self._lock:
            if self._access_tokens.pop(token, None) is not None:
                self._save_locked()

    async def put_refresh_token(self, token: str, record: dict[str, Any]) -> None:
        async with self._lock:
            self._refresh_tokens[token] = self._bind(record)
            self._save_locked()

    async def get_refresh_token(self, token: str) -> dict[str, Any] | None:
        async with self._lock:
            record = self._refresh_tokens.get(token)
            if record is None or not self._compatible(record):
                return None
            if record["expires_at"] < _now():
                del self._refresh_tokens[token]
                self._save_locked()
                return None
            return record

    async def delete_refresh_token(self, token: str) -> None:
        async with self._lock:
            if self._refresh_tokens.pop(token, None) is not None:
                self._save_locked()


    async def consume_refresh_token(self, token):
        async with self._lock:
            record=self._refresh_tokens.get(token)
            if not self._compatible(record) or record["expires_at"]<_now():
                return False
            del self._refresh_tokens[token]
            self._save_locked()
            return True

class CraftCoreOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """The one new `OAuthAuthorizationServerProvider` this record introduces
    (SS5.1, SS5.3-SS5.9). Holds a small, fixed, enumerable collection of
    independent, statically pre-registered clients (Phase 6 ADR SS5.3 --
    was exactly one before that record). Dynamic Client Registration is not
    implemented (`register_client` raises `NotImplementedError` --
    `client_registration_options.enabled` stays `False` at the
    `AuthSettings` level in `remote.py`, so `/register` is never even
    routed; this override exists only to satisfy the Protocol, per its own
    documented contract), unconditionally for the whole client set (Phase 6
    ADR SS5.6)."""

    def __init__(
        self,
        *,
        clients: Sequence[OAuthClientInformationFull],
        authorize_passphrase: str,
        bearer_token: str,
        resource_url: str,
        state_store: OAuthStateStore,
    ) -> None:
        # Keyed by each client's own client_id (Phase 6 ADR SS5.3:
        # `get_client(client_id)` becomes a keyed lookup across this fixed
        # set instead of a single equality comparison against one stored
        # object).
        self._clients: dict[str, OAuthClientInformationFull] = {(c.client_id or ""): c for c in clients}
        self._authorize_passphrase = authorize_passphrase
        # SS5.9, Option N: the pre-existing static bearer credential is
        # reused internally, not deleted or duplicated -- this is the same
        # `StaticBearerTokenVerifier` Phase 2 already tested (Acceptance
        # Criterion 10), called as an internal helper from
        # `load_access_token` below.
        self._bearer_verifier = StaticBearerTokenVerifier(bearer_token)
        self._resource_url = resource_url
        self._state_store = state_store
        self._pending_grants: dict[str, _PendingGrant] = {}
        self._authorization_codes: dict[str, AuthorizationCode] = {}

    # -- Client registration (Phase 6 ADR SS5.3: a small, fixed, enumerable
    # set of independent, statically pre-registered clients) --

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError("Dynamic Client Registration is disabled (Phase 3 ADR SS5.3, Option A rejected).")

    # -- /authorize: defers to the consent custom_route (SS5.5) --

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource is not None and params.resource != self._resource_url:
            # SS5.11: the resource parameter identifies the one fixed MCP
            # endpoint, validated exactly, never accepted as a
            # client-supplied Workspace selector.
            raise AuthorizeError(
                error="invalid_request",
                error_description=f"resource must be {self._resource_url!r} if provided",
            )

        self._expire_pending_grants()
        request_id = secrets.token_urlsafe(32)
        self._pending_grants[request_id] = _PendingGrant(
            client_id=client.client_id or "",
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            code_challenge=params.code_challenge,
            state=params.state,
            scopes=params.scopes or [],
            resource=self._resource_url,
            expires_at=_now() + PENDING_GRANT_TTL_SECONDS,
        )
        return f"{CONSENT_PATH}?request_id={request_id}"

    def _expire_pending_grants(self) -> None:
        now = _now()
        expired = [key for key, grant in self._pending_grants.items() if grant.expires_at < now]
        for key in expired:
            del self._pending_grants[key]

    # -- The consent step itself: SS5.5's own new logic, not SDK behavior.
    # Called only from the `custom_route` registered by
    # `register_consent_route()` below. --

    def pending_grant(self, request_id: str) -> _PendingGrant | None:
        self._expire_pending_grants()
        return self._pending_grants.get(request_id)

    def complete_consent(self, request_id: str, passphrase: str) -> str | None:
        """Returns the final redirect URL (with `code`/`state`) on a
        correct passphrase. Returns `None` -- never a partial result -- on
        a missing/expired grant or a wrong passphrase (SS5.5: "An invalid
        or missing passphrase never generates a code and never redirects
        with a `code` parameter")."""
        grant = self.pending_grant(request_id)
        if grant is None:
            return None
        # compare_digest accepts Unicode only as bytes; preserve exact input.
        if not secrets.compare_digest(
            passphrase.encode("utf-8"), self._authorize_passphrase.encode("utf-8")
        ):
            return None

        del self._pending_grants[request_id]
        code = secrets.token_urlsafe(32)
        self._authorization_codes[code] = AuthorizationCode(
            code=code,
            scopes=grant.scopes,
            expires_at=_now() + AUTHORIZATION_CODE_TTL_SECONDS,
            client_id=grant.client_id,
            code_challenge=grant.code_challenge,
            redirect_uri=grant.redirect_uri,
            redirect_uri_provided_explicitly=grant.redirect_uri_provided_explicitly,
            resource=grant.resource,
        )
        return construct_redirect_uri(str(grant.redirect_uri), code=code, state=grant.state)

    # -- /token: authorization_code grant --

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self._authorization_codes.get(authorization_code)
        if code is None or code.client_id != client.client_id:
            return None
        if code.expires_at < _now():
            del self._authorization_codes[authorization_code]
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if authorization_code.resource is not None and authorization_code.resource != self._resource_url:
            raise TokenError(error="invalid_grant", error_description="resource does not match this server")

        # Single-use (RFC 6749 SS10.5): remove before issuing tokens so a
        # retried/replayed exchange of the same code can never succeed
        # twice.
        self._authorization_codes.pop(authorization_code.code, None)

        return await self._issue_tokens(client_id=client.client_id or "", scopes=authorization_code.scopes)

    # -- /token: refresh_token grant, rotated on every use (SS5.7) --

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        record = await self._state_store.get_refresh_token(refresh_token)
        if record is None or record["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=record["client_id"],
            scopes=record["scopes"],
            expires_at=int(record["expires_at"]),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        # Rotation (SS5.7, MCP spec Security Considerations): the old
        # refresh token is invalidated here, before the new pair is
        # issued, so a reused/replayed old token is rejected by
        # `load_refresh_token` on any subsequent attempt.
        if refresh_token.client_id != client.client_id or not await self._state_store.consume_refresh_token(refresh_token.token):
            raise TokenError(error="invalid_grant",error_description="Refresh token unavailable")
        return await self._issue_tokens(client_id=client.client_id or "", scopes=scopes or refresh_token.scopes)

    async def _issue_tokens(self, *, client_id: str, scopes: list[str]) -> OAuthToken:
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        now = _now()
        await self._state_store.put_access_token(
            access_token,
            {
                "client_id": client_id,
                "scopes": scopes,
                "expires_at": now + ACCESS_TOKEN_TTL_SECONDS,
                "resource": self._resource_url,
            },
        )
        await self._state_store.put_refresh_token(
            refresh_token,
            {"client_id": client_id, "scopes": scopes, "expires_at": now + REFRESH_TOKEN_TTL_SECONDS},
        )
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            refresh_token=refresh_token,
            scope=" ".join(scopes) if scopes else None,
        )

    # -- Every authenticated /mcp request (SS5.9, Option N): the legacy
    # static bearer credential and any OAuth-issued access token are both
    # recognized, dispatched from this one method. --

    async def load_access_token(self, token: str) -> AccessToken | None:
        static_result = await self._bearer_verifier.verify_token(token)
        if static_result is not None:
            return static_result

        record = await self._state_store.get_access_token(token)
        if record is None:
            return None
        return AccessToken(
            token=token,
            client_id=record["client_id"],
            scopes=record["scopes"],
            expires_at=int(record["expires_at"]),
            resource=record.get("resource"),
        )

    # -- /revoke (SS5.7, revocation_options.enabled=True) --

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        # A harmless no-op for the legacy static bearer credential (never
        # present in the store) -- SS5.9 does not give this record any new
        # way to invalidate that credential; rotating it remains, as in
        # Phase 2, an operator action outside this process.
        await self._state_store.delete_access_token(token.token)
        await self._state_store.delete_refresh_token(token.token)


def register_consent_route(mcp: FastMCP, provider: CraftCoreOAuthProvider) -> None:
    """Registers the SS5.5 consent page as an unauthenticated
    `custom_route()` -- the SDK's own documented extension point for "OAuth
    callbacks" (`fastmcp/server.py`'s own `custom_route` docstring).
    `provider.authorize()` always redirects here first; this route is the
    only place in the entire request path that ever sees the authorize
    passphrase."""

    @mcp.custom_route(CONSENT_PATH, methods=["GET", "POST"])
    async def authorize_consent(request: Request) -> Response:
        if request.method == "GET":
            request_id = request.query_params.get("request_id", "")
            if provider.pending_grant(request_id) is None:
                return HTMLResponse(_expired_page(), status_code=400)
            return HTMLResponse(_consent_form(request_id, error=None))

        form = await request.form()
        request_id = str(form.get("request_id", ""))
        passphrase = str(form.get("passphrase", ""))

        # SS5.5: a missing/expired pending grant is a direct error, no
        # redirect -- there is no client redirect_uri to trust yet if the
        # grant itself cannot be found.
        if provider.pending_grant(request_id) is None:
            return HTMLResponse(_expired_page(), status_code=400)

        redirect_url = provider.complete_consent(request_id, passphrase)
        if redirect_url is None:
            return HTMLResponse(_consent_form(request_id, error="Incorrect passphrase."), status_code=401)

        return RedirectResponse(url=redirect_url, status_code=302, headers={"Cache-Control": "no-store"})


def _consent_form(request_id: str, *, error: str | None) -> str:
    error_html = f'<p style="color:#b00020">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>CraftCore -- Authorize connector</title></head>
<body style="font-family: sans-serif; max-width: 28rem; margin: 4rem auto;">
<h1>Authorize this connector to access CraftCore</h1>
<p>Enter the CraftCore authorize passphrase to complete this connection.</p>
{error_html}
<form method="post" action="{CONSENT_PATH}">
<input type="hidden" name="request_id" value="{html.escape(request_id)}">
<input type="password" name="passphrase" autofocus required style="width:100%; padding:0.5rem; font-size:1rem;">
<button type="submit" style="margin-top:1rem; padding:0.5rem 1rem;">Authorize</button>
</form>
</body>
</html>"""


def _expired_page() -> str:
    return """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>CraftCore -- Authorization expired</title></head>
<body style="font-family: sans-serif; max-width: 28rem; margin: 4rem auto;">
<h1>This authorization request is invalid or has expired</h1>
<p>Please retry connecting from Claude.</p>
</body>
</html>"""
