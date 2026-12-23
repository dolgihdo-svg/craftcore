import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import uuid4

from .pty_process import (
    ProcessGroupSnapshot,
    PtyProcessHandle,
    TerminationResult,
    boot_ticks_now,
    is_process_alive,
    resize_pty_process,
    snapshot_process_group,
    start_pty_process,
    terminate_pty_process,
)


@dataclass
class RegisteredTerminalProcess:
    handle: PtyProcessHandle
    generation: str
    callback_token: str
    launcher_start_time_ticks: int
    pgid: int
    sid: int
    exit_boundary_ticks: int | None = None
    exit_observed: threading.Event = field(default_factory=threading.Event)
    callback_ready: threading.Event = field(default_factory=threading.Event)
    callback_aborted: threading.Event = field(default_factory=threading.Event)


class TerminalProcessRegistry:
    """Owns the in-memory mapping from terminal session id to its PTY process handle."""

    def __init__(self) -> None:
        self._handles: dict[str, RegisteredTerminalProcess] = {}
        self._lock = threading.RLock()

    def start(
        self,
        session_id: str,
        *,
        command: list[str],
        cwd: str,
        on_output: Callable[[bytes], None] | None = None,
        on_exit: Callable[[str, str, int], None] | None = None,
        defer_callback: bool = False,
        env: dict[str, str] | None = None,
    ) -> RegisteredTerminalProcess:
        with self._lock:
            if session_id in self._handles:
                raise RuntimeError(f"Process already started for session: {session_id}")
        handle = start_pty_process(command, cwd, on_output=on_output, env=env)
        registered = RegisteredTerminalProcess(
            handle=handle,
            generation=str(uuid4()),
            callback_token=str(uuid4()),
            launcher_start_time_ticks=handle.launcher_start_time_ticks,
            pgid=handle.pgid,
            sid=handle.sid,
        )
        callback_thread = None
        try:
            if on_exit is not None:
                callback_thread = threading.Thread(
                    target=_wait_and_notify_exit,
                    args=(registered, on_exit),
                    daemon=True,
                )
                callback_thread.start()
            with self._lock:
                if session_id in self._handles:
                    raise RuntimeError(f"Process already started for session: {session_id}")
                self._handles[session_id] = registered
            if not defer_callback:
                registered.callback_ready.set()
        except BaseException:
            registered.callback_aborted.set()
            registered.callback_ready.set()
            with self._lock:
                if self._handles.get(session_id) is registered:
                    self._handles.pop(session_id, None)
            terminate_pty_process(
                handle,
                launcher_start_time_ticks=handle.launcher_start_time_ticks,
                pgid=handle.pgid,
                sid=handle.sid,
            )
            if callback_thread is not None and callback_thread.ident is not None:
                callback_thread.join(timeout=0.5)
            raise
        return registered

    def activate(self, session_id: str, generation: str) -> None:
        self._matching(session_id, generation).callback_ready.set()

    def rollback(self, session_id: str, generation: str) -> TerminationResult:
        registered = self._matching(session_id, generation)
        registered.callback_aborted.set()
        registered.callback_ready.set()
        try:
            return self.terminate(session_id, generation)
        finally:
            self.remove(session_id, generation)

    def is_alive(self, session_id: str) -> bool:
        try:
            registered = self._get_registered(session_id)
        except KeyError:
            return False
        return is_process_alive(registered.handle)

    def _get_handle(self, session_id: str) -> PtyProcessHandle:
        """Compatibility accessor for existing manager/tests; ownership stays registry-local."""
        return self._get_registered(session_id).handle

    def write(self, session_id: str, data: bytes) -> None:
        os.write(self._get_registered(session_id).handle.master_fd, data)

    def resize(self, session_id: str, *, rows: int, cols: int) -> None:
        resize_pty_process(self._get_registered(session_id).handle, rows=rows, cols=cols)

    def snapshot(self, session_id: str, generation: str) -> ProcessGroupSnapshot:
        registered = self._matching(session_id, generation)
        return snapshot_process_group(
            launcher_pid=registered.handle.pid,
            launcher_start_time_ticks=registered.launcher_start_time_ticks,
            pgid=registered.pgid,
            sid=registered.sid,
        )

    def terminate(
        self,
        session_id: str,
        generation: str | None = None,
        *,
        ownership_upper_bound_ticks: int | None = None,
        timeout_seconds: float | None = None,
    ) -> TerminationResult:
        registered = self._get_registered(session_id) if generation is None else self._matching(session_id, generation)
        if ownership_upper_bound_ticks is None and not is_process_alive(registered.handle):
            registered.exit_observed.wait(timeout=0.5)
            ownership_upper_bound_ticks = registered.exit_boundary_ticks
        return terminate_pty_process(
            registered.handle,
            launcher_start_time_ticks=registered.launcher_start_time_ticks,
            pgid=registered.pgid,
            sid=registered.sid,
            ownership_upper_bound_ticks=ownership_upper_bound_ticks,
            timeout_seconds=timeout_seconds,
        )

    def get(self, session_id: str) -> RegisteredTerminalProcess:
        return self._get_registered(session_id)

    def remove(self, session_id: str, generation: str) -> None:
        with self._lock:
            current = self._handles.get(session_id)
            if current is not None and current.generation == generation:
                self._handles.pop(session_id, None)

    def _get_registered(self, session_id: str) -> RegisteredTerminalProcess:
        with self._lock:
            registered = self._handles.get(session_id)
        if registered is None:
            raise KeyError(f"No process registered for session: {session_id}")
        return registered

    def _matching(self, session_id: str, generation: str) -> RegisteredTerminalProcess:
        registered = self._get_registered(session_id)
        if registered.generation != generation:
            raise RuntimeError("stale_generation")
        return registered


def _wait_and_notify_exit(
    registered: RegisteredTerminalProcess,
    on_exit: Callable[[str, str, int], None],
) -> None:
    registered.callback_ready.wait()
    if registered.callback_aborted.is_set():
        return
    handle = registered.handle
    os.waitid(os.P_PIDFD, handle.launcher_pidfd, os.WEXITED | os.WNOWAIT)
    with handle._ownership_lock:
        exit_boundary = boot_ticks_now()
        registered.exit_boundary_ticks = exit_boundary
        registered.exit_observed.set()
        handle.process.wait()
    # Give ordinary buffered output a short chance to drain first, but never
    # wait unboundedly here: a surviving same-group child inherits the PTY and
    # can keep the master readable after launcher exit. The exact callback
    # must reach the shared completion funnel so that child can be cleaned.
    handle._drain_thread.join(timeout=0.1)
    try:
        on_exit(registered.generation, registered.callback_token, exit_boundary)
    except Exception:
        # A broken exit subscriber must not raise out of this daemon thread.
        pass
