import asyncio
import threading

# Sentinel item pushed to every subscriber queue when the underlying PTY
# process has exited. It is a plain object (not None) so it can never be
# confused with a legitimate empty/falsy output chunk.
EXITED = object()


class TerminalOutputStream:
    """Thread-safe pub/sub broker relaying PTY output to WebSocket subscribers.

    publish()/mark_exited() are called from a PTY drain thread, which owns
    no event loop. subscribe()/unsubscribe() are called from the asyncio
    event loop that owns a WebSocket connection. loop.call_soon_threadsafe
    is the only safe way to hand a chunk from the drain thread to that
    loop's queue.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, "asyncio.Queue[object]"]]] = {}

    def subscribe(self, session_id: str) -> "asyncio.Queue[object]":
        loop = asyncio.get_running_loop()
        queue: "asyncio.Queue[object]" = asyncio.Queue()
        with self._lock:
            self._subscribers.setdefault(session_id, []).append((loop, queue))
        return queue

    def unsubscribe(self, session_id: str, queue: "asyncio.Queue[object]") -> None:
        with self._lock:
            subscribers = self._subscribers.get(session_id)
            if not subscribers:
                return
            remaining = [(loop, existing) for loop, existing in subscribers if existing is not queue]
            if remaining:
                self._subscribers[session_id] = remaining
            else:
                del self._subscribers[session_id]

    def subscriber_count(self, session_id: str) -> int:
        """Number of live subscribers for a session; used to assert no leaks after cleanup."""
        with self._lock:
            return len(self._subscribers.get(session_id, ()))

    def publish(self, session_id: str, chunk: bytes) -> None:
        self._dispatch(session_id, chunk)

    def mark_exited(self, session_id: str) -> None:
        self._dispatch(session_id, EXITED)

    def _dispatch(self, session_id: str, item: object) -> None:
        with self._lock:
            subscribers = list(self._subscribers.get(session_id, ()))
        for loop, queue in subscribers:
            loop.call_soon_threadsafe(queue.put_nowait, item)


terminal_output_stream = TerminalOutputStream()
