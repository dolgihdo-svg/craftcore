"""Run Admission Gate -- Amendment 2 Revision A of the Telegram Bot
Completion Notification Trusted Path ADR
(docs/decisions/telegram-bot-completion-notification-trusted-path-adr.md
section 23, D14-D21): makes D14's invariants executable and verifiable for
a *running* backend by refusing the creation of every new `chat_run`
while the authoritative state is anything other than a valid explicit
`open`.

This module owns exactly D16's one predicate and D17's state model. It
introduces no new core domain entity: the state is a Configuration value
(host-local, operator-owned, no secret) guarding the creation of an
Execution (`chat_runs`) -- AGENTS.md's Domain Model Rule, ADR section
23.3.

State model (D17, Revision A -- closes the D17/D21 BLOCKER of section
23.16): one operator-owned regular file, by default
`/etc/craftcore/run-admission-gate`. **Admission is OPEN if and only if
the file is, at the moment of the check, a valid explicit `open`. Every
other outcome -- absence, an empty file, an unrecognised token, extra
content, oversize content, a symlink, a directory, any non-regular file,
the wrong owner, any group/other permission bit, or a read/stat error --
is CLOSED.** There is no cache: every check reopens and re-reads the file
fresh (D17 "Startup and durability").

Both D16 checkpoints -- the authoritative `ChatStore.create_chat_run()`
check and the early `chat()` refusal in `main.py` -- call
`check_run_admission()` below and only that, so they can never observe
different state and can never drift out of sync. Neither checkpoint takes
the gate as a per-call optional argument: `check_run_admission()` always
delegates to the module-level `current_provider`, so no code path can
insert into `chat_runs` without the gate having been consulted (D16(1)).
Production leaves `current_provider` at its default,
`FileRunAdmissionGateProvider`, which reads the real host file. Tests
rebind `current_provider` to an injected fake so the test suite never
depends on `/etc/craftcore/run-admission-gate` (section 23.12);
`test_run_admission_gate.py` additionally exercises the real
`FileRunAdmissionGateProvider` class itself against a temporary
directory, never the production path.
"""

from __future__ import annotations

import errno
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# D17: the default authoritative state file -- outside the repository,
# every Workspace and the product root, inside the existing root-only
# `/etc/craftcore` tree (ADR section 23.2 G9).
DEFAULT_STATE_FILE_PATH = Path("/etc/craftcore/run-admission-gate")

# D17: "at most 64 bytes".
MAX_STATE_FILE_BYTES = 64

# D18: the exact refusal body (the existing `detail` dict convention,
# ADR section 23.2 G10). Shared by both checkpoints so the response is
# byte-for-byte identical regardless of which one refuses.
RUN_ADMISSION_CLOSED_ERROR = "run_admission_closed"
RUN_ADMISSION_CLOSED_REASON = "Run admission is currently closed."


@dataclass(frozen=True)
class RunAdmissionCheckResult:
    """One evaluation of the D17 predicate.

    `open` is the D16/D18 admission decision. `reason_class` is the
    logging class D17 requires -- "open" is never logged as a refusal;
    every CLOSED outcome is exactly one of "closed", "absent", "invalid",
    or "unreadable" -- never a path or file content.
    """

    open: bool
    reason_class: str


_OPEN_RESULT = RunAdmissionCheckResult(open=True, reason_class="open")


def _closed(reason_class: str) -> RunAdmissionCheckResult:
    return RunAdmissionCheckResult(open=False, reason_class=reason_class)


def evaluate_state_file(path: Path) -> RunAdmissionCheckResult:
    """D17's pure predicate, evaluated fresh on every call -- no cache,
    no state kept in memory as an authority.

    Opens the file without following a final-component symlink and makes
    every subsequent check (type, owner, mode, size, content) on that one
    already-opened descriptor, never on a separate path-based stat() --
    no check-then-read gap (D17 "Validity"). Every failure resolves to
    CLOSED; the only OPEN outcome is a valid explicit `open` (Revision A).
    """
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:  # pragma: no cover -- always available on Linux
        return _closed("unreadable")

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | nofollow)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            # A missing leaf file or a missing parent directory component
            # -- "not provisioned" (D17 table: "does not exist (ENOENT,
            # including a missing parent directory)").
            return _closed("absent")
        if exc.errno == errno.ELOOP:
            # The final path component is a symlink; O_NOFOLLOW rejected
            # it without ever following it -- an "invalid type" outcome
            # (D17 table row "symlink; directory; any non-regular file"),
            # not an access/IO problem.
            return _closed("invalid")
        # Any other open() failure (EACCES, EIO, ...): the state cannot
        # be established (D17 table: "unreadable; any read or stat error
        # other than ENOENT").
        return _closed("unreadable")

    try:
        try:
            metadata = os.fstat(fd)
        except OSError:
            return _closed("unreadable")

        if not stat.S_ISREG(metadata.st_mode):
            return _closed("invalid")
        if metadata.st_uid != os.geteuid():
            return _closed("invalid")
        if metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            return _closed("invalid")
        if metadata.st_size > MAX_STATE_FILE_BYTES:
            return _closed("invalid")

        try:
            raw = os.read(fd, MAX_STATE_FILE_BYTES + 1)
        except OSError:
            return _closed("unreadable")
    finally:
        os.close(fd)

    if len(raw) > MAX_STATE_FILE_BYTES:
        return _closed("invalid")

    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return _closed("invalid")

    # Content MUST be exactly the token `closed` or `open`, optionally
    # followed by ONE trailing newline -- nothing else (D17: "exactly the
    # token `closed` or `open` followed by at most one newline").
    if text in ("open", "open\n"):
        return _OPEN_RESULT
    if text in ("closed", "closed\n"):
        return _closed("closed")
    return _closed("invalid")


class RunAdmissionGateProvider(Protocol):
    """The injectable boundary D16/23.12 requires. Production leaves
    `current_provider` at the default `FileRunAdmissionGateProvider`;
    tests rebind it to a fake implementing this same one-method shape.
    """

    def check(self) -> RunAdmissionCheckResult: ...


class FileRunAdmissionGateProvider:
    """Production provider (D17, D19): evaluates `path` fresh on every
    `check()` call. Defaults to the real host state file; a provider
    bound to a temporary directory is how `test_run_admission_gate.py`
    exercises this exact class without ever touching the production path
    (section 23.12 MUST).
    """

    def __init__(self, path: Path = DEFAULT_STATE_FILE_PATH) -> None:
        self._path = path

    def check(self) -> RunAdmissionCheckResult:
        return evaluate_state_file(self._path)


# The single module-level provider both D16 checkpoints consult -- never
# a per-call argument (D16(1): the store checkpoint must not be something
# a caller can omit, unlike the existing optional `validate_selection`).
# Production code never reassigns this name; tests rebind it to an
# injected fake (section 23.12) so no test depends on
# /etc/craftcore/run-admission-gate.
current_provider: RunAdmissionGateProvider = FileRunAdmissionGateProvider()


def check_run_admission() -> RunAdmissionCheckResult:
    """The single D16 predicate. Both checkpoints call this and only
    this, so they can never observe different providers or drift out of
    sync.
    """
    return current_provider.check()


class RunAdmissionClosedError(Exception):
    """Raised by the authoritative checkpoint
    (`ChatStore.create_chat_run()`, D16(1)) when admission is CLOSED.

    Mirrors `ModelSelectionRejected`'s shape (chat_store.py): raised
    INSIDE the Run-start transaction, before the `chat_runs` INSERT, so
    the whole transaction rolls back and no row is ever created. The
    caller (`main.py`) catches this and returns the shared D18 refusal.
    """

    def __init__(self, reason_class: str) -> None:
        super().__init__(reason_class)
        self.reason_class = reason_class
