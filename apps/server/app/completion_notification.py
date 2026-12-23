"""Backend-owned Telegram completion notification dispatcher
(docs/decisions/run-completion-contract-adr.md SS14, SS15, SS17).

The notification is initiated by the BACKEND, not by the agent and not as a
Tool Invocation. Its durable intent (`completion_notification_state =
'pending'`) is committed by the Finalizer in the SAME transaction as the
success settlement; this module only drives the state machine

    pending -> initiating -> sent | failed | unknown      (initiating -> pending
                                                            only after a DEFINITE
                                                            non-delivery, bounded)

through guarded compare-and-set transitions on the Run row:

- `initiating` (attempts += 1) is durable BEFORE any external call, so a crash
  can never produce an unrecorded send (SS14.4);
- Telegram has no idempotency key: an ambiguous result is `unknown` and is
  NEVER resent, neither here nor by recovery (SS15.1, SS14.5);
- a retry happens only after the attempt was classified DEFINITELY not sent,
  at most `COMPLETION_NOTIFICATION_MAX_ATTEMPTS` times in total (SS14.5);
- a configuration error is never retried (-> `failed` at once).

The text is the backend constant `COMPLETION_NOTIFICATION_TEXT` (never built
from Run/Chat/agent data); the destination is the existing fixed operator
destination. Nothing here reads a role or governance data, creates a PEO,
widens the agent's trusted path or touches the Run's own state: the Run is
already settled and stays so whatever happens to the notification (SS9).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from .event_bus import default_event_bus
from .run_completion import (
    COMPLETION_NOTIFICATION_MAX_ATTEMPTS,
    COMPLETION_NOTIFICATION_TEXT,
    NOTIFICATION_DETAIL_NOT_CONFIGURED,
    NOTIFICATION_DETAIL_RETRIES_EXHAUSTED,
    NOTIFICATION_DETAIL_UNEXPECTED_ERROR,
    NOTIFICATION_FAILED,
    NOTIFICATION_PENDING,
    NOTIFICATION_SENT,
    NOTIFICATION_UNKNOWN,
)
from .telegram_bot_tool_execution import (
    TELEGRAM_AMBIGUOUS,
    TELEGRAM_DEFINITELY_NOT_SENT,
    TELEGRAM_DELIVERED,
    TelegramBotConfigurationError,
    TelegramSendClassification,
    resolve_telegram_destination,
    send_text_classified,
)

logger = logging.getLogger("uvicorn.error")

CHAT_RUN_SUBJECT_TYPE = "chat_run"
COMPLETION_NOTIFICATION_EVENT_PREFIX = "completion_notification_"
# Short pause between attempts inside one dispatch task (SS14.5).
DEFAULT_RETRY_PAUSE_SECONDS = 2.0

Sender = Callable[..., Awaitable[TelegramSendClassification]]

# Strong references to in-flight dispatch tasks (an untracked task must not be
# garbage-collected before it finishes). Deliberately NOT `chat_run_tasks`: a
# dispatch must never occupy a Run-scoped slot (Amendment 1 D10(1)).
_dispatch_tasks: set[asyncio.Task] = set()


def _publish_event(run_id: UUID, state: str, detail: str | None) -> None:
    """Best-effort EventBus mirror (SS14.6); the database is the source of
    truth, a failure here is contained."""
    try:
        default_event_bus.publish(
            subject_type=CHAT_RUN_SUBJECT_TYPE,
            subject_id=str(run_id),
            event_type=f"{COMPLETION_NOTIFICATION_EVENT_PREFIX}{state}",
            payload={"detail": detail},
        )
    except Exception:  # noqa: BLE001
        logger.warning("completion notification event failed run_id=%s state=%s", str(run_id), state)


async def dispatch_completion_notification(
    run_id: UUID,
    *,
    store,
    sender: Sender = send_text_classified,
    destination_resolver: Callable[[], str] = resolve_telegram_destination,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    retry_pause_seconds: float = DEFAULT_RETRY_PAUSE_SECONDS,
) -> str | None:
    """Drives one Run's completion notification to a notification-terminal
    state and returns it (`sent` / `failed` / `unknown`), or `None` when this
    caller did not own an initiation (another dispatcher owns it, the state is
    not `pending`, or the Run was never eligible). Safe to call concurrently
    and repeatedly: only the winner of the `pending -> initiating` CAS ever
    contacts Telegram (SS18.2)."""
    final_state: str | None = None
    while True:
        claimed = await store.claim_completion_notification_initiation(run_id=run_id)
        if claimed is None:
            return final_state
        attempts = claimed.completion_notification_attempts

        # From here the attempt is durably recorded as `initiating`: whatever
        # happens, the notification never goes back to `pending` unless the
        # attempt is DEFINITELY known not to have been sent.
        try:
            destination = destination_resolver()
        except TelegramBotConfigurationError:
            await store.record_completion_notification_result(
                run_id=run_id, state=NOTIFICATION_FAILED, detail=NOTIFICATION_DETAIL_NOT_CONFIGURED
            )
            _publish_event(run_id, NOTIFICATION_FAILED, NOTIFICATION_DETAIL_NOT_CONFIGURED)
            return NOTIFICATION_FAILED
        except Exception:  # noqa: BLE001 -- the resolver never reached Telegram
            await store.record_completion_notification_result(
                run_id=run_id, state=NOTIFICATION_FAILED, detail=NOTIFICATION_DETAIL_NOT_CONFIGURED
            )
            _publish_event(run_id, NOTIFICATION_FAILED, NOTIFICATION_DETAIL_NOT_CONFIGURED)
            return NOTIFICATION_FAILED

        try:
            outcome = await sender(text=COMPLETION_NOTIFICATION_TEXT, chat_id=destination)
        except asyncio.CancelledError:
            # The process is stopping mid-flight: leave `initiating` for the
            # startup pass, which turns it into `unknown` (SS15.3). Never
            # guess a state here.
            raise
        except Exception:  # noqa: BLE001 -- a sender failure AFTER initiation is ambiguous
            outcome = TelegramSendClassification(TELEGRAM_AMBIGUOUS, NOTIFICATION_DETAIL_UNEXPECTED_ERROR)

        if outcome.delivery == TELEGRAM_DELIVERED:
            state, detail = NOTIFICATION_SENT, None
        elif outcome.delivery == TELEGRAM_DEFINITELY_NOT_SENT:
            if outcome.retryable and attempts < COMPLETION_NOTIFICATION_MAX_ATTEMPTS:
                requeued = await store.record_completion_notification_result(
                    run_id=run_id, state=NOTIFICATION_PENDING, detail=outcome.detail
                )
                if requeued is None:
                    return final_state
                await sleep(retry_pause_seconds)
                continue
            state = NOTIFICATION_FAILED
            detail = (
                NOTIFICATION_DETAIL_RETRIES_EXHAUSTED
                if outcome.retryable
                else outcome.detail
            )
        else:
            state, detail = NOTIFICATION_UNKNOWN, outcome.detail

        await store.record_completion_notification_result(run_id=run_id, state=state, detail=detail)
        _publish_event(run_id, state, detail)
        return state


def schedule_completion_notification(run_id: UUID, *, store) -> None:
    """SS14.4: called ONLY after the Finalizer's settlement transaction
    committed with `pending`. Schedules the dispatch as an untracked,
    non-awaited task and returns at once, so the Run's tracked task, Cancel
    and Approve/Reject never wait on Telegram. A failure to schedule is
    contained and logged: the durable `pending` remains in the database and
    startup recovery picks it up (SS17 window 3)."""
    coroutine = dispatch_completion_notification(run_id, store=store)
    try:
        task = asyncio.get_running_loop().create_task(coroutine, name="completion-notification")
    except Exception as exc:  # noqa: BLE001
        coroutine.close()
        logger.warning(
            "completion notification could not be scheduled run_id=%s error_type=%s",
            str(run_id),
            type(exc).__name__,
        )
        return
    _dispatch_tasks.add(task)
    task.add_done_callback(_dispatch_tasks.discard)
    task.add_done_callback(_log_dispatch_failure)


def _log_dispatch_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("completion notification dispatch failed error_type=%s", type(exc).__name__)


async def recover_completion_notifications_after_backend_restart(*, store) -> None:
    """SS17 windows 3-5, run once at startup AFTER the generic Run sweep
    (settled Runs are already `completed`, the sweep never touches them):

    1. `initiating -> unknown` (`interrupted_by_restart`) -- WITHOUT a resend,
       even if the message never left: the cost of never duplicating (SS15.3);
    2. `pending -> dispatch` -- the durable intent is never lost.

    `unknown` is never retried. A failure is logged and never blocks startup.
    """
    try:
        for run_id in await store.mark_initiating_completion_notifications_unknown():
            _publish_event(run_id, NOTIFICATION_UNKNOWN, "interrupted_by_restart")
        for run in await store.list_completion_notification_runs(NOTIFICATION_PENDING):
            schedule_completion_notification(run.id, store=store)
    except Exception:  # noqa: BLE001 -- must never block startup
        logger.exception("completion notification recovery failed")
