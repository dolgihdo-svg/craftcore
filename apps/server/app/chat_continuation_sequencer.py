import asyncio
from uuid import UUID


class ChatContinuationSequencer:
    """Per-chat FIFO ordering for Codex continuation execution.

    Execution Continuity Foundation Phase 2 (docs/decisions/
    execution-continuity-foundation-adr.md), FIFO ordering per the
    accepted Phase 2 Discovery continuation ("FIFO ordering of rapid
    messages"): a plain per-chat asyncio.Lock only orders waiters by the
    moment they call acquire() inside the background task, which does not
    reliably match the order their Chat Run rows were actually created in
    -- several unrelated awaits (mark_chat_run_running, EventBus publish,
    attachment resolution) sit between chat()'s create_chat_run() and a
    background task's first await. This registry fixes the order at the
    one point it is actually known: synchronously, inside POST /api/chat,
    immediately after create_chat_run() succeeds -- before any of that
    intervening async work exists at all.

    register() is a plain dict operation with no `await` in it, so
    calling it from the request path never delays the 202 response. It
    returns the Event the caller's own run must wait for (the
    immediately-preceding registration for this chat_id, or None if this
    is the first) and a fresh Event representing this run's own eventual
    terminal state. The background task later awaits the first Event
    (only if not None) before doing anything continuation-related, and
    calls release() in a `finally` once its own Codex-specific section
    concludes -- on success, failure, or cancellation alike -- which both
    unblocks the next waiter and keeps this registry's own memory bounded.

    In-process only, mirrors ChatRunTaskRegistry's shape: no persistence,
    reset on every backend restart. A chat_id with no run currently
    in flight has no entry in `_tails` at all, so a stuck entry can never
    outlive the process that created it -- a restart cannot leave any
    chat permanently blocked (see chat_run_task_registry.py for the same
    property applied to a different in-process registry).
    """

    def __init__(self) -> None:
        self._tails: dict[UUID, asyncio.Event] = {}

    def register(self, chat_id: UUID) -> tuple[asyncio.Event | None, asyncio.Event]:
        """Register a new run for `chat_id`, in call order.

        Returns (wait_for, my_event): `wait_for` is the Event the
        immediately-preceding registered run for this chat will set once
        it reaches a terminal state (None if there is no such run right
        now); `my_event` is this run's own Event, which the caller must
        eventually pass to release().
        """
        wait_for = self._tails.get(chat_id)
        my_event = asyncio.Event()
        self._tails[chat_id] = my_event
        return wait_for, my_event

    def release(self, chat_id: UUID, my_event: asyncio.Event) -> None:
        """Mark `my_event` (from a prior register() call) terminal.

        Always safe to call, including after a scheduling failure that
        never actually started a background task -- unblocks any run
        already waiting on `my_event` and, only if no later run has
        registered for this chat_id since, removes the now-unreferenced
        entry so this registry never grows with dead chats.
        """
        my_event.set()
        if self._tails.get(chat_id) is my_event:
            del self._tails[chat_id]
