import asyncio
import base64
import os
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPResponse
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPSHandler, Request, build_opener

from .models import ToolExecutionResult, WordPressReadinessResult
from .vault_secret_store import (
    WORDPRESS_APPLICATION_PASSWORD,
    VaultSecretUnavailableError,
    resolve_standard_secret,
)
from .tool_http_bounds import (
    BoundedResponseTooLargeError,
    NoRedirectHandler as _NoRedirectHandler,
    bounded_json as _bounded_json,
    bounded_scalar as _bounded_scalar,
    decode_bounded_response,
)


WordPressToolAction = Literal["site_info", "list_posts"]

DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 256_000
MAX_OUTPUT_CHARS = 12_000
POST_LIMIT = 10
SITE_INFO_PATH = "/wp-json/"
AUTHENTICATION_PATH = "/wp-json/wp/v2/users/me"
POSTS_PATH = "/wp-json/wp/v2/posts"
POSTS_QUERY = urlencode({"per_page": POST_LIMIT, "orderby": "date", "order": "desc"})


# Fixed, secret-free text for a stored-but-unresolvable Application Password
# (Vault ADR §5.8.3/§7.1 state B-broken) -- deliberately not "not configured".
_STORED_PASSWORD_UNRESOLVABLE = "The stored WordPress Application Password could not be resolved."


class WordPressConfigurationError(ValueError):
    pass


class WordPressResponseError(RuntimeError):
    pass


@dataclass(frozen=True)
class WordPressConfiguration:
    base_url: str
    username: str
    application_password: str


@dataclass(frozen=True)
class _HttpResult:
    status: int
    payload: object


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def load_wordpress_configuration() -> WordPressConfiguration:
    """Secure Credentials Vault Foundation Phase 1 ADR §5.8.1: only the
    Application Password is a Vault Standard Secret (Vault first,
    transitional env fallback only when no Vault record exists). The Base
    URL and Username remain ordinary env Configuration (ADR §5.3). A
    stored-but-unresolvable Application Password raises
    `VaultSecretUnavailableError` (never the legacy env value, §5.8.3);
    callers map it to a fixed, secret-free failure.
    """
    base_url = os.getenv("WORDPRESS_BASE_URL", "").strip()
    username = os.getenv("WORDPRESS_USERNAME", "").strip()
    application_password = await resolve_standard_secret(
        WORDPRESS_APPLICATION_PASSWORD, env_var="WORDPRESS_APPLICATION_PASSWORD"
    )
    if not base_url or not username or not application_password:
        raise WordPressConfigurationError("WordPress integration is not configured.")
    return WordPressConfiguration(
        base_url=_validate_base_url(base_url),
        username=username,
        application_password=application_password,
    )


async def check_wordpress_readiness(
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    response_limit: int = MAX_RESPONSE_BYTES,
) -> WordPressReadinessResult:
    try:
        configuration = await load_wordpress_configuration()
    except WordPressConfigurationError:
        return WordPressReadinessResult(
            state="configured",
            status="not_configured",
            message="WordPress integration is not configured on the server.",
        )
    except VaultSecretUnavailableError:
        return _readiness("configured", "authentication_failed", _STORED_PASSWORD_UNRESOLVABLE)

    try:
        index_result = await _request_json_async(
            configuration=configuration,
            path=SITE_INFO_PATH,
            authenticated=False,
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        )
        if index_result.status != 200 or not _is_wordpress_index(index_result.payload):
            return _readiness("reachable", "unreachable", "The configured site does not expose a valid WordPress REST API.")

        auth_result = await _request_json_async(
            configuration=configuration,
            path=AUTHENTICATION_PATH,
            authenticated=True,
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        )
        if auth_result.status == 401:
            return _readiness("authenticated", "authentication_failed", "WordPress authentication failed.")
        if auth_result.status == 403:
            return _readiness("authenticated", "authentication_failed", "WordPress authentication was rejected or is unavailable.")
        if auth_result.status != 200:
            return _readiness("authenticated", "authentication_failed", "WordPress authentication failed.")

        posts_result = await _request_json_async(
            configuration=configuration,
            path=POSTS_PATH,
            query=POSTS_QUERY,
            authenticated=True,
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        )
        if posts_result.status in {401, 403}:
            return _operation_unavailable()
        if posts_result.status != 200 or not isinstance(posts_result.payload, list):
            return _operation_unavailable()
    except asyncio.TimeoutError:
        return _readiness("reachable", "timeout", "WordPress readiness check timed out.")
    except ssl.SSLError:
        return _readiness("reachable", "tls_failed", "WordPress TLS validation failed.")
    except (URLError, OSError, WordPressResponseError):
        return _readiness("reachable", "unreachable", "The configured WordPress site could not be reached.")

    return _readiness("ready", "ready", "The configured identity can access the approved Phase 1 read operations.")


async def run_wordpress_tool_action(
    *,
    action: WordPressToolAction,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    response_limit: int = MAX_RESPONSE_BYTES,
    output_limit: int = MAX_OUTPUT_CHARS,
) -> ToolExecutionResult:
    started_at = utc_now_iso()
    try:
        configuration = await load_wordpress_configuration()
        if action == "site_info":
            # The REST index is public site metadata; avoid sending the
            # Application Password where authentication is not required.
            result = await _request_json_async(
                configuration=configuration,
                path=SITE_INFO_PATH,
                authenticated=False,
                timeout_seconds=timeout_seconds,
                response_limit=response_limit,
            )
            if result.status != 200 or not isinstance(result.payload, dict):
                raise WordPressResponseError
            payload: object = {key: _bounded_scalar(result.payload.get(key)) for key in ("name", "description", "url", "home")}
        else:
            result = await _request_json_async(
                configuration=configuration,
                path=POSTS_PATH,
                query=POSTS_QUERY,
                authenticated=True,
                timeout_seconds=timeout_seconds,
                response_limit=response_limit,
            )
            if result.status != 200 or not isinstance(result.payload, list):
                raise WordPressResponseError
            payload = [
                {
                    "id": _bounded_scalar(post.get("id")),
                    "date": _bounded_scalar(post.get("date")),
                    "status": _bounded_scalar(post.get("status")),
                    "link": _bounded_scalar(post.get("link")),
                    "title": _bounded_scalar(post.get("title", {}).get("rendered") if isinstance(post.get("title"), dict) else ""),
                }
                for post in result.payload[:POST_LIMIT]
                if isinstance(post, dict)
            ]
        stdout, truncated = _bounded_json(payload, output_limit)
        return _execution_result(action, "ok", stdout, "", truncated, started_at)
    except WordPressConfigurationError:
        return _execution_result(action, "error", "", "WordPress integration is not configured on the server.", False, started_at)
    except VaultSecretUnavailableError:
        return _execution_result(action, "error", "", _STORED_PASSWORD_UNRESOLVABLE, False, started_at)
    except asyncio.TimeoutError:
        return _execution_result(action, "timeout", "", "WordPress tool execution timed out.", False, started_at)
    except ssl.SSLError:
        return _execution_result(action, "error", "", "WordPress TLS validation failed.", False, started_at)
    except (HTTPError, URLError, OSError, WordPressResponseError, ValueError):
        return _execution_result(action, "error", "", "WordPress tool execution failed.", False, started_at)


async def _request_json_async(
    *,
    configuration: WordPressConfiguration,
    path: str,
    authenticated: bool,
    timeout_seconds: float,
    response_limit: int,
    query: str = "",
) -> _HttpResult:
    return await asyncio.wait_for(
        asyncio.to_thread(
            _request_json,
            configuration=configuration,
            path=path,
            query=query,
            authenticated=authenticated,
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        ),
        timeout=timeout_seconds,
    )


def _request_json(
    *,
    configuration: WordPressConfiguration,
    path: str,
    query: str,
    authenticated: bool,
    timeout_seconds: float,
    response_limit: int,
) -> _HttpResult:
    url = _fixed_url(configuration.base_url, path, query)
    headers = {"Accept": "application/json", "User-Agent": "AI-Business-Platform-WordPress-Tool/1"}
    if authenticated:
        token = base64.b64encode(f"{configuration.username}:{configuration.application_password}".encode()).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    request = Request(url, headers=headers, method="GET")
    opener = build_opener(HTTPSHandler(context=ssl.create_default_context()), _NoRedirectHandler())
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            return _decode_response(response, response_limit)
    except HTTPError as exc:
        if 300 <= exc.code < 400:
            raise WordPressResponseError("Redirects are not allowed.") from None
        return _decode_response(exc, response_limit)
    except URLError as exc:
        if isinstance(exc.reason, ssl.SSLError):
            raise exc.reason from None
        raise


def _decode_response(response: HTTPResponse, response_limit: int) -> _HttpResult:
    try:
        status, payload = decode_bounded_response(response, response_limit)
    except BoundedResponseTooLargeError:
        raise WordPressResponseError("Response exceeded the configured limit.") from None
    return _HttpResult(status=status, payload=payload)


def _validate_base_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise WordPressConfigurationError("Invalid WordPress configuration.")
    if parsed.query or parsed.fragment:
        raise WordPressConfigurationError("Invalid WordPress configuration.")
    normalized_path = parsed.path.rstrip("/")
    return urlunsplit(("https", parsed.netloc, normalized_path, "", ""))


def _fixed_url(base_url: str, path: str, query: str = "") -> str:
    parsed = urlsplit(base_url)
    base_path = parsed.path.rstrip("/")
    fixed_path = f"{base_path}/{path.lstrip('/')}"
    return urlunsplit((parsed.scheme, parsed.netloc, quote(fixed_path, safe="/%"), query, ""))


def _is_wordpress_index(payload: object) -> bool:
    return isinstance(payload, dict) and isinstance(payload.get("namespaces"), list) and any(
        isinstance(namespace, str) and namespace.startswith("wp/v2") for namespace in payload["namespaces"]
    )


def _readiness(
    state: Literal["configured", "reachable", "authenticated", "authorized", "ready"],
    status: Literal["not_configured", "unreachable", "authentication_failed", "operation_unavailable", "timeout", "tls_failed", "ready"],
    message: str,
) -> WordPressReadinessResult:
    return WordPressReadinessResult(state=state, status=status, message=message)


def _operation_unavailable() -> WordPressReadinessResult:
    return _readiness(
        "authorized",
        "operation_unavailable",
        "An approved Phase 1 read operation is unavailable under the current site configuration.",
    )


def _execution_result(
    action: WordPressToolAction,
    status: Literal["ok", "error", "timeout"],
    stdout: str,
    stderr: str,
    truncated: bool,
    started_at: str,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id="wordpress",
        action=action,
        project_id="",
        workspace_id="",
        status=status,
        exit_code=None,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
        started_at=started_at,
        finished_at=utc_now_iso(),
    )
