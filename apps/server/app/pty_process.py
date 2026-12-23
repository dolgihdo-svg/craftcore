import fcntl
import logging
import os
import pty
import select
import signal
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

DRAIN_CHUNK_SIZE = 4096
SIGTERM_WAIT_SECONDS = 3.0
SIGKILL_WAIT_SECONDS = 3.0
FINAL_POLL_SECONDS = 0.5
DRAIN_JOIN_SECONDS = 4.0
_CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
logger = logging.getLogger(__name__)

# Generic Runtime infrastructure default: applies to every adapter (the
# diagnostic script, Codex, and any future Mimo/Claude/Gemini/Aider Runtime
# adapter) — not tuned for any one agent. A freshly created pty.openpty()
# reports rows=0, cols=0 until a window size is explicitly set, which a real
# full-screen TUI (e.g. interactive Codex) interprets as zero columns and
# wraps its output after every character. 120x30 is a generous, ordinary
# terminal size that comfortably fits the Developer Panel's expanded view.
DEFAULT_PTY_ROWS = 30
DEFAULT_PTY_COLS = 120
_MAX_PTY_DIMENSION = 65535  # unsigned short max; struct.pack("H", ...) range


@dataclass
class PtyProcessHandle:
    pid: int
    master_fd: int
    process: subprocess.Popen
    _drain_thread: threading.Thread
    launcher_start_time_ticks: int
    pgid: int
    sid: int
    launcher_pidfd: int
    _closed: bool = False
    _ownership_lock: threading.RLock = field(default_factory=threading.RLock)


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_time_ticks: int
    pgid: int
    sid: int
    state: str
    rss_bytes: int
    cpu_ticks: int


@dataclass(frozen=True)
class ProcessGroupSnapshot:
    members: tuple[ProcessIdentity, ...]
    rss_bytes: int
    cpu_ticks_by_member: dict[tuple[int, int], int]
    zombie_count: int
    sampled_at: float
    partial: bool = False


@dataclass(frozen=True)
class TerminationResult:
    launcher_exit_code: int | None
    sigterm_sent: bool
    group_was_absent: bool
    sigkill_attempted: bool
    final_group_alive: bool | None
    cleanup_confirmed: bool
    error_category: str | None


class ProcessMeasurementError(RuntimeError):
    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


def start_pty_process(
    command: list[str],
    cwd: str,
    on_output: Callable[[bytes], None] | None = None,
    rows: int = DEFAULT_PTY_ROWS,
    cols: int = DEFAULT_PTY_COLS,
    env: dict[str, str] | None = None,
) -> PtyProcessHandle:
    """Spawn a command attached to a new pseudo-terminal; not wired to any session or API.

    `env`, when given, fully replaces the child environment -- the caller
    (a confined interactive Runtime launch) passes the sanitized allowlist
    environment built by `product_run_confinement` (ADR SS13.5). When None,
    the child inherits the parent environment (the diagnostic PTY path).
    """
    master_fd, slave_fd = pty.openpty()
    _set_pty_window_size(slave_fd, rows=rows, cols=cols)
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
            env=env,
        )
    except BaseException:
        os.close(master_fd)
        raise
    finally:
        os.close(slave_fd)

    launcher_pidfd = -1
    try:
        # Popen still owns an unreaped child here, so its numeric PID cannot be
        # reused while pidfd and /proc identity are captured.
        launcher_pidfd = os.pidfd_open(process.pid)
        identity = read_process_identity(process.pid)
        if identity.pgid != process.pid or identity.sid != process.pid:
            raise ProcessMeasurementError("stale_generation")
        drain_thread = threading.Thread(
            target=_drain_master_fd,
            args=(master_fd, on_output),
            daemon=True,
        )
        handle = PtyProcessHandle(
            pid=process.pid,
            master_fd=master_fd,
            process=process,
            _drain_thread=drain_thread,
            launcher_start_time_ticks=identity.start_time_ticks,
            pgid=identity.pgid,
            sid=identity.sid,
            launcher_pidfd=launcher_pidfd,
        )
        # Construct the complete ownership handle before starting another
        # independently scheduled owner of the PTY descriptor.  A handle
        # construction failure therefore cannot strand a drain thread.
        drain_thread.start()
    except BaseException:
        _rollback_unregistered_process(process, master_fd, launcher_pidfd)
        raise
    return handle


def is_process_alive(handle: PtyProcessHandle) -> bool:
    if handle._closed or handle.launcher_pidfd < 0:
        return False
    try:
        poller = select.poll()
        poller.register(handle.launcher_pidfd, select.POLLIN | select.POLLHUP | select.POLLERR)
        return not poller.poll(0)
    except OSError:
        return False


def boot_ticks_now() -> int:
    return int(time.clock_gettime(time.CLOCK_BOOTTIME) * _CLOCK_TICKS)


def read_process_identity(pid: int) -> ProcessIdentity:
    try:
        _state, pgid, sid, _cpu_ticks, start_time_ticks = _read_process_stat_fields(pid)
        statm_text = _read_bounded_text(f"/proc/{pid}/statm", 512)
        state, confirmed_pgid, confirmed_sid, cpu_ticks, confirmed_start = (
            _read_process_stat_fields(pid)
        )
    except (FileNotFoundError, ProcessLookupError) as exc:
        raise ProcessMeasurementError("process_disappeared") from exc
    except (PermissionError, OSError, ValueError) as exc:
        raise ProcessMeasurementError("proc_unreadable") from exc
    try:
        resident_pages = int(statm_text.split()[1])
    except (IndexError, ValueError) as exc:
        raise ProcessMeasurementError("proc_malformed") from exc
    if (
        confirmed_start != start_time_ticks
        or confirmed_pgid != pgid
        or confirmed_sid != sid
    ):
        raise ProcessMeasurementError("stale_generation")
    return ProcessIdentity(
        pid=pid,
        start_time_ticks=start_time_ticks,
        pgid=pgid,
        sid=sid,
        state=state,
        rss_bytes=max(0, resident_pages) * _PAGE_SIZE,
        cpu_ticks=cpu_ticks,
    )


def _read_process_stat_fields(pid: int) -> tuple[str, int, int, int, int]:
    try:
        stat_text = _read_bounded_text(f"/proc/{pid}/stat", 8192)
    except (FileNotFoundError, ProcessLookupError) as exc:
        raise ProcessMeasurementError("process_disappeared") from exc
    except (PermissionError, OSError, ValueError) as exc:
        raise ProcessMeasurementError("proc_unreadable") from exc
    try:
        fields = stat_text.rsplit(")", 1)[1].strip().split()
        return fields[0], int(fields[2]), int(fields[3]), max(0, int(fields[11]) + int(fields[12])), int(fields[19])
    except (IndexError, ValueError) as exc:
        raise ProcessMeasurementError("proc_malformed") from exc


def snapshot_process_group(
    *,
    launcher_pid: int,
    launcher_start_time_ticks: int,
    pgid: int,
    sid: int,
) -> ProcessGroupSnapshot:
    if not os.path.exists(f"/proc/{launcher_pid}"):
        raise ProcessMeasurementError("process_disappeared")
    launcher = read_process_identity(launcher_pid)
    if (
        launcher.start_time_ticks != launcher_start_time_ticks
        or launcher.pgid != pgid
        or launcher.sid != sid
    ):
        raise ProcessMeasurementError("stale_generation")
    members, partial, zombies = _enumerate_group_members(pgid=pgid, sid=sid)
    live = tuple(member for member in members if member.state != "Z")
    return ProcessGroupSnapshot(
        members=live,
        rss_bytes=sum(member.rss_bytes for member in live),
        cpu_ticks_by_member={(member.pid, member.start_time_ticks): member.cpu_ticks for member in live},
        zombie_count=zombies,
        sampled_at=time.monotonic(),
        partial=partial,
    )


def resize_pty_process(handle: PtyProcessHandle, *, rows: int, cols: int) -> None:
    """Update an already-running PTY's window size to match the frontend's
    actual rendered terminal viewport.

    This is the missing half of the fixed-size-at-spawn behavior above:
    without it, the pty keeps reporting whatever size it was given at
    start_pty_process() time forever, regardless of how large or small the
    browser's terminal viewport actually is. A full-screen TUI queries this
    size once at startup and again only on SIGWINCH, and lays out
    bottom-anchored chrome (input prompt, status/help line) assuming it is
    correct — a stale, larger-than-actual size means that chrome is drawn
    beyond what the frontend's terminal emulator actually renders.

    TIOCSWINSZ alone is not enough here. Normally, if a size change is
    issued on a pty whose slave is a process's controlling terminal, the
    kernel auto-delivers SIGWINCH to that terminal's foreground process
    group. But start_pty_process() spawns the child with
    start_new_session=True (a bare setsid()) and hands it the slave fd via
    dup2 from an fd the *parent* already opened — the child never calls
    open() on the pty device itself and never issues TIOCSCTTY, so it never
    actually acquires this pty as its controlling terminal. Verified
    directly: issuing TIOCSWINSZ alone produced no signal at all. The
    explicit os.killpg(..., SIGWINCH) below is therefore required, not
    optional. Destructive SIGTERM/SIGKILL delivery uses the identity-verified
    pidfd path below; this numeric group signal is limited to SIGWINCH.
    """
    _set_pty_window_size(handle.master_fd, rows=rows, cols=cols)
    pgid = _get_pgid(handle.pid)
    if pgid is not None:
        _signal_process_group(pgid, signal.SIGWINCH)


def terminate_pty_process(
    handle: PtyProcessHandle,
    *,
    launcher_start_time_ticks: int | None = None,
    pgid: int | None = None,
    sid: int | None = None,
    ownership_upper_bound_ticks: int | None = None,
    timeout_seconds: float | None = None,
) -> TerminationResult:
    """Bounded identity-safe cleanup for the captured original process group."""
    with handle._ownership_lock:
        return _terminate_pty_process_locked(
            handle,
            launcher_start_time_ticks=launcher_start_time_ticks,
            pgid=pgid,
            sid=sid,
            ownership_upper_bound_ticks=ownership_upper_bound_ticks,
            timeout_seconds=timeout_seconds,
        )


def _terminate_pty_process_locked(
    handle: PtyProcessHandle,
    *,
    launcher_start_time_ticks: int | None,
    pgid: int | None,
    sid: int | None,
    ownership_upper_bound_ticks: int | None,
    timeout_seconds: float | None,
) -> TerminationResult:
    process = handle.process
    launcher_start = launcher_start_time_ticks
    if launcher_start is None or pgid is None or sid is None:
        try:
            identity = read_process_identity(handle.pid)
        except ProcessMeasurementError:
            identity = None
        if identity is not None:
            launcher_start = identity.start_time_ticks
            pgid = identity.pgid
            sid = identity.sid
    if launcher_start is None or pgid is None or sid is None:
        _finish_handle(handle, DRAIN_JOIN_SECONDS if timeout_seconds is None else timeout_seconds + 1)
        return TerminationResult(process.returncode, False, False, False, None, False, "liveness_unknown")

    # Natural-exit cleanup supplies the strict callback boundary. Other
    # completion sources may derive a current upper bound only while the exact
    # launcher identity is still present; a vanished launcher plus numeric
    # PGID/SID is never ownership evidence.
    if ownership_upper_bound_ticks is None:
        try:
            launcher = read_process_identity(handle.pid)
        except ProcessMeasurementError:
            try:
                remaining, partial, _ = _enumerate_group_members(pgid=pgid, sid=sid)
            except ProcessMeasurementError:
                remaining, partial = [], True
            _finish_handle(handle, DRAIN_JOIN_SECONDS)
            if not remaining and not partial:
                return TerminationResult(process.returncode, False, True, False, False, True, None)
            return TerminationResult(process.returncode, False, False, False, None, False, "liveness_unknown")
        if launcher.start_time_ticks != launcher_start or launcher.pgid != pgid or launcher.sid != sid:
            _finish_handle(handle, DRAIN_JOIN_SECONDS)
            return TerminationResult(process.returncode, False, False, False, None, False, "stale_generation")
        upper = boot_ticks_now() + 1
    else:
        upper = ownership_upper_bound_ticks
    members, classification = _owned_members_for_signal(
        pgid=pgid, sid=sid, launcher_start=launcher_start, upper_bound=upper
    )
    if not members and classification == "unknown":
        _finish_handle(handle, DRAIN_JOIN_SECONDS)
        return TerminationResult(process.returncode, False, False, False, None, False, "liveness_unknown")
    if not members:
        _finish_handle(handle, DRAIN_JOIN_SECONDS)
        return TerminationResult(process.returncode, False, True, False, False, True, None)

    sent, signal_error = _signal_identities(members, signal.SIGTERM)
    if signal_error is not None and not sent:
        alive, _ = _owned_group_liveness(
            pgid=pgid, sid=sid, launcher_start=launcher_start, upper_bound=upper
        )
        error_category = _delivery_error_with_liveness(signal_error, alive)
        _finish_handle(handle, DRAIN_JOIN_SECONDS)
        return TerminationResult(
            process.returncode,
            sent,
            not sent and alive is False,
            False,
            alive,
            alive is False,
            error_category,
        )
    term_wait = timeout_seconds if timeout_seconds is not None else SIGTERM_WAIT_SECONDS
    alive, error = _wait_for_owned_group(
        pgid=pgid, sid=sid, launcher_start=launcher_start, upper_bound=upper, timeout=term_wait
    )
    sigkill_attempted = False
    error_category = signal_error or error
    if alive is True:
        sigkill_attempted = True
        kill_members, classification = _owned_members_for_signal(
            pgid=pgid, sid=sid, launcher_start=launcher_start, upper_bound=upper
        )
        if classification == "unknown":
            alive = None
            error_category = "liveness_unknown"
        else:
            kill_sent, kill_error = _signal_identities(kill_members, signal.SIGKILL)
            if kill_error is not None and not kill_sent:
                alive, _ = _owned_group_liveness(
                    pgid=pgid, sid=sid, launcher_start=launcher_start, upper_bound=upper
                )
                error_category = _delivery_error_with_liveness(kill_error, alive)
            else:
                alive, error = _wait_for_owned_group(
                    pgid=pgid,
                    sid=sid,
                    launcher_start=launcher_start,
                    upper_bound=upper,
                    timeout=SIGKILL_WAIT_SECONDS,
                )
                if alive is None:
                    error_category = "liveness_unknown"
                elif kill_error is not None:
                    error_category = kill_error
                else:
                    error_category = error or ("kill_wait_timeout" if alive else None) or error_category

    if alive is not None:
        final_deadline = time.monotonic() + FINAL_POLL_SECONDS
        while alive and time.monotonic() < final_deadline:
            time.sleep(0.05)
            alive, error = _owned_group_liveness(
                pgid=pgid, sid=sid, launcher_start=launcher_start, upper_bound=upper
            )
        if alive is None:
            error_category = "liveness_unknown"
        elif alive:
            error_category = error_category or "final_poll_timeout"
    _finish_handle(handle, DRAIN_JOIN_SECONDS)
    if handle._drain_thread.is_alive() and error_category is None:
        error_category = "drain_timeout"
    return TerminationResult(
        launcher_exit_code=process.returncode,
        sigterm_sent=sent,
        group_was_absent=not sent and alive is False,
        sigkill_attempted=sigkill_attempted,
        final_group_alive=alive,
        cleanup_confirmed=alive is False,
        error_category=error_category if alive is not False or error_category == "drain_timeout" else error_category,
    )


def _delivery_error_with_liveness(error: str, alive: bool | None) -> str:
    if alive is None:
        return "liveness_unknown"
    return error


def _enumerate_group_members(*, pgid: int, sid: int) -> tuple[list[ProcessIdentity], bool, int]:
    members: list[ProcessIdentity] = []
    partial = False
    zombies = 0
    try:
        entries = os.listdir("/proc")
    except OSError as exc:
        raise ProcessMeasurementError("proc_unreadable") from exc
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            pid = int(entry)
            identity = read_process_identity(pid)
        except ProcessMeasurementError as exc:
            if exc.category != "process_disappeared":
                partial = True
            continue
        if identity.pgid != pgid or identity.sid != sid:
            continue
        if identity.state == "Z":
            zombies += 1
        members.append(identity)
    return members, partial, zombies


def _owned_members_for_signal(
    *, pgid: int, sid: int, launcher_start: int, upper_bound: int
) -> tuple[list[ProcessIdentity], str]:
    try:
        members, partial, _ = _enumerate_group_members(pgid=pgid, sid=sid)
    except ProcessMeasurementError:
        return [], "unknown"
    owned: list[ProcessIdentity] = []
    foreign_seen = False
    ambiguous_seen = partial
    for member in members:
        if member.state == "Z":
            continue
        if member.start_time_ticks < launcher_start:
            continue
        if member.start_time_ticks == upper_bound:
            ambiguous_seen = True
            continue
        if member.start_time_ticks > upper_bound:
            foreign_seen = True
            continue
        owned.append(member)
    if owned:
        return owned, "owned_unknown" if ambiguous_seen else "owned"
    if ambiguous_seen:
        return [], "unknown"
    return [], "foreign" if foreign_seen else "absent"


def _signal_identities(members: list[ProcessIdentity], sig: signal.Signals) -> tuple[bool, str | None]:
    sent = False
    aggregate_error: str | None = None
    for member in members:
        pidfd = -1
        try:
            pidfd = os.pidfd_open(member.pid)
            current = read_process_identity(member.pid)
            if (
                current.start_time_ticks != member.start_time_ticks
                or current.pgid != member.pgid
                or current.sid != member.sid
                or current.state == "Z"
            ):
                aggregate_error = _merge_signal_error(aggregate_error, "stale_generation")
                continue
            try:
                signal.pidfd_send_signal(pidfd, sig)
                sent = True
            except ProcessLookupError:
                continue
            except PermissionError:
                aggregate_error = _merge_signal_error(aggregate_error, "signal_permission")
        except ProcessMeasurementError as exc:
            if exc.category == "process_disappeared":
                continue
            error = "stale_generation" if exc.category == "stale_generation" else "liveness_unknown"
            aggregate_error = _merge_signal_error(aggregate_error, error)
        except PermissionError:
            aggregate_error = _merge_signal_error(aggregate_error, "signal_permission")
        except OSError:
            aggregate_error = _merge_signal_error(aggregate_error, "liveness_unknown")
        finally:
            if pidfd >= 0:
                _close_fd_quietly(pidfd)
    return sent, aggregate_error


def _merge_signal_error(current: str | None, candidate: str) -> str:
    priority = {
        "liveness_unknown": 1,
        "signal_permission": 2,
        "stale_generation": 3,
    }
    if current is None or priority[candidate] > priority[current]:
        return candidate
    return current


def _owned_group_liveness(
    *, pgid: int, sid: int, launcher_start: int, upper_bound: int
) -> tuple[bool | None, str | None]:
    members, classification = _owned_members_for_signal(
        pgid=pgid, sid=sid, launcher_start=launcher_start, upper_bound=upper_bound
    )
    if not members and classification == "unknown":
        return None, "liveness_unknown"
    return bool(members), "liveness_unknown" if classification == "owned_unknown" else None


def _wait_for_owned_group(
    *, pgid: int, sid: int, launcher_start: int, upper_bound: int, timeout: float
) -> tuple[bool | None, str | None]:
    deadline = time.monotonic() + timeout
    while True:
        alive, error = _owned_group_liveness(
            pgid=pgid, sid=sid, launcher_start=launcher_start, upper_bound=upper_bound
        )
        if alive is not True or time.monotonic() >= deadline:
            return alive, error
        time.sleep(0.05)


def _finish_handle(handle: PtyProcessHandle, timeout: float) -> None:
    handle._drain_thread.join(timeout=timeout)
    handle.process.poll()
    if not handle._closed:
        _close_fd_quietly(handle.master_fd)
        _close_fd_quietly(handle.launcher_pidfd)
        handle._closed = True


def _rollback_unregistered_process(
    process: subprocess.Popen, master_fd: int, launcher_pidfd: int
) -> None:
    """Boundedly roll back the exact unreaped launch generation.

    The unreaped ``Popen`` child pins its numeric PID, and ``start_new_session``
    guarantees that this PID is also the new PGID/SID.  That makes a `/proc`
    scan anchored to ``(pid, pid)`` safe during this pre-registration window:
    the numeric ownership unit cannot have been reused while the exact child is
    still unreaped.  Destructive delivery is still performed only through
    revalidated pidfds; there is no numeric group-signal fallback.
    """
    try:
        # Do not call poll()/wait() before group cleanup: keeping the exact
        # launcher unreaped pins its PID and therefore the launch PGID/SID.
        try:
            members, partial, _ = _enumerate_group_members(
                pgid=process.pid,
                sid=process.pid,
            )
        except ProcessMeasurementError:
            members, partial = [], True
        live = [member for member in members if member.state != "Z"]
        # A separately unreadable `/proc` entry must not erase already proven
        # members of this exact, still-pinned launch group.
        if live:
            _signal_identities(live, signal.SIGTERM)
        try:
            if launcher_pidfd >= 0:
                signal.pidfd_send_signal(launcher_pidfd, signal.SIGTERM)
            else:
                # The exact unreaped Popen child pins this PID against reuse,
                # so Popen's single-process operation is safe here.
                process.terminate()
        except (OSError, PermissionError, ProcessLookupError):
            pass

        deadline = time.monotonic() + 0.25
        remaining: list[ProcessIdentity] = live
        remaining_partial = partial
        while time.monotonic() < deadline:
            try:
                remaining, partial, _ = _enumerate_group_members(
                    pgid=process.pid,
                    sid=process.pid,
                )
            except ProcessMeasurementError:
                remaining, partial = [], True
            remaining_partial = partial
            remaining = [member for member in remaining if member.state != "Z"]
            if not remaining or partial:
                break
            time.sleep(0.01)
        if remaining:
            _signal_identities(remaining, signal.SIGKILL)
        try:
            if launcher_pidfd >= 0:
                signal.pidfd_send_signal(launcher_pidfd, signal.SIGKILL)
            else:
                process.kill()
        except (OSError, PermissionError, ProcessLookupError):
            pass
        # Observe exact launcher exit without reaping it.  Keeping the zombie
        # pins the numeric PID/PGID/SID while the final group passes discover
        # children forked between the last scan and signal delivery.
        exit_deadline = time.monotonic() + 0.25
        launcher_exited = _launcher_exit_observed_without_reap(process, launcher_pidfd)
        while not launcher_exited:
            if time.monotonic() >= exit_deadline:
                break
            time.sleep(0.01)
            launcher_exited = _launcher_exit_observed_without_reap(process, launcher_pidfd)

        cleanup_deadline = time.monotonic() + 0.25
        consecutive_empty = 0
        cleanup_confirmed = False
        while time.monotonic() < cleanup_deadline:
            try:
                final_members, final_partial, _ = _enumerate_group_members(
                    pgid=process.pid,
                    sid=process.pid,
                )
            except ProcessMeasurementError:
                final_members, final_partial = [], True
            final_live = [member for member in final_members if member.state != "Z"]
            remaining_partial = remaining_partial or final_partial
            if final_live:
                consecutive_empty = 0
                _signal_identities(final_live, signal.SIGKILL)
            elif final_partial:
                consecutive_empty = 0
            else:
                consecutive_empty += 1
                if consecutive_empty >= 2 and launcher_exited:
                    cleanup_confirmed = True
                    break
            if not launcher_exited:
                launcher_exited = _launcher_exit_observed_without_reap(process, launcher_pidfd)
            time.sleep(0.01)

        try:
            process.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            logger.error("Unregistered PTY launcher rollback incomplete pid=%s", process.pid)
        if remaining_partial or not cleanup_confirmed:
            logger.error("Unregistered PTY group rollback ownership incomplete pid=%s", process.pid)
    finally:
        _close_fd_quietly(master_fd)
        if launcher_pidfd >= 0:
            _close_fd_quietly(launcher_pidfd)


def _launcher_exit_observed_without_reap(
    process: subprocess.Popen, launcher_pidfd: int
) -> bool:
    try:
        if launcher_pidfd >= 0:
            poller = select.poll()
            poller.register(launcher_pidfd, select.POLLIN | select.POLLHUP | select.POLLERR)
            return bool(poller.poll(0))
        return os.waitid(
            os.P_PID,
            process.pid,
            os.WEXITED | os.WNOWAIT | os.WNOHANG,
        ) is not None
    except ChildProcessError:
        return True
    except OSError:
        return False


def _read_bounded_text(path: str, max_bytes: int) -> str:
    with open(path, "r", encoding="utf-8", errors="strict") as stream:
        value = stream.read(max_bytes + 1)
    if len(value) > max_bytes:
        raise ValueError("proc entry exceeds bound")
    return value


def _get_pgid(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except ProcessLookupError:
        return None


def _signal_process_group(pgid: int, sig: int) -> None:
    """Deliver the non-destructive SIGWINCH resize notification to the PTY group.

    start_new_session=True makes the spawned process both a new session
    leader and its own process group leader (pgid == pid). This is generic
    Runtime infrastructure, not agent-specific: it applies identically to
    the diagnostic script, Codex, Mimo, and any future adapter. A
    Destructive termination never uses this numeric helper: it requires the
    generation-safe `/proc` membership and pidfd path above.

    ProcessLookupError is swallowed: the group may already be gone by the
    time this is called.
    """
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _drain_master_fd(master_fd: int, on_output: Callable[[bytes], None] | None = None) -> None:
    # PTY reads raise EIO (not empty-read EOF) once the slave side has no
    # open references left, so OSError is the normal exit path here.
    while True:
        try:
            chunk = os.read(master_fd, DRAIN_CHUNK_SIZE)
        except OSError:
            return
        if not chunk:
            return
        if on_output is not None:
            try:
                on_output(chunk)
            except Exception:
                # A broken subscriber must not stop draining the PTY: an
                # undrained master_fd fills up and blocks the child process.
                pass


def _set_pty_window_size(fd: int, *, rows: int, cols: int) -> None:
    """Set the pty's reported window size via TIOCSWINSZ.

    Invalid rows/cols (not a positive int within unsigned-short range) fall
    back to the module defaults rather than raising, and a failure to apply
    the ioctl itself is swallowed: this must never block Runtime startup,
    only leave the pty at its prior (possibly 0x0) size.
    """
    safe_rows = _normalize_pty_dimension(rows, DEFAULT_PTY_ROWS)
    safe_cols = _normalize_pty_dimension(cols, DEFAULT_PTY_COLS)
    packed = struct.pack("HHHH", safe_rows, safe_cols, 0, 0)
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)
    except OSError:
        pass


def _normalize_pty_dimension(value: int, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    if value <= 0 or value > _MAX_PTY_DIMENSION:
        return default
    return value


def _close_fd_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass
