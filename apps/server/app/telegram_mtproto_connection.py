"""Telegram MTProto Tool Execution Phase 1 (docs/decisions/
telegram-mtproto-tool-execution-phase1-adr.md SS5.4): the narrow,
Telegram-specific connection boundary. This module is the only place in
the codebase that reads TELEGRAM_MTPROTO_API_ID/_API_HASH, the only runtime boundary
that opens paths inside protected session storage (offline U/R lifecycle helpers
are separate), and
the only place that touches a Telethon client object. Everything else
(the tool_execution module, main.py's endpoints, the frontend) only ever
sees the bounded TelegramMtprotoStatusResult this module returns -- never
a raw client, session object, or Telethon exception.

No Tool Invocation Action, PEO, or MCP surface is registered anywhere in
this module (ADR SS4/SS5.1) -- every method here is reachable only from
the bounded, operator-driven backend/API surface added to main.py.

Independent Implementation Review (Review Fix pass) confirmed against a
real Telethon 1.44.0 install:

- Constructing `TelegramClient(session_path, api_id, api_hash)` creates
  the SQLite session file synchronously, with mode 0o644, before any
  network call -- permission hardening run only before construction is
  not sufficient (Finding 1).
- `TelegramClient.disconnect()` only closes the local transport and the
  session's own sqlite3 handle (`session.close()`); it never revokes the
  server-side Telegram session, and the same client object can be
  `connect()`-ed again afterwards (`session` stays non-None; only
  `log_out()` -- never called by this module -- sets it to None). Cleanup
  is therefore always a plain disconnect, never a logout (Finding 3).
"""

import asyncio
import os
import re
import sqlite3
import stat
from .installation_config import installed_mtproto_root, InstallationConfigurationError
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from telethon import TelegramClient
from telethon import errors as telethon_errors
from telethon.tl.functions.contacts import GetContactsRequest
from telethon.tl.types import DocumentAttributeFilename, InputPeerUser

from .vault_secret_store import (
    TELEGRAM_MTPROTO_API_HASH,
    TELEGRAM_MTPROTO_API_ID,
    VaultSecretUnavailableError,
    resolve_standard_secret,
)
from .models import (
    TelegramMtprotoIdentity,
    TelegramMtprotoLookupRecipientResult,
    TelegramMtprotoRecipientCandidate,
    TelegramMtprotoState,
    TelegramMtprotoStatusResult,
)


API_ID_ENV = "TELEGRAM_MTPROTO_API_ID"
API_HASH_ENV = "TELEGRAM_MTPROTO_API_HASH"

# Private/direct-launch default only. Installed U/R R1 resolves the persistent
# installation-owned root lazily, without release-local fallback.
# ADR SS5.6: one protected, server-side, process-owned directory for the
# single configured account's session -- deliberately beside the owning
# module rather than under the generic `storage/` runtime convention,
# mirroring the MCP OAuth Phase 3 precedent
# (apps/mcp-adapter/.oauth-state.json*) of a dedicated, explicitly
# .gitignore'd location for generated secret material. Not fixed by the
# ADR itself (SS5.6: "implementation detail"); resolved relative to this
# file, independent of process working directory.
SESSION_DIR = Path(__file__).resolve().parent.parent / ".telegram_mtproto_session"
SESSION_FILENAME = "telegram_mtproto.session"

_LoginStage = Literal["code_required", "password_required"]

_MESSAGES: dict[TelegramMtprotoState, str] = {
    "not_configured": "Telegram MTProto integration is not configured on the server.",
    "authentication_required": "Telegram MTProto is configured but not authenticated. Start login with a phone number.",
    "code_required": "Telegram sent a login code to the account's active sessions. Submit it to continue.",
    "password_required": "This account has a cloud password (2FA) enabled. Submit it to continue.",
    "authenticated": "Signed in, but the bounded identity check has not been confirmed yet.",
    "ready": "Telegram MTProto is authenticated and identity-verified.",
}


class TelegramMtprotoConfigurationError(ValueError):
    pass


class TelegramMtprotoInvalidStateError(RuntimeError):
    """Raised when a login step is requested from a lifecycle state that
    does not allow it (ADR SS5.8's per-step state precondition), including
    a concurrent/repeated login attempt (SS5.8/SS7/SS9 acceptance
    criterion)."""


class TelegramMtprotoRetryableInputError(RuntimeError):
    """Wrong code/password, but the challenge itself has not expired --
    ADR SS5.5.1: state remains in the current step, the operator may retry
    within the same attempt."""


class TelegramMtprotoExpiredChallengeError(RuntimeError):
    """The login challenge expired or became irrecoverably invalid (ADR
    SS5.5.1, Revision 1, closes Finding 2 of the original ADR review) --
    the transient attempt is already discarded and the state already
    reset to authentication_required by the time this is raised."""


class TelegramMtprotoTransportError(RuntimeError):
    """Network/transport failure, or a transient/unrecognized Telegram
    RPC condition (e.g. FloodWaitError or any RPCError not specifically
    known to mean "this challenge is dead"), talking to Telegram -- never
    treated as an invalidity signal (ADR SS5.9 fail-closed applies only to
    actual invalidity, not to unreachability or rate-limiting). The
    in-progress login attempt, if any, is preserved so the operator can
    retry the same step (Review Fix Finding 3)."""


class TelegramMtprotoSessionProtectionError(TelegramMtprotoTransportError):
    """Review Fix Finding 1: raised when the connection boundary cannot
    guarantee the ADR SS5.6 filesystem protection contract (0700
    directory / 0600 files) for the session storage directory. A subclass
    of TelegramMtprotoTransportError so every existing catch site already
    handles it identically (bounded, non-echoing 503) without needing a
    new HTTP-layer branch; fail-closed rather than continuing with an
    unprotected session."""


class TelegramMtprotoNotReadyError(RuntimeError):
    """Telegram MTProto Outbound Delivery Phase 1 ADR SS5.3/SS5.6/SS5.8:
    raised by lookup/declare-time/execution-time methods when the account
    is not currently authenticated and ready (not configured, mid login
    attempt, or the persisted session is not currently authorized) -- a
    distinct condition from TelegramMtprotoTransportError (a network/RPC
    failure talking to an otherwise-ready account)."""


class _MtprotoClient(Protocol):
    """The exact subset of telethon.TelegramClient this module calls --
    lets tests inject a fake without touching the network (task
    instruction: no real Telegram login in automated tests)."""

    async def connect(self) -> None: ...

    def is_connected(self) -> bool: ...

    async def disconnect(self) -> None: ...

    async def is_user_authorized(self) -> bool: ...

    async def send_code_request(self, phone: str) -> object: ...

    async def sign_in(
        self,
        *,
        phone: str | None = None,
        code: str | None = None,
        password: str | None = None,
        phone_code_hash: str | None = None,
    ) -> object: ...

    async def get_me(self) -> object | None: ...

    # Telegram MTProto Outbound Delivery Phase 1 ADR SS5.3/SS5.6/SS5.8: the
    # narrow additional surface lookup_recipient/send_text/send_document
    # need -- `__call__` invokes a raw MTProto request (here, always and
    # only GetContactsRequest(hash=0)), the same mechanism real
    # telethon.TelegramClient itself uses for every raw request.
    async def __call__(self, request: object) -> object: ...

    async def send_message(self, entity: object, message: str) -> object: ...

    async def send_file(
        self,
        entity: object,
        file: object,
        *,
        force_document: bool,
        mime_type: str,
        attributes: list[object],
    ) -> object: ...

    async def get_input_entity(self, peer: object) -> object: ...


def _default_client_factory(session_path: str, api_id: int, api_hash: str) -> _MtprotoClient:
    return TelegramClient(session_path, api_id, api_hash)


async def _load_api_credentials() -> tuple[int, str]:
    """Secure Credentials Vault Foundation Phase 1 ADR §5.8.1: the static
    bootstrap `api_id`/`api_hash` are the `telegram_mtproto_api_id` /
    `telegram_mtproto_api_hash` Standard Secrets -- each resolved
    independently, Vault first, transitional env fallback only when no
    Vault record exists for that secret. The interactive Telethon login
    session (`SESSION_DIR`) is unrelated to the Vault and untouched. A
    stored-but-unresolvable record fails closed (§5.8.3) as the module's
    existing bounded, non-echoing `TelegramMtprotoTransportError`, never
    as "not configured" and never via the legacy env value.
    """
    try:
        raw_api_id = await resolve_standard_secret(TELEGRAM_MTPROTO_API_ID, env_var=API_ID_ENV) or ""
        api_hash = await resolve_standard_secret(TELEGRAM_MTPROTO_API_HASH, env_var=API_HASH_ENV) or ""
    except VaultSecretUnavailableError:
        raise TelegramMtprotoTransportError("vault_secret_unavailable") from None
    if not raw_api_id or not api_hash:
        raise TelegramMtprotoConfigurationError("Telegram MTProto integration is not configured.")
    try:
        api_id = int(raw_api_id)
    except ValueError:
        raise TelegramMtprotoConfigurationError("Telegram MTProto integration is not configured.") from None
    return api_id, api_hash


async def is_telegram_mtproto_configured() -> bool:
    try:
        await _load_api_credentials()
    except TelegramMtprotoConfigurationError:
        return False
    return True


@dataclass
class _LoginAttempt:
    """ADR SS5.5/SS9: transient, in-process-memory only -- never persisted,
    never survives a backend restart."""

    phone: str
    phone_code_hash: str
    stage: _LoginStage


def _identity_from_user(user: object) -> TelegramMtprotoIdentity | None:
    user_id = getattr(user, "id", None)
    if not isinstance(user_id, int):
        return None
    username = getattr(user, "username", None)
    first_name = getattr(user, "first_name", None)
    last_name = getattr(user, "last_name", None)
    return TelegramMtprotoIdentity(
        telegram_user_id=user_id,
        username=username if isinstance(username, str) else None,
        first_name=first_name if isinstance(first_name, str) else None,
        last_name=last_name if isinstance(last_name, str) else None,
    )


# -- Telegram MTProto Outbound Delivery Phase 1 (docs/decisions/
# telegram-mtproto-outbound-delivery-phase1-adr.md SS5.3/SS5.6/SS5.8) ------
#
# lookup_recipient/resolve_recipient_for_declaration/send_text/send_document
# below are the only additional Telethon-touching surface this module
# exposes for outbound delivery -- every one of them talks to Telegram
# exclusively through contacts.GetContactsRequest(hash=0) (the same
# doubly-reconfirmed trusted source ADR SS2 establishes: "the only API
# reflecting exactly the list the operator saved as their Telegram address
# book") plus, for the actual send, TelegramClient.send_message/send_file.
# access_hash never leaves this module (ADR SS7) -- _LiveContactRecord
# carries it internally only for InputPeerUser construction.

MAX_LOOKUP_CANDIDATES = 10


def _normalize_match_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).lower()


@dataclass(frozen=True)
class _LiveContactRecord:
    """Internal-only projection of one live Telegram contact. Never
    returned to any caller outside this module -- lookup_recipient/
    resolve_recipient_for_declaration only ever expose the bounded,
    access_hash-free TelegramMtprotoRecipientCandidate/display string built
    from it (ADR SS5.3/SS7)."""

    user_id: int
    access_hash: int | None
    first_name: str | None
    last_name: str | None
    username: str | None
    usernames: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class TelegramMtprotoSendOutcome:
    """Execution-time result of send_text/send_document below.
    `status == "recipient_unavailable"` means SS5.8's mandatory live
    membership check found the recipient is not currently a private
    contact -- no Telethon send call was made in that case."""

    status: Literal["ok", "recipient_unavailable"]
    message_id: int | None = None
    sent_at: str | None = None


def _record_from_user(user_id: int, user: object) -> _LiveContactRecord:
    primary_username = getattr(user, "username", None)
    primary_username = primary_username if isinstance(primary_username, str) and primary_username else None
    usernames: list[str] = [primary_username] if primary_username else []
    for entry in getattr(user, "usernames", None) or ():
        name = getattr(entry, "username", None)
        if isinstance(name, str) and name and name not in usernames:
            usernames.append(name)
    first_name = getattr(user, "first_name", None)
    last_name = getattr(user, "last_name", None)
    access_hash = getattr(user, "access_hash", None)
    return _LiveContactRecord(
        user_id=user_id,
        access_hash=access_hash if isinstance(access_hash, int) else None,
        first_name=first_name if isinstance(first_name, str) and first_name else None,
        last_name=last_name if isinstance(last_name, str) and last_name else None,
        username=primary_username,
        usernames=tuple(usernames),
    )


def _display_name(record: _LiveContactRecord) -> str:
    parts = [part for part in (record.first_name, record.last_name) if part]
    if parts:
        return " ".join(parts)
    if record.username:
        return record.username
    return f"Telegram user {record.user_id}"


def _display_string(record: _LiveContactRecord) -> str:
    """ADR SS5.6 item 3: `display_name [+ " (@" + username + ")"]`."""
    name = _display_name(record)
    return f"{name} (@{record.username})" if record.username else name


def _match_texts(record: _LiveContactRecord) -> tuple[str, ...]:
    texts: list[str] = []
    full_name = " ".join(part for part in (record.first_name, record.last_name) if part)
    if full_name:
        texts.append(full_name)
    if record.first_name:
        texts.append(record.first_name)
    if record.last_name:
        texts.append(record.last_name)
    for username in record.usernames:
        texts.append(username)
        texts.append(f"@{username}")
    return tuple(texts)


def _candidate_matches(record: _LiveContactRecord, normalized_query: str) -> bool:
    """ADR SS5.3: exact, case-insensitive, whitespace-normalized match
    only -- no partial/fuzzy/Levenshtein-like comparison of any kind."""
    return any(_normalize_match_text(text) == normalized_query for text in _match_texts(record))


def _to_candidate(record: _LiveContactRecord) -> TelegramMtprotoRecipientCandidate:
    return TelegramMtprotoRecipientCandidate(
        telegram_user_id=record.user_id, display_name=_display_name(record), username=record.username
    )


def _find_live_member(contacts_list: list, users_by_id: dict, recipient_user_id: int) -> object | None:
    """ADR SS5.6/SS5.8: `recipient_user_id` must be present among the
    live response's own Contact records (current private-contact
    membership) AND resolve to a non-deleted User -- never merely "some
    User object was once seen". Returns the raw Telethon User (never
    exposed outside this module) or None."""
    is_current_contact = any(getattr(contact, "user_id", None) == recipient_user_id for contact in contacts_list)
    if not is_current_contact:
        return None
    user = users_by_id.get(recipient_user_id)
    if user is None or getattr(user, "deleted", False):
        return None
    return user


def _message_id(message: object) -> int | None:
    value = getattr(message, "id", None)
    return value if isinstance(value, int) else None


def _message_date_iso(message: object) -> str | None:
    value = getattr(message, "date", None)
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else None


class TelegramMtprotoConnection:
    """ADR SS5.4's connection boundary. One instance per backend process
    (module-level singleton below), owning exactly one Telethon client for
    the single configured account (ADR SS5.8: not Workspace-scoped, one
    global account per installation).
    """

    def __init__(
        self,
        *,
        session_dir: Path | None = None,
        client_factory=_default_client_factory,
    ) -> None:
        self._installed_session = session_dir is None
        session_dir = session_dir if session_dir is not None else SESSION_DIR
        self._session_dir = session_dir
        self._session_path = session_dir / SESSION_FILENAME
        self._client_factory = client_factory
        # ADR SS5.8: concurrent/repeated login attempts must be serialized,
        # never allowed to interleave into an inconsistent state.
        self._lock = asyncio.Lock()
        self._client: _MtprotoClient | None = None
        self._login_attempt: _LoginAttempt | None = None

    async def status(self) -> TelegramMtprotoStatusResult:
        async with self._lock:
            return await self._compute_status()

    async def start_login(self, *, phone: str) -> TelegramMtprotoStatusResult:
        phone = phone.strip()
        async with self._lock:
            current = await self._compute_status()
            if current.state != "authentication_required":
                raise TelegramMtprotoInvalidStateError("login/phone is only valid from authentication_required.")
            if not phone:
                raise TelegramMtprotoRetryableInputError("A phone number is required.")
            client = await self._connected_client()
            try:
                sent = await client.send_code_request(phone)
            except telethon_errors.FloodWaitError as exc:
                raise TelegramMtprotoTransportError("flood_wait") from exc
            except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                raise TelegramMtprotoTransportError("send_code_request") from exc
            except telethon_errors.RPCError as exc:
                raise TelegramMtprotoRetryableInputError("send_code_request_rejected") from exc
            finally:
                # Review Fix Finding 3: one reusable cleanup path, applied
                # after every client-touching operation regardless of
                # outcome -- never leaves a connected client/open SQLite
                # handle lingering past the single RPC that needed it.
                await self._cleanup_client()
            phone_code_hash = getattr(sent, "phone_code_hash", None)
            if not isinstance(phone_code_hash, str) or not phone_code_hash:
                raise TelegramMtprotoTransportError("send_code_request_malformed_response")
            self._login_attempt = _LoginAttempt(phone=phone, phone_code_hash=phone_code_hash, stage="code_required")
            return self._result("code_required")

    async def submit_code(self, *, code: str) -> TelegramMtprotoStatusResult:
        async with self._lock:
            attempt = self._login_attempt
            if attempt is None or attempt.stage != "code_required":
                raise TelegramMtprotoInvalidStateError("login/code is only valid from code_required.")
            client = await self._connected_client()
            try:
                user = await client.sign_in(phone=attempt.phone, code=code, phone_code_hash=attempt.phone_code_hash)
            except telethon_errors.SessionPasswordNeededError:
                self._login_attempt = _LoginAttempt(
                    phone=attempt.phone, phone_code_hash=attempt.phone_code_hash, stage="password_required"
                )
                return self._result("password_required")
            except telethon_errors.FloodWaitError as exc:
                # Review Fix Finding 3: a rate-limit is transient -- the
                # challenge itself may still be valid, so the attempt is
                # explicitly preserved (never discarded here).
                raise TelegramMtprotoTransportError("flood_wait") from exc
            except (telethon_errors.PhoneCodeInvalidError, telethon_errors.PhoneCodeEmptyError) as exc:
                raise TelegramMtprotoRetryableInputError("code_invalid") from exc
            except (telethon_errors.PhoneCodeExpiredError, telethon_errors.PhoneCodeHashEmptyError) as exc:
                # Specifically known irrecoverable-challenge signals only
                # (Review Fix Finding 3) -- not every RPCError.
                self._login_attempt = None
                raise TelegramMtprotoExpiredChallengeError("code_expired") from exc
            except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                raise TelegramMtprotoTransportError("sign_in") from exc
            except telethon_errors.RPCError as exc:
                # Review Fix Finding 3: an unrecognized RPCError is failed
                # closed as a bounded, operator-visible transport error
                # WITHOUT destroying a possibly-still-valid attempt -- the
                # operator can always escape deterministically via
                # login/cancel (ADR SS5.5.1) if it truly cannot succeed.
                raise TelegramMtprotoTransportError("sign_in_rejected") from exc
            finally:
                await self._cleanup_client()
            return await self._finish_sign_in(user)

    async def submit_password(self, *, password: str) -> TelegramMtprotoStatusResult:
        async with self._lock:
            attempt = self._login_attempt
            if attempt is None or attempt.stage != "password_required":
                raise TelegramMtprotoInvalidStateError("login/password is only valid from password_required.")
            client = await self._connected_client()
            try:
                user = await client.sign_in(password=password)
            except telethon_errors.FloodWaitError as exc:
                raise TelegramMtprotoTransportError("flood_wait") from exc
            except (telethon_errors.PasswordHashInvalidError, telethon_errors.PasswordEmptyError) as exc:
                raise TelegramMtprotoRetryableInputError("password_invalid") from exc
            except telethon_errors.SrpIdInvalidError as exc:
                # Telegram's own signal that the SRP challenge parameters
                # are stale -- the specific, known-irrecoverable case for
                # the password step (Review Fix Finding 3).
                self._login_attempt = None
                raise TelegramMtprotoExpiredChallengeError("password_challenge_expired") from exc
            except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                raise TelegramMtprotoTransportError("sign_in") from exc
            except telethon_errors.RPCError as exc:
                raise TelegramMtprotoTransportError("sign_in_rejected") from exc
            finally:
                await self._cleanup_client()
            return await self._finish_sign_in(user)

    async def cancel_login(self) -> TelegramMtprotoStatusResult:
        """ADR SS5.5.1/SS5.10 (Revision 1, closes Finding 2 of the original
        ADR review): operates only on an unfinished interactive attempt --
        never revokes an already authenticated session, never a logout.
        Review Fix Finding 3: also releases any client/session resources
        the cancelled attempt may have opened."""
        async with self._lock:
            if self._login_attempt is None:
                raise TelegramMtprotoInvalidStateError("login/cancel requires an in-progress login attempt.")
            self._login_attempt = None
            await self._cleanup_client()
            return self._result("authentication_required")

    async def shutdown(self) -> None:
        """Review Fix Finding 3: application-shutdown cleanup, wired into
        main.py's existing `@app.on_event("shutdown")` handler. Plain
        disconnect only -- never `log_out()` -- so a valid persisted
        session is reused normally on the next process start."""
        async with self._lock:
            await self._cleanup_client()

    # -- Telegram MTProto Outbound Delivery Phase 1 (ADR SS5.3/SS5.6/SS5.8) --

    async def lookup_recipient(self, query: str) -> TelegramMtprotoLookupRecipientResult:
        """ADR SS5.3: bounded, deterministic recipient lookup against the
        account's current Telegram contacts. Never persisted, never a
        second network call beyond the one GetContactsRequest below."""
        normalized_query = _normalize_match_text(query)
        async with self._lock:
            client = await self._authorized_client()
            try:
                contacts_list, users_by_id = await self._fetch_contacts_response(client)
            finally:
                await self._cleanup_client()

        records: list[_LiveContactRecord] = []
        for contact in contacts_list:
            contact_user_id = getattr(contact, "user_id", None)
            user = users_by_id.get(contact_user_id)
            if user is None or getattr(user, "deleted", False):
                continue
            records.append(_record_from_user(contact_user_id, user))

        matches = [record for record in records if _candidate_matches(record, normalized_query)]
        if not matches:
            return TelegramMtprotoLookupRecipientResult(status="not_found", candidates=[])
        if len(matches) > MAX_LOOKUP_CANDIDATES:
            # ADR SS5.3: bounded -- more than 10 matches is reported as
            # "ambiguous" without enumerating them, never the exact count.
            return TelegramMtprotoLookupRecipientResult(status="ambiguous", candidates=[])
        status: Literal["found_unique", "ambiguous"] = "found_unique" if len(matches) == 1 else "ambiguous"
        return TelegramMtprotoLookupRecipientResult(status=status, candidates=[_to_candidate(r) for r in matches])

    async def resolve_recipient_for_declaration(self, recipient_user_id: int) -> str | None:
        """ADR SS5.6: declare-time live validation, run before any PEO is
        created. Returns the human-readable resolved_destination string
        built from the CURRENT contact record when recipient_user_id is a
        current private contact; None when it is not (the caller rejects
        the declaration -- ADR SS5.4's existing generic destination-
        resolution-failure handling in tool_invocation_execution.py)."""
        async with self._lock:
            client = await self._authorized_client()
            try:
                contacts_list, users_by_id = await self._fetch_contacts_response(client)
            finally:
                await self._cleanup_client()
        user = _find_live_member(contacts_list, users_by_id, recipient_user_id)
        if user is None:
            return None
        return _display_string(_record_from_user(recipient_user_id, user))

    async def send_text(self, *, recipient_user_id: int, text: str) -> TelegramMtprotoSendOutcome:
        """ADR SS5.8: execution-time entry point for send_text. Performs a
        fresh, mandatory live membership check immediately before the
        actual Telethon send -- never trusts declare-time's earlier
        confirmation, never the persistent entity cache as membership
        evidence (SS5.8 steps 2-3, Revision 1, closes Finding 1)."""
        async with self._lock:
            client = await self._authorized_client()
            try:
                peer = await self._confirm_membership_and_get_peer(client, recipient_user_id)
                if peer is None:
                    return TelegramMtprotoSendOutcome(status="recipient_unavailable")
                try:
                    message = await client.send_message(peer, text)
                except telethon_errors.FloodWaitError as exc:
                    raise TelegramMtprotoTransportError("flood_wait") from exc
                except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                    raise TelegramMtprotoTransportError("send_message") from exc
                except telethon_errors.RPCError as exc:
                    raise TelegramMtprotoTransportError("send_message_rejected") from exc
            finally:
                await self._cleanup_client()
        return TelegramMtprotoSendOutcome(status="ok", message_id=_message_id(message), sent_at=_message_date_iso(message))

    async def send_document(
        self, *, recipient_user_id: int, filename: str, mime_type: str, content: bytes
    ) -> TelegramMtprotoSendOutcome:
        """ADR SS4.5/SS5.10 (Revision 1, closes Finding 3): always sends as
        a Telegram Document -- force_document=True, explicit mime_type, and
        a DocumentAttributeFilename carrying the Artifact's own original
        filename -- for any MIME type without exception, so filename/MIME
        are always preserved. Same mandatory live membership check as
        send_text above."""
        async with self._lock:
            client = await self._authorized_client()
            try:
                peer = await self._confirm_membership_and_get_peer(client, recipient_user_id)
                if peer is None:
                    return TelegramMtprotoSendOutcome(status="recipient_unavailable")
                try:
                    message = await client.send_file(
                        peer,
                        content,
                        force_document=True,
                        mime_type=mime_type,
                        attributes=[DocumentAttributeFilename(file_name=filename)],
                    )
                except telethon_errors.FloodWaitError as exc:
                    raise TelegramMtprotoTransportError("flood_wait") from exc
                except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
                    raise TelegramMtprotoTransportError("send_file") from exc
                except telethon_errors.RPCError as exc:
                    raise TelegramMtprotoTransportError("send_file_rejected") from exc
            finally:
                await self._cleanup_client()
        return TelegramMtprotoSendOutcome(status="ok", message_id=_message_id(message), sent_at=_message_date_iso(message))

    # -- Telegram MTProto Outbound Delivery Phase 1: internal helpers --

    async def _authorized_client(self) -> _MtprotoClient:
        """Must be called with self._lock already held -- lookup/declare-
        time/execution-time all serialize through the same lock login
        already uses, so an outbound call can never interleave with an
        in-progress login attempt. Fail-closed:
        TelegramMtprotoNotReadyError when a login attempt is in progress,
        the integration is not configured, or the persisted session is not
        currently authorized with Telegram."""
        if self._login_attempt is not None:
            raise TelegramMtprotoNotReadyError("login_in_progress")
        if not await is_telegram_mtproto_configured():
            raise TelegramMtprotoNotReadyError("not_configured")
        try:
            client = await self._connected_client()
        except sqlite3.Error:
            self._reset_corrupt_session()
            raise TelegramMtprotoNotReadyError("authentication_required") from None
        try:
            authorized = await client.is_user_authorized()
        except telethon_errors.FloodWaitError as exc:
            await self._cleanup_client()
            raise TelegramMtprotoTransportError("flood_wait") from exc
        except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
            await self._cleanup_client()
            raise TelegramMtprotoTransportError("is_user_authorized") from exc
        if not authorized:
            await self._cleanup_client()
            raise TelegramMtprotoNotReadyError("authentication_required")
        return client

    async def _fetch_contacts_response(self, client: _MtprotoClient) -> tuple[list, dict]:
        """The one shared, doubly-reconfirmed trusted source (ADR SS2/SS5.3/
        SS5.6/SS5.8) every lookup/declare-time/execution-time method reads
        current private-contact membership from -- always a fresh call,
        never cached, never the persistent Telethon entity cache. Maps
        transport/RPC failures the same way every other Telethon-touching
        call in this class already does, so a GetContactsRequest failure
        (e.g. a flood wait) is a bounded TelegramMtprotoTransportError, not
        an uncaught raw Telethon exception."""
        try:
            result = await client(GetContactsRequest(hash=0))
        except telethon_errors.FloodWaitError as exc:
            raise TelegramMtprotoTransportError("flood_wait") from exc
        except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
            raise TelegramMtprotoTransportError("get_contacts") from exc
        except telethon_errors.RPCError as exc:
            raise TelegramMtprotoTransportError("get_contacts_rejected") from exc
        contacts_list = list(getattr(result, "contacts", None) or [])
        users_by_id = {getattr(user, "id", None): user for user in (getattr(result, "users", None) or [])}
        return contacts_list, users_by_id

    async def _confirm_membership_and_get_peer(
        self, client: _MtprotoClient, recipient_user_id: int
    ) -> InputPeerUser | None:
        """ADR SS5.8 steps 2-5 (Revision 1, closes Finding 1): a fresh live
        membership check is mandatory and primary; the persistent Telethon
        entity cache is never consulted as membership evidence, only (step
        5, narrow fallback) for peer *shape* reconstruction after
        membership is already confirmed live, and only when the live
        response itself unexpectedly carries no access_hash."""
        contacts_list, users_by_id = await self._fetch_contacts_response(client)
        user = _find_live_member(contacts_list, users_by_id, recipient_user_id)
        if user is None:
            return None
        access_hash = getattr(user, "access_hash", None)
        if isinstance(access_hash, int):
            # SS5.8 step 4: reconstruct directly from the same live
            # response that already confirmed membership -- no second
            # network call, no cache consultation.
            return InputPeerUser(user_id=recipient_user_id, access_hash=access_hash)
        # SS5.8 step 5: narrow defensive fallback for the rare case where
        # the live User object is unexpectedly a `min` object without
        # access_hash. Membership is already confirmed above -- this call
        # is consulted only for peer shape, never re-checked as membership
        # evidence. A groups/channels result here is explicitly rejected
        # (ADR SS5.11) by the isinstance(..., InputPeerUser) check below.
        try:
            entity = await client.get_input_entity(recipient_user_id)
        except Exception:
            return None
        return entity if isinstance(entity, InputPeerUser) else None

    # -- internal --

    async def _finish_sign_in(self, user: object) -> TelegramMtprotoStatusResult:
        # sign_in() has already succeeded with Telegram at this point --
        # the transient attempt is done regardless of what happens below,
        # and must never linger and be reported as still code_required/
        # password_required by a later status() call.
        self._login_attempt = None
        identity = _identity_from_user(user)
        if identity is None:
            return self._result("authentication_required")
        # Review Fix Finding 1: Telethon has just written the authorized
        # session to disk (sign_in's own session.save()) -- harden once
        # more before reporting success. If it cannot be guaranteed, fail
        # closed to "authenticated" (signed in with Telegram, but not
        # exposed as ready until the local session file is protected) --
        # this Telegram session itself is never destroyed by this branch.
        if not self._secure_session_directory():
            return self._result("authenticated")
        return self._result("ready", identity=identity)

    async def _compute_status(self) -> TelegramMtprotoStatusResult:
        self._resolve_installed_session()
        if not await is_telegram_mtproto_configured():
            return self._result("not_configured")
        if self._login_attempt is not None:
            return self._result(self._login_attempt.stage)
        if not self._session_path.exists():
            return self._result("authentication_required")
        # Review Fix Finding 2: no process-lifetime readiness cache --
        # every status() check performs a fresh, bounded
        # is_user_authorized()/get_me() round trip so a session revoked
        # after an earlier "ready" result is detected on the very next
        # check, not only after a backend restart. Still just two bounded
        # RPCs per explicit, operator/request-driven call -- no
        # background polling is introduced.
        return await self._verify_persisted_session()

    async def _verify_persisted_session(self) -> TelegramMtprotoStatusResult:
        try:
            client = await self._connected_client()
        except sqlite3.Error:
            self._reset_corrupt_session()
            return self._result("authentication_required")
        except TelegramMtprotoSessionProtectionError:
            return self._result("authenticated")
        try:
            authorized = await client.is_user_authorized()
        except telethon_errors.FloodWaitError:
            await self._cleanup_client()
            return self._result("authenticated")
        except (OSError, ConnectionError, asyncio.TimeoutError):
            await self._cleanup_client()
            return self._result("authenticated")
        if not authorized:
            await self._cleanup_client()
            return self._result("authentication_required")
        try:
            user = await client.get_me()
        except telethon_errors.FloodWaitError:
            await self._cleanup_client()
            return self._result("authenticated")
        except (OSError, ConnectionError, asyncio.TimeoutError):
            await self._cleanup_client()
            return self._result("authenticated")
        identity = _identity_from_user(user) if user is not None else None
        if identity is None:
            await self._cleanup_client()
            return self._result("authentication_required")
        secured = self._secure_session_directory()
        await self._cleanup_client()
        if not secured:
            # Review Fix Finding 1: verified-valid with Telegram, but the
            # local protection guarantee could not be re-confirmed -- fail
            # closed short of "ready" rather than expose identity.
            return self._result("authenticated")
        return self._result("ready", identity=identity)

    async def _connected_client(self) -> _MtprotoClient:
        if self._client is None:
            api_id, api_hash = await _load_api_credentials()
            if not self._secure_session_directory():
                raise TelegramMtprotoSessionProtectionError("unsafe_session_boundary")
            try:
                client = self._client_factory(str(self._session_path), api_id, api_hash)
            except Exception:
                # Review Fix Finding 1: best-effort harden whatever got
                # created before the failure, without masking the
                # original exception (e.g. sqlite3.Error for a corrupt
                # file, handled by callers).
                self._secure_session_directory()
                raise
            self._client = client
            # Review Fix Finding 1 (confirmed against real Telethon
            # 1.44.0): constructing TelegramClient(...) creates the
            # SQLite session file synchronously, with default (0o644)
            # permissions, before any network call -- the pre-construction
            # harden above is not sufficient on its own.
            if not self._secure_session_directory():
                raise TelegramMtprotoSessionProtectionError("post_construction_harden_failed")
        if not self._client.is_connected():
            await self._client.connect()
            if not self._secure_session_directory():
                await self._disconnect_client()
                raise TelegramMtprotoSessionProtectionError("post_connect_harden_failed")
        return self._client

    async def _disconnect_client(self) -> None:
        if self._client is not None and self._client.is_connected():
            await self._client.disconnect()

    async def _cleanup_client(self) -> None:
        """Review Fix Finding 3: the one reusable resource-release path --
        disconnects the Telethon client (closing its SQLite handle via
        Telethon's own `disconnect()` -> `session.close()`, confirmed
        against real Telethon 1.44.0) without ever calling `log_out()`, so
        a valid persisted Telegram session is never revoked by cleanup,
        and re-hardens whatever is left on disk. Idempotent/safe to call
        when nothing is connected."""
        await self._disconnect_client()
        self._secure_session_directory()

    def _reset_corrupt_session(self) -> None:
        """ADR SS5.9: fail-closed, no implicit repair attempt -- a corrupt
        session is discarded (not repaired), the operator starts a fresh
        interactive login."""
        self._resolve_installed_session()
        self._client = None
        if self._session_dir.exists():
            for entry in self._session_dir.iterdir():
                try:
                    if entry.is_file():
                        entry.unlink()
                except OSError:
                    pass
            try:
                os.chmod(self._session_dir, 0o700)
            except OSError:
                pass

    def _resolve_installed_session(self) -> bool:
        if self._installed_session:
            try:
                root = installed_mtproto_root()
            except (OSError, InstallationConfigurationError):
                raise TelegramMtprotoSessionProtectionError("unsafe_installed_session_layout") from None
            if root is not None:
                self._session_dir = root
                self._session_path = root / SESSION_FILENAME
                return True
        return False

    def _secure_session_directory(self) -> bool:
        """ADR SS5.6 (Revision 1, closes Finding 3 of the original ADR
        review): protects the whole directory and every file inside it --
        whatever the selected Telethon session backend actually produced
        (main SQLite file plus any journal/temp/sidecar files), not just
        one nominal filename. Review Fix Finding 1: returns whether the
        guarantee actually holds after this call, so callers can fail
        closed instead of silently continuing with loose permissions."""
        try:
            persistent = self._resolve_installed_session()
            if persistent:
                for entry in self._session_dir.iterdir():
                    st = entry.lstat()
                    if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_gid != 0 or st.st_nlink != 1
                            or entry.name not in {SESSION_FILENAME, SESSION_FILENAME+'-wal', SESSION_FILENAME+'-shm', SESSION_FILENAME+'-journal'}):
                        return False
            self._session_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self._session_dir, 0o700)
            entries = list(self._session_dir.iterdir())
        except (OSError, TelegramMtprotoSessionProtectionError):
            return False
        ok = True
        for entry in entries:
            if entry.is_file():
                try:
                    os.chmod(entry, 0o600)
                except OSError:
                    ok = False
        return ok

    def _result(self, state: TelegramMtprotoState, *, identity: TelegramMtprotoIdentity | None = None) -> TelegramMtprotoStatusResult:
        return TelegramMtprotoStatusResult(state=state, identity=identity if state == "ready" else None, message=_MESSAGES[state])


# Module-level singleton -- same convention as postgres_execution_service /
# wordpress_execution_service (one shared instance imported by main.py).
telegram_mtproto_connection = TelegramMtprotoConnection()
