import asyncio
import os
import socket
import ssl
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPResponse
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPSHandler, Request, build_opener

from .models import TelegramBotReadinessResult, ToolExecutionResult
from .vault_secret_store import TELEGRAM_BOT_TOKEN, VaultSecretUnavailableError, resolve_standard_secret
from .tool_http_bounds import (
    BoundedResponseTooLargeError,
    NoRedirectHandler as _NoRedirectHandler,
    bounded_json as _bounded_json,
    bounded_scalar as _bounded_scalar,
    decode_bounded_response,
)


TelegramBotToolAction = Literal["bot_info", "webhook_info"]
# Telegram Outbound Delivery Phase 1 (docs/decisions/
# telegram-outbound-delivery-phase1-adr.md SS5.2/SS5.3): the two new,
# boundary="external" actions. Kept as a separate type from
# TelegramBotToolAction (rather than widening that Literal) because these
# two are never reachable through the existing GET-only
# TELEGRAM_METHODS-keyed dispatch (run_telegram_bot_action) that
# TelegramBotToolAction exists for -- they have their own execution
# functions below.
TelegramBotSendAction = Literal["send_text", "send_artifact"]

TELEGRAM_API_ORIGIN = "https://api.telegram.org"
TELEGRAM_METHODS: dict[TelegramBotToolAction, str] = {
    "bot_info": "getMe",
    "webhook_info": "getWebhookInfo",
}
DEFAULT_TIMEOUT_SECONDS = 10.0
# ADR SS5.6: file uploads up to 25 MiB need more headroom than the
# metadata-only GET methods' 10-second timeout. sendMessage (no file)
# keeps using DEFAULT_TIMEOUT_SECONDS.
UPLOAD_TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 256_000
MAX_OUTPUT_CHARS = 12_000
MAX_SCALAR_CHARS = 2_000
MAX_ALLOWED_UPDATES = 64

BOT_INFO_FIELDS = (
    "id",
    "is_bot",
    "first_name",
    "username",
    "can_join_groups",
    "can_read_all_group_messages",
    "supports_inline_queries",
)
WEBHOOK_INFO_FIELDS = (
    "has_custom_certificate",
    "pending_update_count",
    "last_error_date",
    "last_error_message",
    "max_connections",
)
# ADR SS5.10: fixed allowlist of exactly three fields taken from a
# successful sendMessage/sendPhoto/sendDocument/sendVideo response --
# message_id and date are top-level, chat_id comes from the response's own
# nested chat.id (see _sent_message_payload below).
SENT_MESSAGE_SCALAR_FIELDS = ("message_id", "date")


# Fixed, secret-free text for a stored-but-unresolvable Bot Token (Vault
# ADR §5.8.3/§7.1 state B-broken) -- deliberately not "not configured".
_STORED_TOKEN_UNRESOLVABLE = "The stored Telegram Bot Token could not be resolved."


class TelegramBotConfigurationError(ValueError):
    pass


class TelegramBotResponseError(RuntimeError):
    pass


@dataclass(frozen=True)
class _TelegramResponse:
    http_status: int
    payload: object


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def load_telegram_bot_token() -> str:
    """Secure Credentials Vault Foundation Phase 1 ADR §5.8.1: the Bot
    Token is the `telegram_bot_token` Standard Secret -- Vault first,
    transitional env fallback only when no Vault record exists. A record
    that exists but cannot be resolved raises `VaultSecretUnavailableError`
    (never the legacy env value, §5.8.3); every caller below maps it to a
    fixed, secret-free failure. `TELEGRAM_TARGET_CHAT_ID` stays ordinary
    Configuration (ADR §5.3).
    """
    token = await resolve_standard_secret(TELEGRAM_BOT_TOKEN, env_var="TELEGRAM_BOT_TOKEN")
    if not token:
        raise TelegramBotConfigurationError("Telegram Bot integration is not configured.")
    return token


def load_telegram_target_chat_id() -> str:
    """ADR SS5.4: the single, fixed, operator-managed Configuration value
    (never entered through the UI, never accepted from an API request,
    never derivable from agent-declared params) that both new actions
    deliver to. Same posture as load_telegram_bot_token() above.
    """
    chat_id = os.getenv("TELEGRAM_TARGET_CHAT_ID", "").strip()
    if not chat_id:
        raise TelegramBotConfigurationError("Telegram Bot integration is not configured.")
    return chat_id


def resolve_telegram_destination() -> str:
    """ADR SS5.4: the Tool Invocation Registry's `resolve_destination` for
    both send_artifact/send_text -- returns TELEGRAM_TARGET_CHAT_ID
    verbatim, no separate display label. Raises the existing
    TelegramBotConfigurationError (no new exception type) when unset;
    process_tool_invocation_batch's declaration-time try/except (ADR SS5.4)
    turns that into a rejected declaration before any PEO is created.
    """
    return load_telegram_target_chat_id()


async def check_telegram_bot_readiness(
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    response_limit: int = MAX_RESPONSE_BYTES,
) -> TelegramBotReadinessResult:
    try:
        token = await load_telegram_bot_token()
    except TelegramBotConfigurationError:
        return TelegramBotReadinessResult(
            state="configured",
            status="not_configured",
            message="Telegram Bot integration is not configured on the server.",
        )
    except VaultSecretUnavailableError:
        return _readiness("configured", "authentication_failed", _STORED_TOKEN_UNRESOLVABLE)

    try:
        response = await _request_telegram_async(
            token=token,
            method="getMe",
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        )
        bot = _success_result(response)
        if not isinstance(bot, dict) or bot.get("is_bot") is not True:
            raise TelegramBotResponseError
    except asyncio.TimeoutError:
        return _readiness("authenticated", "timeout", "Telegram Bot readiness check timed out.")
    except ssl.SSLError:
        return _readiness("authenticated", "tls_failed", "Telegram Bot TLS validation failed.")
    except TelegramBotAuthenticationError:
        return _readiness("authenticated", "authentication_failed", "Telegram Bot authentication failed.")
    except (HTTPError, URLError, OSError, TelegramBotResponseError):
        return _readiness("authenticated", "unreachable", "Telegram Bot API could not be reached or returned an invalid response.")

    return _readiness("ready", "ready", "Telegram accepted the configured Bot Token and returned bounded bot identity metadata.")


class TelegramBotAuthenticationError(RuntimeError):
    pass


async def run_telegram_bot_action(
    *,
    action: TelegramBotToolAction,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    response_limit: int = MAX_RESPONSE_BYTES,
    output_limit: int = MAX_OUTPUT_CHARS,
) -> ToolExecutionResult:
    started_at = utc_now_iso()
    try:
        token = await load_telegram_bot_token()
        response = await _request_telegram_async(
            token=token,
            method=TELEGRAM_METHODS[action],
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        )
        remote_result = _success_result(response)
        if not isinstance(remote_result, dict):
            raise TelegramBotResponseError
        if action == "bot_info":
            payload = _bot_info_payload(remote_result)
        else:
            payload = _webhook_info_payload(remote_result)
        stdout, truncated = _bounded_json(payload, output_limit)
        return _execution_result(action, "ok", stdout, "", truncated, started_at)
    except TelegramBotConfigurationError:
        return _execution_result(action, "error", "", "Telegram Bot integration is not configured on the server.", False, started_at)
    except VaultSecretUnavailableError:
        return _execution_result(action, "error", "", _STORED_TOKEN_UNRESOLVABLE, False, started_at)
    except asyncio.TimeoutError:
        return _execution_result(action, "timeout", "", "Telegram Bot tool execution timed out.", False, started_at)
    except ssl.SSLError:
        return _execution_result(action, "error", "", "Telegram Bot TLS validation failed.", False, started_at)
    except (TelegramBotAuthenticationError, HTTPError, URLError, OSError, TelegramBotResponseError, ValueError):
        return _execution_result(action, "error", "", "Telegram Bot tool execution failed.", False, started_at)


def telegram_send_method_for_mime(
    mime_type: str,
) -> tuple[Literal["sendPhoto", "sendDocument", "sendVideo"], Literal["photo", "document", "video"]]:
    """ADR SS5.5: server-side-only MIME -> Telegram method mapping, never
    agent-chosen. A closed three-way `if`, not a lookup table an agent can
    influence.
    """
    if mime_type.startswith("image/"):
        return "sendPhoto", "photo"
    if mime_type == "video/mp4":
        return "sendVideo", "video"
    return "sendDocument", "document"


async def run_telegram_send_text(
    *,
    text: str,
    chat_id: str,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    response_limit: int = MAX_RESPONSE_BYTES,
    output_limit: int = MAX_OUTPUT_CHARS,
) -> ToolExecutionResult:
    """ADR SS5.3: sends `text` via sendMessage to `chat_id` -- always the
    PEO's own stored `resolved_destination`, never re-resolved here.
    """
    started_at = utc_now_iso()
    try:
        token = await load_telegram_bot_token()
        response = await _request_telegram_form_async(
            token=token,
            method="sendMessage",
            form={"chat_id": chat_id, "text": text},
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        )
        remote_result = _success_result(response)
        if not isinstance(remote_result, dict):
            raise TelegramBotResponseError
        stdout, truncated = _bounded_json(_sent_message_payload(remote_result), output_limit)
        return _execution_result("send_text", "ok", stdout, "", truncated, started_at)
    except TelegramBotConfigurationError:
        return _execution_result("send_text", "error", "", "Telegram Bot integration is not configured on the server.", False, started_at)
    except VaultSecretUnavailableError:
        return _execution_result("send_text", "error", "", _STORED_TOKEN_UNRESOLVABLE, False, started_at)
    except asyncio.TimeoutError:
        return _execution_result("send_text", "timeout", "", "Telegram Bot tool execution timed out.", False, started_at)
    except ssl.SSLError:
        return _execution_result("send_text", "error", "", "Telegram Bot TLS validation failed.", False, started_at)
    except (TelegramBotAuthenticationError, HTTPError, URLError, OSError, TelegramBotResponseError, ValueError):
        return _execution_result("send_text", "error", "", "Telegram Bot tool execution failed.", False, started_at)


@dataclass(frozen=True)
class TelegramSendClassification:
    """Run Completion Contract ADR SS15.2: the typed DEFINITENESS of one
    `sendMessage` attempt -- the information `ToolExecutionResult`
    (`ok`/`error`/`timeout`, which collapses a refused connection and an
    ambiguous mid-flight loss into the same `error`) cannot carry. Used only
    by the backend-owned completion notification; the agent-facing
    `run_telegram_send_text` and its result type are unchanged.

    `delivery` is exactly one of:

    - `delivered`           -- an HTTP 200 `ok: true` response;
    - `definitely_not_sent` -- nothing was sent: no configuration/token, a
      TLS certificate failure before the request was written, a refused
      connection or a DNS failure before the request was written, or an HTTP
      4xx `ok: false` rejection (incl. 429);
    - `ambiguous`           -- everything else (timeout, loss after the
      request was written, 5xx, redirect, oversized/unparseable response).
      AT ANY DOUBT IT IS `ambiguous`.

    `detail` is from the fixed notification-detail vocabulary (no secrets, no
    response body). `retryable` is only meaningful for `definitely_not_sent`:
    a configuration error or a deterministic 4xx rejection is never retried.
    """

    delivery: str
    detail: str
    retryable: bool = False


TELEGRAM_DELIVERED = "delivered"
TELEGRAM_DEFINITELY_NOT_SENT = "definitely_not_sent"
TELEGRAM_AMBIGUOUS = "ambiguous"


async def send_text_classified(
    *,
    text: str,
    chat_id: str,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    response_limit: int = MAX_RESPONSE_BYTES,
) -> TelegramSendClassification:
    """Sends `text` via sendMessage to `chat_id` and classifies the outcome
    per ADR SS15.2. It never retries and never raises for a transport/protocol
    problem: any exception that is not recognised as a DEFINITE non-send is
    reported as `ambiguous`."""
    try:
        token = await load_telegram_bot_token()
    except (TelegramBotConfigurationError, VaultSecretUnavailableError):
        return TelegramSendClassification(TELEGRAM_DEFINITELY_NOT_SENT, "not_configured", retryable=False)

    try:
        response = await _request_telegram_form_async(
            token=token,
            method="sendMessage",
            form={"chat_id": chat_id, "text": text},
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        )
    except asyncio.TimeoutError:
        # `wait_for` abandons the worker thread, which may still complete the
        # request: the outcome is unknowable.
        return TelegramSendClassification(TELEGRAM_AMBIGUOUS, "ambiguous_timeout")
    except ssl.SSLCertVerificationError:
        return TelegramSendClassification(TELEGRAM_DEFINITELY_NOT_SENT, "not_sent", retryable=True)
    except URLError as exc:
        # urllib wraps connect-time and send-time failures alike; only a
        # refused connection and a DNS failure PROVE that no request bytes
        # were written.
        if isinstance(exc.reason, (ConnectionRefusedError, socket.gaierror)):
            return TelegramSendClassification(TELEGRAM_DEFINITELY_NOT_SENT, "not_sent", retryable=True)
        return TelegramSendClassification(TELEGRAM_AMBIGUOUS, "ambiguous_result")
    except Exception:  # noqa: BLE001 -- anything else is ambiguous, never a guess of "not sent"
        return TelegramSendClassification(TELEGRAM_AMBIGUOUS, "ambiguous_result")

    payload = response.payload
    if isinstance(payload, dict) and isinstance(payload.get("ok"), bool):
        if payload["ok"] is True and response.http_status == 200:
            return TelegramSendClassification(TELEGRAM_DELIVERED, "delivered")
        if payload["ok"] is False and 400 <= response.http_status < 500:
            return TelegramSendClassification(
                TELEGRAM_DEFINITELY_NOT_SENT, "api_rejected", retryable=response.http_status == 429
            )
    return TelegramSendClassification(TELEGRAM_AMBIGUOUS, "ambiguous_result")


async def run_telegram_send_artifact(
    *,
    chat_id: str,
    filename: str,
    mime_type: str,
    content: bytes,
    timeout_seconds: float = UPLOAD_TIMEOUT_SECONDS,
    response_limit: int = MAX_RESPONSE_BYTES,
    output_limit: int = MAX_OUTPUT_CHARS,
) -> ToolExecutionResult:
    """ADR SS5.2/SS5.5/SS5.6: uploads the Artifact's own bytes to `chat_id`
    via whichever of sendPhoto/sendDocument/sendVideo `mime_type` selects.
    `content` is already bounded by ArtifactStore.MAX_ARTIFACT_BYTES.
    """
    started_at = utc_now_iso()
    try:
        token = await load_telegram_bot_token()
        method, upload_field = telegram_send_method_for_mime(mime_type)
        response = await _request_telegram_multipart_async(
            token=token,
            method=method,
            upload_field=upload_field,
            filename=filename,
            content=content,
            chat_id=chat_id,
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        )
        remote_result = _success_result(response)
        if not isinstance(remote_result, dict):
            raise TelegramBotResponseError
        stdout, truncated = _bounded_json(_sent_message_payload(remote_result), output_limit)
        return _execution_result("send_artifact", "ok", stdout, "", truncated, started_at)
    except TelegramBotConfigurationError:
        return _execution_result("send_artifact", "error", "", "Telegram Bot integration is not configured on the server.", False, started_at)
    except VaultSecretUnavailableError:
        return _execution_result("send_artifact", "error", "", _STORED_TOKEN_UNRESOLVABLE, False, started_at)
    except asyncio.TimeoutError:
        return _execution_result("send_artifact", "timeout", "", "Telegram Bot tool execution timed out.", False, started_at)
    except ssl.SSLError:
        return _execution_result("send_artifact", "error", "", "Telegram Bot TLS validation failed.", False, started_at)
    except (TelegramBotAuthenticationError, HTTPError, URLError, OSError, TelegramBotResponseError, ValueError):
        return _execution_result("send_artifact", "error", "", "Telegram Bot tool execution failed.", False, started_at)


async def _request_telegram_async(
    *,
    token: str,
    method: Literal["getMe", "getWebhookInfo"],
    timeout_seconds: float,
    response_limit: int,
) -> _TelegramResponse:
    return await asyncio.wait_for(
        asyncio.to_thread(
            _request_telegram,
            token=token,
            method=method,
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        ),
        timeout=timeout_seconds,
    )


def _request_telegram(
    *,
    token: str,
    method: Literal["getMe", "getWebhookInfo"],
    timeout_seconds: float,
    response_limit: int,
) -> _TelegramResponse:
    token_path = quote(token, safe=":")
    url = f"{TELEGRAM_API_ORIGIN}/bot{token_path}/{method}"
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "AI-Business-Platform-Telegram-Bot-Tool/1"}, method="GET")
    return _send_request(request, timeout_seconds=timeout_seconds, response_limit=response_limit)


async def _request_telegram_multipart_async(
    *,
    token: str,
    method: Literal["sendPhoto", "sendDocument", "sendVideo"],
    upload_field: Literal["photo", "document", "video"],
    filename: str,
    content: bytes,
    chat_id: str,
    timeout_seconds: float,
    response_limit: int,
) -> _TelegramResponse:
    return await asyncio.wait_for(
        asyncio.to_thread(
            _request_telegram_multipart,
            token=token,
            method=method,
            upload_field=upload_field,
            filename=filename,
            content=content,
            chat_id=chat_id,
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        ),
        timeout=timeout_seconds,
    )


def _request_telegram_multipart(
    *,
    token: str,
    method: Literal["sendPhoto", "sendDocument", "sendVideo"],
    upload_field: Literal["photo", "document", "video"],
    filename: str,
    content: bytes,
    chat_id: str,
    timeout_seconds: float,
    response_limit: int,
) -> _TelegramResponse:
    """ADR SS5.6: the new POST-with-multipart/form-data path shared by
    sendPhoto/sendDocument/sendVideo, built from bounded, already-validated
    inputs only (fixed chat_id, the Artifact's own already-size-bounded
    bytes, the Artifact's own filename) using only the standard library --
    no new third-party HTTP client dependency.
    """
    token_path = quote(token, safe=":")
    url = f"{TELEGRAM_API_ORIGIN}/bot{token_path}/{method}"
    body, content_type = _encode_multipart(chat_id=chat_id, upload_field=upload_field, filename=filename, content=content)
    request = Request(
        url,
        data=body,
        headers={
            "Accept": "application/json",
            "User-Agent": "AI-Business-Platform-Telegram-Bot-Tool/1",
            "Content-Type": content_type,
        },
        method="POST",
    )
    return _send_request(request, timeout_seconds=timeout_seconds, response_limit=response_limit)


async def _request_telegram_form_async(
    *,
    token: str,
    method: Literal["sendMessage"],
    form: dict[str, str],
    timeout_seconds: float,
    response_limit: int,
) -> _TelegramResponse:
    return await asyncio.wait_for(
        asyncio.to_thread(
            _request_telegram_form,
            token=token,
            method=method,
            form=form,
            timeout_seconds=timeout_seconds,
            response_limit=response_limit,
        ),
        timeout=timeout_seconds,
    )


def _request_telegram_form(
    *,
    token: str,
    method: Literal["sendMessage"],
    form: dict[str, str],
    timeout_seconds: float,
    response_limit: int,
) -> _TelegramResponse:
    """ADR SS5.6: the new POST-with-form-body path for sendMessage -- no
    file, no multipart needed.
    """
    token_path = quote(token, safe=":")
    url = f"{TELEGRAM_API_ORIGIN}/bot{token_path}/{method}"
    body = urlencode(form).encode("ascii")
    request = Request(
        url,
        data=body,
        headers={
            "Accept": "application/json",
            "User-Agent": "AI-Business-Platform-Telegram-Bot-Tool/1",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    return _send_request(request, timeout_seconds=timeout_seconds, response_limit=response_limit)


def _encode_multipart(*, chat_id: str, upload_field: str, filename: str, content: bytes) -> tuple[bytes, str]:
    boundary = f"CraftCoreTelegramBoundary{uuid.uuid4().hex}"
    safe_filename = filename.replace('"', "").replace("\r", "").replace("\n", "")
    parts: list[bytes] = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'.encode("utf-8"),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{upload_field}"; filename="{safe_filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8"),
        content,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _send_request(request: Request, *, timeout_seconds: float, response_limit: int) -> _TelegramResponse:
    """Shared opener/redirect/TLS/response-bound handling for every request
    path (GET metadata, POST multipart upload, POST form) -- ADR SS5.6:
    every existing security property (HTTPS-only with mandatory TLS
    verification, no redirects, bounded response bytes) is preserved
    unchanged and now covers the two new request paths too.
    """
    opener = build_opener(HTTPSHandler(context=ssl.create_default_context()), _NoRedirectHandler())
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            return _decode_response(response, response_limit)
    except HTTPError as exc:
        if 300 <= exc.code < 400:
            raise TelegramBotResponseError("Redirects are not allowed.") from None
        return _decode_response(exc, response_limit)
    except URLError as exc:
        if isinstance(exc.reason, ssl.SSLError):
            raise exc.reason from None
        raise


def _decode_response(response: HTTPResponse, response_limit: int) -> _TelegramResponse:
    try:
        status, payload = decode_bounded_response(response, response_limit)
    except BoundedResponseTooLargeError:
        raise TelegramBotResponseError("Response exceeded the configured limit.") from None
    return _TelegramResponse(http_status=status, payload=payload)


def _success_result(response: _TelegramResponse) -> object:
    payload = response.payload
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        raise TelegramBotResponseError
    if payload["ok"] is False:
        error_code = payload.get("error_code")
        if response.http_status in {401, 404} or error_code in {401, 404}:
            raise TelegramBotAuthenticationError
        raise TelegramBotResponseError
    if response.http_status != 200 or "result" not in payload:
        raise TelegramBotResponseError
    return payload["result"]


def _bot_info_payload(remote: dict[str, object]) -> dict[str, object]:
    return {key: _bounded_scalar(remote[key]) for key in BOT_INFO_FIELDS if key in remote}


def _webhook_info_payload(remote: dict[str, object]) -> dict[str, object]:
    payload = {key: _bounded_scalar(remote[key]) for key in WEBHOOK_INFO_FIELDS if key in remote}
    webhook_url = remote.get("url")
    if isinstance(webhook_url, str) and webhook_url:
        origin = _safe_webhook_origin(webhook_url)
        if origin is not None:
            payload["webhook_origin"] = origin
    allowed_updates = remote.get("allowed_updates")
    if isinstance(allowed_updates, list):
        payload["allowed_updates"] = [
            item[:MAX_SCALAR_CHARS]
            for item in allowed_updates[:MAX_ALLOWED_UPDATES]
            if isinstance(item, str)
        ]
    return payload


def _sent_message_payload(remote: dict[str, object]) -> dict[str, object]:
    """ADR SS5.10: fixed, bounded, three-field allowlist from a successful
    send response -- message_id, chat_id (from the response's own nested
    chat.id, reflecting what Telegram actually acknowledged, never
    re-derived from local config), and date. Not a schema change: this is
    a content convention inside the two new executors, carried the same
    way _bot_info_payload/_webhook_info_payload already carry theirs, so a
    future, separately-decided inbound phase can correlate a Telegram
    reply back to the delivery that produced it.
    """
    payload = {key: _bounded_scalar(remote[key]) for key in SENT_MESSAGE_SCALAR_FIELDS if key in remote}
    chat = remote.get("chat")
    if isinstance(chat, dict) and "id" in chat:
        payload["chat_id"] = _bounded_scalar(chat["id"])
    return payload


def _safe_webhook_origin(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
            return None
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
        return urlunsplit(("https", netloc, "", "", ""))
    except ValueError:
        return None


def _readiness(
    state: Literal["configured", "authenticated", "ready"],
    status: Literal["not_configured", "authentication_failed", "unreachable", "timeout", "tls_failed", "ready"],
    message: str,
) -> TelegramBotReadinessResult:
    return TelegramBotReadinessResult(state=state, status=status, message=message)


def _execution_result(
    action: TelegramBotToolAction | TelegramBotSendAction,
    status: Literal["ok", "error", "timeout"],
    stdout: str,
    stderr: str,
    truncated: bool,
    started_at: str,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id="telegram_bot",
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
