"""Chat Console stream core (docs/decisions/chat-console-unified-governed-
execution-adr.md SS9.3, SS10, SS19).

A bounded, in-memory, per-Chat-Run replay buffer plus non-blocking fan-out of
the terminal bytes of the provider execution that is doing the Run's work.
It is a VIEW of that execution: it owns no process, no PTY and no Run
lifecycle. Publishing never blocks (the PTY drain thread must keep reading),
a slow observer is dropped instead of back-pressuring the provider, and
nothing in here can write to the provider.

This is deliberately NOT `terminal_output_stream.TerminalOutputStream` (no
replay, unbounded queues) and has no relation to `TerminalSession`.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field

logger = logging.getLogger("ai_platform.chat_console_stream")

# IMPLEMENTATION DETAIL limits (ADR SS29).
CONSOLE_REPLAY_MAX_BYTES = 512 * 1024
CONSOLE_SUBSCRIBER_QUEUE_MAX = 256
CONSOLE_MAX_OBSERVERS_PER_RUN = 8
CONSOLE_RETAINED_STREAMS_MAX = 16
CONSOLE_RETAINED_TTL_SECONDS = 3600.0

STATE_IDLE = "idle"
STATE_LIVE = "live"
STATE_PAUSED = "paused"
STATE_CLOSED = "closed"

_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]"  # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[PX^_][^\x1b]*\x1b\\"  # DCS/SOS/PM/APC
    r"|\x1b[@-Z\\-_]"  # 2-char escapes
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def strip_terminal_control(text: str) -> str:
    """Best-effort ANSI/control stripping for the bounded text tail that is
    persisted into the existing `stdout_tail` (ADR SS19). Presentation only."""
    cleaned = _ANSI_RE.sub("", text)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL_RE.sub("", cleaned)


def encode_chunk(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@dataclass
class ConsoleSubscription:
    """One passive observer. `queue` carries JSON-ready frames; an
    `overflow` frame means the observer was too slow and must reconnect."""

    stream: "ConsoleStream"
    loop: asyncio.AbstractEventLoop
    queue: "asyncio.Queue[dict]"
    initial_frames: list[dict]
    needs_redraw: bool = False
    overflowed: bool = False
    closed: bool = False

    def close(self) -> None:
        self.stream._remove_subscription(self)


class ConsoleStream:
    """Run-level console stream: one logical stream across the Run's
    sequential provider invocations (segments)."""

    def __init__(
        self,
        run_id: str,
        *,
        replay_max_bytes: int = CONSOLE_REPLAY_MAX_BYTES,
        queue_max: int = CONSOLE_SUBSCRIBER_QUEUE_MAX,
        max_observers: int = CONSOLE_MAX_OBSERVERS_PER_RUN,
    ) -> None:
        self.run_id = run_id
        self._replay_max_bytes = replay_max_bytes
        self._queue_max = queue_max
        self._max_observers = max_observers
        self._lock = threading.RLock()
        self._chunks: deque[tuple[int, bytes]] = deque()
        self._buffered_bytes = 0
        self._seq = 0
        self._truncated = False
        self._state = STATE_IDLE
        self._reason: str | None = None
        self._invocation = 0
        self._turn_kind: str | None = None
        self._subscriptions: list[ConsoleSubscription] = []
        self._redraw_callback = None
        self._closed_at: float | None = None
        self.dropped_observers = 0

    # -- publisher side (any thread; never blocks) -------------------------

    def begin_segment(self, turn_kind: str, *, redraw_callback=None) -> None:
        """A provider invocation of this Run starts feeding the stream."""
        with self._lock:
            if self._state == STATE_CLOSED:
                return
            self._invocation += 1
            self._turn_kind = turn_kind
            self._state = STATE_LIVE
            self._reason = None
            self._redraw_callback = redraw_callback
            invocation = self._invocation
            if invocation > 1:
                self._append_locked(
                    f"\r\n\x1b[2m-- provider invocation {invocation} ({turn_kind}) --\x1b[0m\r\n".encode()
                )
            self._broadcast_locked(self._state_frame_locked())

    def end_segment(self, reason: str) -> None:
        """The current invocation ended; the Run may continue (PEO pause,
        tool continuation, recovery) or end (`close`)."""
        with self._lock:
            if self._state != STATE_LIVE:
                return
            self._state = STATE_PAUSED
            self._reason = reason
            self._redraw_callback = None
            self._broadcast_locked(self._state_frame_locked())

    def close(self, reason: str) -> None:
        """The Run is terminal: no further segments. The bounded tail stays
        readable until the registry evicts it."""
        with self._lock:
            if self._state == STATE_CLOSED:
                return
            self._state = STATE_CLOSED
            self._reason = reason
            self._redraw_callback = None
            self._closed_at = time.monotonic()
            self._broadcast_locked(self._state_frame_locked())
            self._broadcast_locked({"type": "end", "reason": reason})

    def publish(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            if self._state != STATE_LIVE:
                return
            self._append_locked(chunk)

    def _append_locked(self, chunk: bytes) -> None:
        """Append to the replay buffer AND hand the frame to the current
        subscribers in ONE critical section. `subscribe()` takes its snapshot
        under the same lock, so every sequence number is delivered to a given
        observer exactly once: either inside its snapshot (it subscribed
        after this append) or through its queue (it subscribed before) --
        never both, never neither."""
        self._seq += 1
        seq = self._seq
        self._chunks.append((seq, chunk))
        self._buffered_bytes += len(chunk)
        while self._buffered_bytes > self._replay_max_bytes and len(self._chunks) > 1:
            _, evicted = self._chunks.popleft()
            self._buffered_bytes -= len(evicted)
            self._truncated = True
        if self._buffered_bytes > self._replay_max_bytes:
            # A single oversized chunk: keep only its tail.
            _, only = self._chunks.pop()
            keep = only[-self._replay_max_bytes :]
            self._chunks.append((seq, keep))
            self._buffered_bytes = len(keep)
            self._truncated = True
        self._broadcast_locked({"type": "output", "seq": seq, "data": encode_chunk(chunk)})

    # -- observer side -----------------------------------------------------

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> ConsoleSubscription | None:
        """Atomically snapshot + register. None = observer limit reached."""
        with self._lock:
            if len(self._subscriptions) >= self._max_observers:
                return None
            data = b"".join(chunk for _, chunk in self._chunks)
            frames: list[dict] = [self._state_frame_locked()]
            if data or self._truncated:
                frames.append(
                    {
                        "type": "snapshot",
                        "seq": self._seq,
                        "data": encode_chunk(data),
                        "truncated": self._truncated,
                    }
                )
            subscription = ConsoleSubscription(
                stream=self,
                loop=loop,
                queue=asyncio.Queue(maxsize=self._queue_max),
                initial_frames=frames,
                needs_redraw=self._truncated and self._state == STATE_LIVE,
            )
            if self._state != STATE_CLOSED:
                self._subscriptions.append(subscription)
            else:
                frames.append({"type": "end", "reason": self._reason})
            return subscription

    def _remove_subscription(self, subscription: ConsoleSubscription) -> None:
        with self._lock:
            subscription.closed = True
            if subscription in self._subscriptions:
                self._subscriptions.remove(subscription)

    def request_redraw(self) -> None:
        """Ask the provider TUI to repaint (SIGWINCH to the same size) so a
        truncated replay does not leave a garbled screen. Never input."""
        with self._lock:
            callback = self._redraw_callback if self._state == STATE_LIVE else None
        if callback is not None:
            try:
                callback()
            except Exception:
                logger.debug("console redraw callback failed run_id=%s", self.run_id, exc_info=True)

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    @property
    def observer_count(self) -> int:
        with self._lock:
            return len(self._subscriptions)

    @property
    def closed_at(self) -> float | None:
        with self._lock:
            return self._closed_at

    def tail_bytes(self) -> bytes:
        with self._lock:
            return b"".join(chunk for _, chunk in self._chunks)

    # -- internals ---------------------------------------------------------

    def _state_frame(self) -> dict:
        with self._lock:
            return self._state_frame_locked()

    def _state_frame_locked(self) -> dict:
        return {
            "type": "state",
            "state": self._state,
            "reason": self._reason,
            "invocation": self._invocation,
            "turn_kind": self._turn_kind,
        }

    def _broadcast_locked(self, frame: dict) -> None:
        """Caller holds `self._lock`. Only schedules a non-blocking callback on
        each observer's own loop (`call_soon_threadsafe`); nothing here waits
        on an observer, so the provider's PTY drain is never slowed."""
        for subscription in list(self._subscriptions):
            try:
                subscription.loop.call_soon_threadsafe(self._offer, subscription, frame)
            except RuntimeError:
                # The observer's loop is gone; drop it.
                self._remove_subscription(subscription)

    def _offer(self, subscription: ConsoleSubscription, frame: dict) -> None:
        # Runs on the observer's own loop.
        if subscription.closed or subscription.overflowed:
            return
        try:
            subscription.queue.put_nowait(frame)
        except asyncio.QueueFull:
            subscription.overflowed = True
            self.dropped_observers += 1
            # Drop the backlog, leave one terminal marker; the provider is
            # never slowed by this observer.
            while True:
                try:
                    subscription.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            subscription.queue.put_nowait({"type": "overflow"})
            self._remove_subscription(subscription)


@dataclass
class ChatConsoleRegistry:
    """Run id -> ConsoleStream, bounded. Live streams exist only while a
    native_console Run is executing; closed ones are kept (bounded count and
    age) as the ADR SS19 retained tail."""

    retained_max: int = CONSOLE_RETAINED_STREAMS_MAX
    retained_ttl_seconds: float = CONSOLE_RETAINED_TTL_SECONDS
    _streams: dict[str, ConsoleStream] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get_or_create(self, run_id: str) -> ConsoleStream:
        with self._lock:
            self._evict_locked()
            stream = self._streams.get(run_id)
            if stream is None:
                stream = ConsoleStream(run_id)
                self._streams[run_id] = stream
            return stream

    def get(self, run_id: str) -> ConsoleStream | None:
        with self._lock:
            self._evict_locked()
            return self._streams.get(run_id)

    def run_ids(self) -> list[str]:
        with self._lock:
            return list(self._streams)

    def discard(self, run_id: str) -> None:
        with self._lock:
            self._streams.pop(run_id, None)

    def _evict_locked(self) -> None:
        now = time.monotonic()
        closed = [
            (stream.closed_at or 0.0, run_id)
            for run_id, stream in self._streams.items()
            if stream.state == STATE_CLOSED
        ]
        for closed_at, run_id in closed:
            if now - closed_at > self.retained_ttl_seconds:
                self._streams.pop(run_id, None)
        closed = sorted(
            (stream.closed_at or 0.0, run_id)
            for run_id, stream in self._streams.items()
            if stream.state == STATE_CLOSED
        )
        while len(closed) > self.retained_max:
            _, run_id = closed.pop(0)
            self._streams.pop(run_id, None)


chat_console_registry = ChatConsoleRegistry()
