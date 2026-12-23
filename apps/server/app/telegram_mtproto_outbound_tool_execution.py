"""Telegram MTProto Outbound Delivery Phase 1 (docs/decisions/
telegram-mtproto-outbound-delivery-phase1-adr.md): the thin, Tool
Invocation-reachable wrapper around telegram_mtproto_connection.py's
bounded lookup/declare-time/send methods -- mirrors the role
telegram_bot_tool_execution.py already has for telegram_bot's own
send_text/send_artifact (ADR SS5.5's stated precedent), including the same
module boundary: this file never touches a Telethon client object, a
Telethon exception type, or TELEGRAM_MTPROTO_API_ID/_API_HASH directly --
telegram_mtproto_connection.py remains the sole owner of all of that
(ADR SS2/SS5.3).

Distinct from telegram_mtproto_tool_execution.py, which wraps this
account's status/login endpoints for main.py's operator-facing API and is
explicitly never reachable from a Tool Invocation Action (see that
module's own docstring). Every function here IS reachable only from a Tool
Invocation Action (lookup_recipient/send_text/send_artifact,
tool_invocation_registry.py's `_register_defaults()`), never from main.py's
HTTP surface directly.

Returns plain ToolExecutionResult (+ narrow, local side-info dataclasses)
rather than tool_invocation_registry.ToolInvocationExecutionOutcome --
that type is defined in, and this module is imported by,
tool_invocation_registry.py, so building it there (not here) avoids a
circular import, the same boundary already established by
telegram_bot_tool_execution.py's run_telegram_send_text/
run_telegram_send_artifact returning plain ToolExecutionResult.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from .models import PendingExternalOperationFailureReason, ToolExecutionResult
from .telegram_mtproto_connection import (
    TelegramMtprotoNotReadyError,
    TelegramMtprotoSendOutcome,
    TelegramMtprotoTransportError,
    telegram_mtproto_connection,
)
from .tool_http_bounds import bounded_json as _bounded_json

MAX_OUTPUT_CHARS = 12_000

_NOT_READY_MESSAGE = "Telegram MTProto is not configured or not authenticated on the server."
_TRANSPORT_ERROR_MESSAGE = "Telegram MTProto tool execution failed."


class TelegramMtprotoRecipientNotFoundError(ValueError):
    """ADR SS5.6: raised by resolve_telegram_mtproto_destination when
    `recipient_user_id` is not a current private Telegram contact --
    caught by process_tool_invocation_batch's existing generic destination-
    resolution except Exception (tool_invocation_execution.py), which
    rejects the declaration before any PEO is created."""


@dataclass(frozen=True)
class TelegramMtprotoLookupExecutionResult:
    result: ToolExecutionResult
    # ADR SS5.6 same-batch chaining: set only on a "found_unique" lookup --
    # tool_invocation_registry.py's own executor copies this into
    # ToolInvocationExecutionOutcome.produced_recipient_user_id.
    found_unique_recipient_user_id: int | None = None


@dataclass(frozen=True)
class TelegramMtprotoSendExecutionResult:
    result: ToolExecutionResult
    failure_reason: PendingExternalOperationFailureReason | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _execution_result(
    action: Literal["lookup_recipient", "send_text", "send_artifact"],
    status: Literal["ok", "error"],
    stdout: str,
    stderr: str,
    truncated: bool,
    started_at: str,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id="telegram_mtproto",
        action=action,
        project_id="",
        workspace_id="",
        status=status,
        exit_code=None,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
        started_at=started_at,
        finished_at=_utc_now_iso(),
    )


async def resolve_telegram_mtproto_destination(recipient_user_id: int) -> str:
    """ADR SS5.6: declare-time live validation, called from
    tool_invocation_registry.py's resolve_destination_from_params for both
    send_text/send_artifact, before any PEO is created."""
    resolved = await telegram_mtproto_connection.resolve_recipient_for_declaration(recipient_user_id)
    if resolved is None:
        raise TelegramMtprotoRecipientNotFoundError(recipient_user_id)
    return resolved


async def run_telegram_mtproto_lookup_recipient(*, query: str) -> TelegramMtprotoLookupExecutionResult:
    started_at = _utc_now_iso()
    try:
        lookup_result = await telegram_mtproto_connection.lookup_recipient(query)
    except TelegramMtprotoNotReadyError:
        return TelegramMtprotoLookupExecutionResult(
            result=_execution_result("lookup_recipient", "error", "", _NOT_READY_MESSAGE, False, started_at)
        )
    except TelegramMtprotoTransportError:
        return TelegramMtprotoLookupExecutionResult(
            result=_execution_result("lookup_recipient", "error", "", _TRANSPORT_ERROR_MESSAGE, False, started_at)
        )

    payload = {
        "status": lookup_result.status,
        "candidates": [
            {
                "telegram_user_id": candidate.telegram_user_id,
                "display_name": candidate.display_name,
                "username": candidate.username,
            }
            for candidate in lookup_result.candidates
        ],
    }
    stdout, truncated = _bounded_json(payload, MAX_OUTPUT_CHARS)
    result = _execution_result("lookup_recipient", "ok", stdout, "", truncated, started_at)
    found_unique_recipient_user_id = (
        lookup_result.candidates[0].telegram_user_id if lookup_result.status == "found_unique" else None
    )
    return TelegramMtprotoLookupExecutionResult(
        result=result, found_unique_recipient_user_id=found_unique_recipient_user_id
    )


async def run_telegram_mtproto_send_text(*, recipient_user_id: int, text: str) -> TelegramMtprotoSendExecutionResult:
    """ADR SS5.8: execution-time entry point. `recipient_user_id` is
    already-immutable params (validated by tool_invocation_registry.py's
    caller) -- this function never re-resolves it, it only passes it
    through to the connection boundary's own mandatory live membership
    check."""
    started_at = _utc_now_iso()
    try:
        outcome = await telegram_mtproto_connection.send_text(recipient_user_id=recipient_user_id, text=text)
    except TelegramMtprotoNotReadyError:
        return TelegramMtprotoSendExecutionResult(
            result=_execution_result("send_text", "error", "", _NOT_READY_MESSAGE, False, started_at)
        )
    except TelegramMtprotoTransportError:
        return TelegramMtprotoSendExecutionResult(
            result=_execution_result("send_text", "error", "", _TRANSPORT_ERROR_MESSAGE, False, started_at)
        )
    return _send_execution_result("send_text", outcome, started_at)


async def run_telegram_mtproto_send_artifact(
    *, recipient_user_id: int, filename: str, mime_type: str, content: bytes
) -> TelegramMtprotoSendExecutionResult:
    """ADR SS5.10: always document transport (force_document=True, explicit
    mime_type, DocumentAttributeFilename) -- enforced inside
    telegram_mtproto_connection.send_document, not here."""
    started_at = _utc_now_iso()
    try:
        outcome = await telegram_mtproto_connection.send_document(
            recipient_user_id=recipient_user_id, filename=filename, mime_type=mime_type, content=content
        )
    except TelegramMtprotoNotReadyError:
        return TelegramMtprotoSendExecutionResult(
            result=_execution_result("send_artifact", "error", "", _NOT_READY_MESSAGE, False, started_at)
        )
    except TelegramMtprotoTransportError:
        return TelegramMtprotoSendExecutionResult(
            result=_execution_result("send_artifact", "error", "", _TRANSPORT_ERROR_MESSAGE, False, started_at)
        )
    return _send_execution_result("send_artifact", outcome, started_at)


def _send_execution_result(
    action: Literal["send_text", "send_artifact"], outcome: TelegramMtprotoSendOutcome, started_at: str
) -> TelegramMtprotoSendExecutionResult:
    if outcome.status == "recipient_unavailable":
        # ADR SS5.8.1: a controlled ToolExecutionResult(status="error"),
        # never a raised exception -- the same convention every existing
        # executor already follows -- plus the new tool-agnostic
        # failure_reason, validated by tool_invocation_execution.py's own
        # _execute_claimed_operation before it ever reaches the durable PEO.
        result = _execution_result(
            action,
            "error",
            "",
            "Recipient is not currently a private Telegram contact of the configured account.",
            False,
            started_at,
        )
        return TelegramMtprotoSendExecutionResult(result=result, failure_reason="recipient_unavailable")

    payload = {key: value for key, value in {"message_id": outcome.message_id, "date": outcome.sent_at}.items() if value is not None}
    stdout, truncated = _bounded_json(payload, MAX_OUTPUT_CHARS)
    result = _execution_result(action, "ok", stdout, "", truncated, started_at)
    return TelegramMtprotoSendExecutionResult(result=result)
