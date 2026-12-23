"""Isolated Tool Runner: the shared, reusable execution foundation of the
Instrument Tools (docs/decisions/agent-driven-project-build-execution-adr.md,
Accepted -- Revision 4, §6.6/§6.7/§6.9/§6.12/§6.13; additive extensions for
`apk` -- Revision 6, §6.6 "Расширения Isolated Tool Runner для `apk`").

An Instrument Tool (`msi`, `apk`) runs an installed build
capability inside one disposable, isolated container over an input snapshot
of a Project directory and returns exactly one result file. This module owns
everything that is the same for every such Tool and nothing that is specific
to one of them:

- the fd-safe, no-follow, race-checked materialization of a temporary input
  snapshot of `Workspace/<root>` (§6.6), with a deterministic canonical
  digest over the bytes actually written, re-verified immediately before the
  container starts;
- the server-owned Tool Runtime Spec (image by digest, unprivileged user,
  resource limits, timeout, network mode, fixed environment, directory
  layout, snapshot/result limits);
- the container run (one shared, hardened `docker run` assembly point that
  Build also uses -- `container_runner_primitives._isolated_docker_run_argv`),
  bounded output capture, wall-clock timeout, tree-growth bound,
  cancellation, force-remove, and unconditional cleanup;
- fail-closed, fd-safe collection of the single declared `output`;
- host-wide admission (one lease shared with Build, no queue) and startup reconciliation
  of runner residue.

Per-Tool policy is data plus a few small callables in
`InstrumentToolDefinition` (output validation, command construction from the
snapshot, result sanity check, optional short read-only container checks of the
result, optional failure explanation). Nothing in this module knows WiX, Wine,
MSI, Gradle or Android. Every field the `apk` Tool added to the Spec
(per-Tool preflight thresholds, writable per-run `home/`, read-only host
mounts, `--read-only` root + tmpfs, swap-less memory, OOM detection, result
checks) defaults to "off", so `msi` runs exactly as before.

It is deliberately NOT a Build subsystem: there is no Build Job, no Build
Session, no generic shell/argv Tool, no command broker, and no Git/Commit
dependency (§6.10). It reuses Build's proven primitives (`docker rm -f`,
`docker kill`, host resource preflight, the isolation flags) instead of
duplicating them, and Build's own behaviour is unchanged.

Canonical snapshot digest (v1, §6.6 item 7; ADR §11 leaves the concrete
encoding to Implementation). SHA-256 over:

    b"craftcore.tool-input-snapshot.v1\\x00"
    u64be(entry_count)
    for each entry, ordered by the byte-wise order of its full UTF-8 path:
        u8   kind          0x01 directory, 0x02 regular file
        u16be mode_class   0o644 or 0o755 (directories are always 0o755)
        u64be size         file size in bytes (0 for a directory)
        32 bytes           SHA-256 of the file content (32 zero bytes for a
                           directory)
        u32be path_length  length of the UTF-8 path in bytes
        path               UTF-8, `/`-separated, relative to the snapshot
                           root, no leading `./`, Unicode NOT normalized

Every field is fixed-width except the path, which is length-prefixed and
last, so the encoding is unambiguous (no two different entry lists share an
encoding), and empty directories are entries. The digest is computed over
what was actually written to the materialized tree (never a second read of
the source), and the same walk is repeated over the materialized tree right
before the container starts; a mismatch refuses the run.

Meaning (no over-claiming, §6.6/§10): the digest is the identity of the
consumed input and a verifiable-integrity check when the same bytes are
presented again. It does not make the deleted snapshot reconstructable and
does not claim a reproducible build.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import logging
import os
import re
import shutil
import stat
import struct
import threading
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Literal, Mapping, Sequence

from .artifact_store import MAX_ARTIFACT_BYTES
from .container_runner_primitives import (
    DEFAULT_RUNNER_CONFIG,
    REPO_ROOT,
    _docker_kill,
    _force_remove_container,
    _isolated_docker_run_argv,
    check_resource_preflight,
)
from .host_execution_admission import HOST_EXECUTION_ADMISSION, HostExecutionLease
from .installation_config import INSTALL_STATE_FILE_ENV, InstallationConfigurationError, toolchain_image
from .product_run_confinement import ProductRunConfinementError, validate_workspace_root

logger = logging.getLogger("uvicorn.error")

NetworkMode = Literal["none", "egress"]

# Runner-owned scratch root and container-name prefix. Deliberately distinct
# from Build's `storage/build_scratch` and `craftcore-build-`, so neither
# runner's reconciliation can ever touch the other's residue.
TOOL_SCRATCH_ROOT = REPO_ROOT / "storage" / "tool_scratch"
TOOL_CONTAINER_NAME_PREFIX = "craftcore-tool-"
# The ONE ownership contract for everything this runner creates: a run id is
# exactly 32 lowercase hex characters (`uuid4().hex`). The scratch directory is
# named by it and the container by `craftcore-tool-<run id>`. A prefix match
# alone never establishes ownership.
_RUN_ID_PATTERN = r"[0-9a-f]{32}"
_RUN_ID_RE = re.compile(_RUN_ID_PATTERN)
_TOOL_CONTAINER_NAME_RE = re.compile(re.escape(TOOL_CONTAINER_NAME_PREFIX) + _RUN_ID_PATTERN)


def tool_container_name(run_id: str) -> str:
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("run_id must be 32 lowercase hex characters")
    return f"{TOOL_CONTAINER_NAME_PREFIX}{run_id}"


def is_owned_tool_container_name(name: str) -> bool:
    """True only for the exact server-owned form `craftcore-tool-<32 lowercase
    hex>`. `craftcore-tool-test`, a short id, a valid id plus a suffix or an
    uppercase id all belong to someone else."""
    return _TOOL_CONTAINER_NAME_RE.fullmatch(name) is not None

_SNAPSHOT_MAGIC = b"craftcore.tool-input-snapshot.v1\x00"
_KIND_DIRECTORY = 0x01
_KIND_FILE = 0x02
_MODE_REGULAR = 0o644
_MODE_EXECUTABLE = 0o755
_READ_CHUNK_BYTES = 1024 * 1024
_STREAM_CHUNK_BYTES = 8192
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_FILE_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
_FILE_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


# ---------------------------------------------------------------------------
# Errors and data types
# ---------------------------------------------------------------------------


class InstrumentToolError(Exception):
    """A controlled, fail-closed refusal or failure of an Instrument Tool
    run (§6.13). `code` is a short stable identifier; `message` is what the
    agent sees. Never raised for a programmer bug -- those propagate."""

    def __init__(self, code: str, message: str, *, status: Literal["error", "timeout"] = "error") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class SnapshotLimits:
    """§6.6 item 6: every bound is a Spec field, not a platform constant."""

    max_entries: int = 10_000
    max_depth: int = 16
    max_path_bytes: int = 512
    max_file_bytes: int = 128 * 1024 * 1024
    max_total_bytes: int = 256 * 1024 * 1024

    def __post_init__(self) -> None:
        for name in ("max_entries", "max_depth", "max_path_bytes", "max_file_bytes", "max_total_bytes"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive.")


_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class ReadOnlyMount:
    """A server-owned host directory the Tool Spec names explicitly and the
    container sees read-only (ADR Revision 6 §6.6 item 2, §6.18 -- for `apk`
    the local Gradle dependency material). Never a parameter of a Tool call;
    the physical path is never shown to the agent."""

    host_path: Path
    container_path: str

    def __post_init__(self) -> None:
        if not self.container_path.startswith("/") or ":" in self.container_path or "," in self.container_path:
            raise ValueError("container_path must be an absolute container path without ':' or ','.")
        if ":" in str(self.host_path) or "," in str(self.host_path):
            raise ValueError("host_path must not contain ':' or ','.")


@dataclass(frozen=True)
class ResultCheckLimits:
    """Limits of the short, read-only container checks run over the result
    (ADR Revision 6 §6.6 item 6, §6.21: fixed argv, no shell, `--network none`,
    `--read-only` root, the result mounted `:ro`, unprivileged, small limits,
    bounded output)."""

    cpu_limit: str = "1.0"
    memory_limit: str = "512m"
    pids_limit: int = 128
    timeout_seconds: float = 60.0
    tmpfs: tuple[str, ...] = ("/tmp:rw,size=64m",)
    container_env: Mapping[str, str] = field(default_factory=lambda: {"HOME": "/tmp", "LC_ALL": "C.UTF-8"})
    # Where the (single) result file's directory is mounted inside the container.
    container_dir: str = "/check"
    # Name of the staged result file inside `container_dir` (a server-chosen
    # constant, never derived from the agent's `output`).
    file_name: str = "result"
    output_tail_bytes: int = 4 * 1024

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0 or self.pids_limit <= 0:
            raise ValueError("timeout_seconds and pids_limit must be positive.")
        if not self.container_dir.startswith("/") or ":" in self.container_dir:
            raise ValueError("container_dir must be an absolute container path without ':'.")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", self.file_name) or self.file_name in (".", ".."):
            raise ValueError("file_name must be a plain file name.")
        object.__setattr__(self, "container_env", MappingProxyType(dict(self.container_env)))


@dataclass(frozen=True)
class ResultCheck:
    """One short container check of the result. `build_command` receives the
    in-container path of the result file (`<ResultCheckLimits.container_dir>/
    <ResultCheckLimits.file_name>`, a server-chosen constant name -- never the
    agent's `output`) and
    returns a fixed, server-owned argv; the runner appends nothing to it.
    `evaluate(exit_code, stdout, stderr)` returns a problem text or None."""

    name: str
    build_command: Callable[[str], tuple[str, ...]]
    evaluate: Callable[[int | None, str, str], str | None]


@dataclass(frozen=True)
class ToolRuntimeSpec:
    """Tool Runtime Spec (§6.6): one server-owned row per Tool. Only ever
    constructed by trusted in-process code and reached through a Tool's own
    `InstrumentToolDefinition`; there is no parameter through which an agent
    or a Project file can change any field."""

    tool_id: str
    image_reference: str
    image_digest: str
    container_user: str
    cpu_limit: str
    memory_limit: str
    pids_limit: int
    timeout_seconds: float
    network_mode: NetworkMode
    container_env: Mapping[str, str]
    # Where the snapshot tree is mounted (read-write) and where the tool runs.
    container_tree_path: str
    snapshot_limits: SnapshotLimits
    # Upper bound for the single result file (also <= MAX_ARTIFACT_BYTES).
    result_max_bytes: int
    # Upper bound for the whole writable tree while the container runs.
    tree_max_bytes: int
    # True for a tool running under a case-insensitive layer (Wine): the
    # "output did not exist in the input" check is then case-insensitive.
    case_insensitive_paths: bool = False
    log_tail_bytes: int = 8 * 1024
    tree_poll_interval_seconds: float = 2.0
    # ---- Revision 6 additive fields (§6.6 "Расширения ... для `apk`"); every
    # default reproduces the Part 1 behaviour, so `msi` is unchanged. ----
    # Per-Tool free-resource preflight (item 5). `None` = the shared default
    # of Build's runner configuration (what `msi` has always used).
    min_free_disk_bytes: int | None = None
    min_available_ram_bytes: int | None = None
    # Container memory-swap value; equal to `memory_limit` disables swap.
    memory_swap: str | None = None
    # `--read-only` root filesystem plus complete `--tmpfs` specs (item 3).
    read_only_rootfs: bool = False
    tmpfs: tuple[str, ...] = ()
    # Per-run writable `home/` (item 1): mounted rw at this container path,
    # created (owner = container_user) with the listed sub-directories and the
    # listed server-written files (relative path -> text) before the container
    # starts. `None` = no `home/`. Counted with `tree/` against `tree_max_bytes`.
    home_container_path: str | None = None
    home_dirs: tuple[str, ...] = ()
    home_files: Mapping[str, str] = field(default_factory=dict)
    # Read-only host inputs (item 2); checked before any snapshot/container
    # and refused with `readonly_mounts_error_code` (never revealing the path).
    readonly_mounts: tuple[ReadOnlyMount, ...] = ()
    readonly_mounts_error_code: str = "readonly_mount_unavailable"
    # Omit `--rm` and read Docker's `OOMKilled` flag after the run (§6.21).
    detect_oom: bool = False
    # Limits of the optional result checks (see `InstrumentToolDefinition`).
    result_check: ResultCheckLimits | None = None

    def __post_init__(self) -> None:
        uid, _, gid = self.container_user.partition(":")
        if not (uid.isdecimal() and gid.isdecimal()) or int(uid) < 1000 or int(gid) < 1000:
            raise ValueError("container_user must be '<uid>:<gid>' with both ids unprivileged (>= 1000).")
        if not _IMAGE_DIGEST_RE.fullmatch(self.image_digest):
            raise ValueError("image_digest must be 'sha256:<64 hex>'.")
        if not self.image_reference or any(ch.isspace() for ch in self.image_reference):
            raise ValueError("image_reference must be a non-empty reference without whitespace.")
        if self.network_mode not in ("none", "egress"):
            raise ValueError("network_mode must be 'none' or 'egress'.")
        if not self.container_tree_path.startswith("/") or ":" in self.container_tree_path:
            raise ValueError("container_tree_path must be an absolute container path without ':'.")
        if self.timeout_seconds <= 0 or self.pids_limit <= 0:
            raise ValueError("timeout_seconds and pids_limit must be positive.")
        if not (0 < self.result_max_bytes <= MAX_ARTIFACT_BYTES):
            raise ValueError("result_max_bytes must be positive and no larger than MAX_ARTIFACT_BYTES.")
        if self.tree_max_bytes <= 0:
            raise ValueError("tree_max_bytes must be positive.")
        for threshold in (self.min_free_disk_bytes, self.min_available_ram_bytes):
            if threshold is not None and threshold <= 0:
                raise ValueError("preflight thresholds must be positive when set.")
        if self.home_container_path is not None and (
            not self.home_container_path.startswith("/") or ":" in self.home_container_path
        ):
            raise ValueError("home_container_path must be an absolute container path without ':'.")
        if (self.home_dirs or self.home_files) and self.home_container_path is None:
            raise ValueError("home_dirs/home_files require home_container_path.")
        for relative in (*self.home_dirs, *self.home_files):
            parts = relative.split("/")
            if not relative or relative.startswith("/") or any(part in ("", ".", "..") for part in parts):
                raise ValueError("home_dirs/home_files must be clean relative paths.")
        for tmpfs_spec in self.tmpfs:
            if not tmpfs_spec.startswith("/") or any(ch.isspace() for ch in tmpfs_spec):
                raise ValueError("each tmpfs value must be a '/path[:options]' spec without whitespace.")
        object.__setattr__(self, "container_env", MappingProxyType(dict(self.container_env)))
        object.__setattr__(self, "home_files", MappingProxyType(dict(self.home_files)))

    @property
    def image_ref(self) -> str:
        """`reference@sha256:digest` -- the digest, never the tag, is what
        pins which image bytes run; also the value recorded in provenance."""
        return f"{self.image_reference}@{self.image_digest}"

    @property
    def uid_gid(self) -> tuple[int, int]:
        uid, _, gid = self.container_user.partition(":")
        return int(uid), int(gid)


@dataclass(frozen=True)
class SnapshotEntry:
    path: str
    kind: Literal["dir", "file"]
    mode_class: int
    size: int
    sha256: str  # hex; "" for a directory


@dataclass(frozen=True)
class MaterializedSnapshot:
    tree_dir: Path
    entries: tuple[SnapshotEntry, ...]
    digest: str


@dataclass(frozen=True)
class InstrumentToolDefinition:
    """Per-Tool policy (§6.3/§6.15): the Runtime Spec plus the three small
    Tool-specific decisions. The generic runner calls them; it never
    inspects what they mean."""

    tool_id: str
    action: str
    spec: ToolRuntimeSpec
    result_mime_type: str
    # Normalizes/validates the agent's `output`; raises InstrumentToolError.
    validate_output: Callable[[str], str]
    # Builds the fixed server-owned argv from the SNAPSHOT (never the live
    # Workspace) and the validated output; raises InstrumentToolError.
    build_command: Callable[[tuple[SnapshotEntry, ...], str], tuple[str, ...]]
    # Format sanity of the result bytes; returns a problem text or None.
    validate_result: Callable[[bytes], str | None]
    # Optional short read-only container checks run, in order, over the result
    # bytes AFTER `validate_result` and BEFORE registration (ADR Revision 6
    # §6.21). Needs `spec.result_check`. Any failure -> `result_failure_code`.
    result_checks: tuple[ResultCheck, ...] = ()
    # Code of a `validate_result`/`result_checks` failure (`msi` keeps the
    # Part 1 code; `apk` uses `apk_validation_failed`).
    result_failure_code: str = "result_invalid"
    # Optional bounded explanation appended to `[tool_failed]` (stdout tail,
    # stderr tail -> text). Diagnostics only; never changes the status.
    describe_failure: Callable[[str, str], str] | None = None

    def __post_init__(self) -> None:
        if self.result_checks and self.spec.result_check is None:
            raise ValueError("result_checks require spec.result_check limits.")


@dataclass(frozen=True)
class InstrumentToolOutcome:
    status: Literal["ok", "error", "timeout"]
    message: str
    started_at: str
    finished_at: str
    image: str
    exit_code: int | None = None
    stdout_tail: str = ""
    stderr_tail: str = ""
    truncated: bool = False
    content: bytes | None = None
    input_snapshot_sha256: str | None = None
    result_sha256: str | None = None
    output: str | None = None


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# `root` normalization (§6.6 item 1) -- purely lexical, before any file
# system access.
# ---------------------------------------------------------------------------


def normalize_root(root: object, *, max_path_bytes: int = 512) -> tuple[str, ...]:
    """Returns the components of `root` relative to the Workspace; `()` for
    the single allowed `.` (the whole Workspace). Rejects empty components,
    `.` components other than the lone `.`, `..`, absolute paths, NUL,
    backslash, control characters, a `.git` component and names that are not
    valid UTF-8."""
    if not isinstance(root, str) or not root:
        raise InstrumentToolError("invalid_root", "root must be a non-empty relative path.")
    try:
        encoded = root.encode("utf-8")
    except UnicodeEncodeError:
        raise InstrumentToolError("invalid_root", "root must be valid UTF-8.") from None
    if len(encoded) > max_path_bytes:
        raise InstrumentToolError("invalid_root", "root is too long.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in root) or "\\" in root:
        raise InstrumentToolError("invalid_root", "root must not contain control characters or backslashes.")
    if root.startswith("/"):
        raise InstrumentToolError("invalid_root", "root must be relative to the Workspace, not absolute.")
    if root == ".":
        return ()
    components = tuple(root.split("/"))
    for component in components:
        if component == "":
            raise InstrumentToolError("invalid_root", "root must not contain empty path components.")
        if component in (".", ".."):
            raise InstrumentToolError("invalid_root", "root must not contain '.' or '..' components.")
        if component == ".git":
            raise InstrumentToolError("invalid_root", "root must not contain a '.git' component.")
    return components


# ---------------------------------------------------------------------------
# fd-safe snapshot walk / copy / hash (§6.6 items 2-6)
# ---------------------------------------------------------------------------


class _SnapshotRefusal(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _refuse(code: str, message: str) -> "_SnapshotRefusal":
    return _SnapshotRefusal(code, message)


class SnapshotCancelledError(Exception):
    """Raised by a snapshot worker that observed its cooperative cancel flag.
    Never an ordinary failure: the owner that set the flag re-raises the
    original `asyncio.CancelledError` once the worker has actually stopped."""


def _utf8_or_refuse(name: str) -> bytes:
    try:
        return name.encode("utf-8")
    except UnicodeEncodeError:
        raise _refuse("snapshot_refused", "a file name is not valid UTF-8") from None


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


class _SnapshotWalker:
    """One algorithm for both the source walk (copying into a fresh tree)
    and the pre-start verification walk (over the materialized tree), so the
    recorded digest and the verified digest are computed identically."""

    def __init__(
        self,
        limits: SnapshotLimits,
        *,
        skip_top_level_git: bool,
        chown: tuple[int, int] | None,
        cancel: threading.Event | None = None,
    ) -> None:
        self._cancel = cancel
        self._limits = limits
        self._skip_top_level_git = skip_top_level_git
        self._chown = chown
        self.entries: list[SnapshotEntry] = []
        self._total_bytes = 0

    def run(self, source_fd: int, dest_fd: int | None) -> list[SnapshotEntry]:
        self._walk_dir(source_fd, dest_fd, ())
        return self.entries

    def _checkpoint(self) -> None:
        """Cooperative cancellation point (never a forced thread stop): checked
        before every directory entry and before every chunk of a file, so even
        one very large file is abandoned within a single chunk of the request."""
        if self._cancel is not None and self._cancel.is_set():
            raise SnapshotCancelledError()

    def _add(self, entry: SnapshotEntry) -> None:
        if len(self.entries) >= self._limits.max_entries:
            raise _refuse("snapshot_limit", f"the input has more than {self._limits.max_entries} entries")
        self.entries.append(entry)

    def _walk_dir(self, dir_fd: int, dest_dir_fd: int | None, prefix: tuple[str, ...]) -> None:
        try:
            with os.scandir(dir_fd) as iterator:
                names = [entry.name for entry in iterator]
        except OSError as exc:
            raise _refuse("snapshot_refused", f"a directory could not be listed: {exc.strerror or exc}") from None
        ordered = sorted(names, key=_utf8_or_refuse)
        depth = len(prefix) + 1
        for name in ordered:
            self._checkpoint()
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError as exc:
                raise _refuse("snapshot_race", f"an entry disappeared or changed during the walk: {exc.strerror or exc}") from None
            if not prefix and name == ".git" and self._skip_top_level_git:
                # §6.6 item 3: the top-level VCS metadata entry is not a build
                # input and is not copied -- but only a real directory or file
                # is skipped silently; a `.git` link or special file is refused
                # like any other unsupported entry.
                if stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode):
                    continue
            path = "/".join((*prefix, name))
            if len(_utf8_or_refuse(path)) > self._limits.max_path_bytes:
                raise _refuse("snapshot_limit", "a path in the input is too long")
            if depth > self._limits.max_depth:
                raise _refuse("snapshot_limit", f"the input is nested deeper than {self._limits.max_depth} levels")
            if stat.S_ISLNK(st.st_mode):
                raise _refuse("snapshot_refused", f"symbolic links are not supported: {path!r}")
            if stat.S_ISDIR(st.st_mode):
                self._copy_directory(dir_fd, dest_dir_fd, name, path, st, prefix)
            elif stat.S_ISREG(st.st_mode):
                self._copy_file(dir_fd, dest_dir_fd, name, path, st)
            else:
                raise _refuse("snapshot_refused", f"unsupported file type (device, FIFO, socket or other): {path!r}")

    def _copy_directory(
        self, dir_fd: int, dest_dir_fd: int | None, name: str, path: str, st: os.stat_result, prefix: tuple[str, ...]
    ) -> None:
        try:
            sub_fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
        except OSError as exc:
            raise _refuse("snapshot_race", f"a directory could not be opened without following links: {path!r} ({exc.strerror or exc})") from None
        dest_sub_fd: int | None = None
        try:
            opened = os.fstat(sub_fd)
            if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
                raise _refuse("snapshot_race", f"a directory was replaced during the walk: {path!r}")
            if dest_dir_fd is not None:
                try:
                    os.mkdir(name, 0o700, dir_fd=dest_dir_fd)
                    dest_sub_fd = os.open(name, _DIR_FLAGS, dir_fd=dest_dir_fd)
                    os.fchmod(dest_sub_fd, _MODE_EXECUTABLE)
                    if self._chown is not None:
                        os.fchown(dest_sub_fd, *self._chown)
                except OSError as exc:
                    raise _refuse("snapshot_io", f"the snapshot directory could not be created: {exc.strerror or exc}") from None
            self._add(SnapshotEntry(path=path, kind="dir", mode_class=_MODE_EXECUTABLE, size=0, sha256=""))
            self._walk_dir(sub_fd, dest_sub_fd, (*prefix, name))
        finally:
            os.close(sub_fd)
            if dest_sub_fd is not None:
                os.close(dest_sub_fd)

    def _copy_file(self, dir_fd: int, dest_dir_fd: int | None, name: str, path: str, st: os.stat_result) -> None:
        try:
            fd = os.open(name, _FILE_READ_FLAGS, dir_fd=dir_fd)
        except OSError as exc:
            raise _refuse("snapshot_race", f"a file could not be opened without following links: {path!r} ({exc.strerror or exc})") from None
        dest_fd: int | None = None
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
                raise _refuse("snapshot_race", f"a file was replaced between the walk and the open: {path!r}")
            size_before = opened.st_size
            # Source-mutation detection (NON-BLOCKING hardening). Besides the
            # size, the file's mtime and ctime are compared before/after the
            # read: an in-place same-size rewrite normally moves mtime, and
            # ctime cannot be restored by the writer. This is best-effort, NOT
            # a guarantee -- a rewrite inside the kernel's timestamp granularity
            # can leave both unchanged. The authoritative identity of the
            # consumed input is the digest of the bytes actually copied, which
            # is re-verified over the materialized tree right before the
            # container starts (§6.6 items 7-8); this check never claims to
            # detect every concurrent mutation of the live Workspace.
            identity_before = (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
            if size_before > self._limits.max_file_bytes:
                raise _refuse("snapshot_limit", f"a file exceeds the {self._limits.max_file_bytes}-byte limit: {path!r}")
            if self._total_bytes + size_before > self._limits.max_total_bytes:
                raise _refuse("snapshot_limit", f"the input exceeds the {self._limits.max_total_bytes}-byte total limit")
            if dest_dir_fd is not None:
                try:
                    dest_fd = os.open(name, _FILE_WRITE_FLAGS, 0o600, dir_fd=dest_dir_fd)
                except OSError as exc:
                    raise _refuse("snapshot_io", f"the snapshot file could not be created: {exc.strerror or exc}") from None
            digest = hashlib.sha256()
            read_total = 0
            while True:
                self._checkpoint()
                chunk = os.read(fd, _READ_CHUNK_BYTES)
                if not chunk:
                    break
                read_total += len(chunk)
                if read_total > size_before:
                    raise _refuse("snapshot_race", f"a file changed while it was being read: {path!r}")
                digest.update(chunk)
                if dest_fd is not None:
                    try:
                        _write_all(dest_fd, chunk)
                    except OSError as exc:
                        raise _refuse("snapshot_io", f"the snapshot file could not be written: {exc.strerror or exc}") from None
            after = os.fstat(fd)
            if (
                read_total != size_before
                or (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != identity_before
            ):
                raise _refuse("snapshot_race", f"a file changed while it was being read: {path!r}")
            mode_class = _MODE_EXECUTABLE if opened.st_mode & stat.S_IXUSR else _MODE_REGULAR
            if dest_fd is not None:
                try:
                    os.fchmod(dest_fd, mode_class)
                    if self._chown is not None:
                        os.fchown(dest_fd, *self._chown)
                except OSError as exc:
                    raise _refuse("snapshot_io", f"the snapshot file could not be finalized: {exc.strerror or exc}") from None
            self._total_bytes += read_total
            self._add(SnapshotEntry(path=path, kind="file", mode_class=mode_class, size=read_total, sha256=digest.hexdigest()))
        finally:
            os.close(fd)
            if dest_fd is not None:
                os.close(dest_fd)


def compute_snapshot_digest(entries: "list[SnapshotEntry] | tuple[SnapshotEntry, ...]") -> str:
    """The canonical digest documented in the module docstring."""
    ordered = sorted(entries, key=lambda entry: entry.path.encode("utf-8"))
    digest = hashlib.sha256()
    digest.update(_SNAPSHOT_MAGIC)
    digest.update(struct.pack(">Q", len(ordered)))
    for entry in ordered:
        path_bytes = entry.path.encode("utf-8")
        if entry.kind == "dir":
            kind, content_hash = _KIND_DIRECTORY, b"\x00" * 32
        else:
            kind, content_hash = _KIND_FILE, bytes.fromhex(entry.sha256)
        digest.update(struct.pack(">BHQ", kind, entry.mode_class, entry.size))
        digest.update(content_hash)
        digest.update(struct.pack(">I", len(path_bytes)))
        digest.update(path_bytes)
    return digest.hexdigest()


def _open_workspace_directory(workspace_path: str, components: tuple[str, ...]) -> int:
    """§6.6 items 1-2: re-validate the Workspace path at call time with the
    existing guards, open it as a directory, compare `st_dev`/`st_ino` with
    the checked path, then open every `root` component relative to its
    parent's descriptor with `O_NOFOLLOW`. The caller owns the descriptor."""
    try:
        canonical = validate_workspace_root(workspace_path, require_exists=True).canonical
    except ProductRunConfinementError as exc:
        raise InstrumentToolError("unsafe_workspace", f"the Workspace path is not safe to read: {exc}") from None
    try:
        fd = os.open(canonical, _DIR_FLAGS)
    except OSError as exc:
        raise InstrumentToolError("unsafe_workspace", f"the Workspace could not be opened as a directory: {exc.strerror or exc}") from None
    try:
        checked = os.stat(canonical)
        opened = os.fstat(fd)
        if (checked.st_dev, checked.st_ino) != (opened.st_dev, opened.st_ino):
            raise InstrumentToolError("unsafe_workspace", "the Workspace directory changed while it was being opened.")
        for component in components:
            try:
                next_fd = os.open(component, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                raise InstrumentToolError(
                    "invalid_root",
                    f"root is not a real directory inside the Workspace (missing, not a directory, or a symbolic link): {exc.strerror or exc}",
                ) from None
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _create_scratch_dir(run_id: str) -> Path:
    """Runner-owned per-run scratch directory, owner-only, created without
    following links under a server-owned root (never a caller path)."""
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("run_id must be 32 lowercase hex characters")
    TOOL_SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    root_fd = os.open(TOOL_SCRATCH_ROOT, _DIR_FLAGS)
    try:
        os.mkdir(run_id, 0o700, dir_fd=root_fd)
    finally:
        os.close(root_fd)
    return TOOL_SCRATCH_ROOT / run_id


def _container_may_read_dir(st: os.stat_result, uid: int, gid: int) -> bool:
    """Effective read+search permission of `uid:gid` on a directory."""
    if st.st_uid == uid:
        return bool(st.st_mode & stat.S_IRUSR and st.st_mode & stat.S_IXUSR)
    if st.st_gid == gid:
        return bool(st.st_mode & stat.S_IRGRP and st.st_mode & stat.S_IXGRP)
    return bool(st.st_mode & stat.S_IROTH and st.st_mode & stat.S_IXOTH)


def validate_readonly_mounts(spec: ToolRuntimeSpec) -> None:
    """The minimal fail-closed check of a Tool's read-only host inputs before
    any snapshot or container exists (ADR Revision 6 §6.18 item 4): each is a
    real directory (not a symbolic link), not owned by `container_user`, not
    writable for its owner-as-container-user, group or others, and readable by
    `container_user`. No walk, no checksum, no semantic check. The refusal never
    names the physical path. Blocking; call it from a worker thread."""
    if not spec.readonly_mounts:
        return
    uid, gid = spec.uid_gid
    code = spec.readonly_mounts_error_code
    for mount in spec.readonly_mounts:
        try:
            st = os.lstat(mount.host_path)
        except OSError:
            raise InstrumentToolError(code, "a required server-side read-only input is not available.") from None
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid == uid
            or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or not _container_may_read_dir(st, uid, gid)
        ):
            raise InstrumentToolError(code, "a required server-side read-only input is not usable.")


def _mkdir_p_at(root_fd: int, relative: str, uid_gid: tuple[int, int]) -> int:
    """Creates every component of `relative` below `root_fd` (no following),
    owned by `uid_gid`, and returns an open descriptor of the last one."""
    fd = os.dup(root_fd)
    try:
        for component in relative.split("/"):
            try:
                os.mkdir(component, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            next_fd = os.open(component, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            os.fchmod(fd, 0o700)
            os.fchown(fd, *uid_gid)
        return fd
    except BaseException:
        os.close(fd)
        raise


def prepare_home(scratch_dir: Path, spec: ToolRuntimeSpec) -> None:
    """Creates the per-run writable `home/` (ADR Revision 6 §6.6 item 1) inside
    the runner scratch: owned by `container_user`, owner-only, with the Spec's
    directories and server-written files. Blocking; call it from a worker
    thread. Raises InstrumentToolError(`home_io`)."""
    if spec.home_container_path is None:
        return
    uid_gid = spec.uid_gid
    scratch_fd = home_fd = None
    try:
        scratch_fd = os.open(scratch_dir, _DIR_FLAGS)
        os.mkdir("home", 0o700, dir_fd=scratch_fd)
        home_fd = os.open("home", _DIR_FLAGS, dir_fd=scratch_fd)
        os.fchmod(home_fd, 0o700)
        os.fchown(home_fd, *uid_gid)
        for relative in spec.home_dirs:
            os.close(_mkdir_p_at(home_fd, relative, uid_gid))
        for relative, text in spec.home_files.items():
            parent, _, name = relative.rpartition("/")
            parent_fd = _mkdir_p_at(home_fd, parent, uid_gid) if parent else os.dup(home_fd)
            try:
                file_fd = os.open(name, _FILE_WRITE_FLAGS, 0o600, dir_fd=parent_fd)
                try:
                    _write_all(file_fd, text.encode("utf-8"))
                    os.fchmod(file_fd, 0o644)
                    os.fchown(file_fd, *uid_gid)
                finally:
                    os.close(file_fd)
            finally:
                os.close(parent_fd)
    except OSError as exc:
        raise InstrumentToolError("home_io", f"the per-run home could not be prepared: {exc.strerror or exc}") from None
    finally:
        for fd in (home_fd, scratch_fd):
            if fd is not None:
                os.close(fd)


def write_check_input(scratch_dir: Path, content: bytes, name: str = "result") -> Path:
    """Writes the validated result bytes -- exactly those that are hashed and
    registered -- into a runner-owned `check/` directory (root-owned, world
    readable so the unprivileged check container can read it through a
    read-only mount). Blocking; call it from a worker thread. Returns the
    directory."""
    scratch_fd = check_fd = file_fd = None
    try:
        scratch_fd = os.open(scratch_dir, _DIR_FLAGS)
        os.mkdir("check", 0o755, dir_fd=scratch_fd)
        check_fd = os.open("check", _DIR_FLAGS, dir_fd=scratch_fd)
        os.fchmod(check_fd, 0o755)
        file_fd = os.open(name, _FILE_WRITE_FLAGS, 0o600, dir_fd=check_fd)
        _write_all(file_fd, content)
        os.fchmod(file_fd, 0o644)
    except OSError as exc:
        raise InstrumentToolError("result_check_io", f"the result could not be staged for validation: {exc.strerror or exc}") from None
    finally:
        for fd in (file_fd, check_fd, scratch_fd):
            if fd is not None:
                os.close(fd)
    return scratch_dir / "check"


def materialize_snapshot(
    *,
    workspace_path: str,
    root_components: tuple[str, ...],
    spec: ToolRuntimeSpec,
    scratch_dir: Path,
    cancel: threading.Event | None = None,
) -> MaterializedSnapshot:
    """Copy `Workspace/<root>` into `scratch_dir/tree` (§6.6 items 2-8) and
    return the entries plus the canonical digest of what was WRITTEN.
    Blocking; call it from a worker thread. Raises InstrumentToolError, or
    SnapshotCancelledError once `cancel` is set (checked at every entry and
    chunk; every descriptor is closed on the way out, and whatever was already
    written stays in `scratch_dir` for the owner to remove after this returns)."""
    if cancel is not None and cancel.is_set():
        raise SnapshotCancelledError()
    source_fd = _open_workspace_directory(workspace_path, root_components)
    scratch_fd: int | None = None
    tree_fd: int | None = None
    try:
        try:
            scratch_fd = os.open(scratch_dir, _DIR_FLAGS)
            os.mkdir("tree", 0o700, dir_fd=scratch_fd)
            tree_fd = os.open("tree", _DIR_FLAGS, dir_fd=scratch_fd)
            os.fchmod(tree_fd, _MODE_EXECUTABLE)
            os.fchown(tree_fd, *spec.uid_gid)
        except OSError as exc:
            raise InstrumentToolError("snapshot_io", f"the snapshot tree could not be prepared: {exc.strerror or exc}") from None
        walker = _SnapshotWalker(spec.snapshot_limits, skip_top_level_git=True, chown=spec.uid_gid, cancel=cancel)
        try:
            entries = walker.run(source_fd, tree_fd)
        except _SnapshotRefusal as exc:
            raise InstrumentToolError(exc.code, f"input snapshot refused: {exc.message}") from None
    finally:
        os.close(source_fd)
        if tree_fd is not None:
            os.close(tree_fd)
        if scratch_fd is not None:
            os.close(scratch_fd)
    return MaterializedSnapshot(
        tree_dir=scratch_dir / "tree", entries=tuple(entries), digest=compute_snapshot_digest(entries)
    )


def verify_materialized_tree(
    snapshot: MaterializedSnapshot, spec: ToolRuntimeSpec, cancel: threading.Event | None = None
) -> None:
    """§6.6 item 8: immediately before the container starts, walk the
    materialized tree with the same algorithm and compare the digest. Blocking;
    call it from a worker thread. Raises InstrumentToolError on any mismatch."""
    try:
        fd = os.open(snapshot.tree_dir, _DIR_FLAGS)
    except OSError as exc:
        raise InstrumentToolError("digest_mismatch", f"the snapshot tree could not be reopened: {exc.strerror or exc}") from None
    try:
        walker = _SnapshotWalker(spec.snapshot_limits, skip_top_level_git=False, chown=None, cancel=cancel)
        try:
            entries = walker.run(fd, None)
        except _SnapshotRefusal as exc:
            raise InstrumentToolError("digest_mismatch", f"the materialized snapshot no longer matches the recorded input: {exc.message}") from None
    finally:
        os.close(fd)
    if compute_snapshot_digest(entries) != snapshot.digest:
        raise InstrumentToolError(
            "digest_mismatch", "the materialized snapshot no longer matches the recorded input digest; the run was refused."
        )


def output_conflicts_with_snapshot(
    entries: "tuple[SnapshotEntry, ...]", output: str, *, case_insensitive: bool
) -> str | None:
    """§6.3 item 4: `output` must not exist in the input snapshot, and none of
    its parent components may be a regular file there. Returns a problem text
    or None. `case_insensitive` applies the same test after case folding, for
    a Tool that runs under a case-insensitive layer (Wine)."""
    def key(text: str) -> str:
        return text.casefold() if case_insensitive else text

    by_path = {key(entry.path): entry for entry in entries}
    components = output.split("/")
    for depth in range(1, len(components) + 1):
        candidate = by_path.get(key("/".join(components[:depth])))
        if candidate is None:
            continue
        if depth == len(components):
            return "output already exists in the input snapshot; choose a path that does not exist yet."
        if candidate.kind != "dir":
            return "a parent component of output is an existing file in the input snapshot."
    return None


# ---------------------------------------------------------------------------
# Result collection (§6.9)
# ---------------------------------------------------------------------------


def read_result_file(tree_dir: Path, output: str, *, max_bytes: int) -> tuple[bytes, str]:
    """Open `output` component by component without following links from the
    tree's own descriptor, `fstat` it (regular, non-empty, within bounds),
    read its bytes exactly once and hash exactly those bytes. Returns
    `(content, sha256_hex)`. Raises InstrumentToolError."""
    components = output.split("/")
    try:
        fd = os.open(tree_dir, _DIR_FLAGS)
    except OSError as exc:
        raise InstrumentToolError("result_invalid", f"the result tree could not be opened: {exc.strerror or exc}") from None
    try:
        for component in components[:-1]:
            try:
                next_fd = os.open(component, _DIR_FLAGS, dir_fd=fd)
            except OSError:
                raise InstrumentToolError(
                    "result_missing", "the declared output was not produced (a parent path is missing, not a directory, or a link)."
                ) from None
            os.close(fd)
            fd = next_fd
        try:
            file_fd = os.open(components[-1], _FILE_READ_FLAGS, dir_fd=fd)
        except OSError:
            raise InstrumentToolError(
                "result_missing", "the declared output was not produced (missing, or a symbolic link)."
            ) from None
    finally:
        os.close(fd)
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise InstrumentToolError("result_invalid", "the declared output is not a regular file.")
        if info.st_size == 0:
            raise InstrumentToolError("result_invalid", "the declared output is empty.")
        if info.st_size > max_bytes or info.st_size > MAX_ARTIFACT_BYTES:
            raise InstrumentToolError(
                "result_invalid", f"the declared output is {info.st_size} bytes, over the {max_bytes}-byte limit."
            )
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        read_total = 0
        while True:
            chunk = os.read(file_fd, _READ_CHUNK_BYTES)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > info.st_size:
                raise InstrumentToolError("result_invalid", "the declared output changed while it was being read.")
            digest.update(chunk)
            chunks.append(chunk)
        if read_total != info.st_size or os.fstat(file_fd).st_size != info.st_size:
            raise InstrumentToolError("result_invalid", "the declared output changed while it was being read.")
    finally:
        os.close(file_fd)
    return b"".join(chunks), digest.hexdigest()


# ---------------------------------------------------------------------------
# Admission (§6.12): backend-wide, immediate refusal, no queue
# ---------------------------------------------------------------------------

class _AdmissionSlot:
    """One lease of the host-wide admission object Build also uses. The claim
    is atomic and shared, so a Tool run cannot start while a Build holds the
    host and a Build cannot start while a Tool run holds it."""

    def __init__(self) -> None:
        self._lease: HostExecutionLease | None = None

    def __enter__(self) -> "_AdmissionSlot":
        lease = HOST_EXECUTION_ADMISSION.try_acquire("tool")
        if lease is None:
            occupant = "A Build execution" if "build" in HOST_EXECUTION_ADMISSION.holders() else "Another Instrument Tool run"
            raise InstrumentToolError("busy", f"{occupant} is already occupying the host execution slot; try again later.")
        self._lease = lease
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._lease is not None:
            self._lease.release()
            self._lease = None


# ---------------------------------------------------------------------------
# Container run
# ---------------------------------------------------------------------------


async def _drain_stream_tail(stream: asyncio.StreamReader | None, budget: int) -> tuple[bytes, bool]:
    """Keep the LAST `budget` bytes (the tail is what explains a failure),
    keep consuming so the pipe never blocks the child."""
    if stream is None:
        return b"", False
    retained = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(_STREAM_CHUNK_BYTES)
        if not chunk:
            break
        retained += chunk
        if len(retained) > budget:
            del retained[: len(retained) - budget]
            truncated = True
    return bytes(retained), truncated


def _tree_allocated_bytes(tree_dir: Path) -> int:
    """Allocated bytes under `tree_dir`, never following links (a container
    may create symlinks, including loops)."""
    total = 0
    stack = [str(tree_dir)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total += st.st_blocks * 512
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
        except OSError:
            continue
    return total


def _writable_state_allocated_bytes(directories: Sequence[Path]) -> int:
    """Allocated bytes of ALL per-run writable state (`tree/`, plus `home/` when
    the Spec has one) -- ADR Revision 6 §6.6 item 4."""
    return sum(_tree_allocated_bytes(directory) for directory in directories)


async def _watch_tree_growth(
    directories: Sequence[Path], max_bytes: int, poll_interval: float, event: asyncio.Event
) -> None:
    while not event.is_set():
        await asyncio.sleep(poll_interval)
        # Through the worker owner: when the watcher is cancelled at the end of a
        # run, the read-only walk over the state has really finished before the
        # run's scratch is removed and the host slot is released.
        if await _run_in_worker(functools.partial(_writable_state_allocated_bytes, directories)) > max_bytes:
            event.set()
            return


@dataclass(frozen=True)
class _ContainerResult:
    kind: Literal["exited", "timeout", "tree_limit"]
    exit_code: int | None
    stdout_tail: bytes
    stderr_tail: bytes
    truncated: bool
    cleanup_confirmed: bool
    # Docker's `OOMKilled` flag, read only for a Spec with `detect_oom` (§6.21).
    oom_killed: bool = False


async def _run_container(spec: ToolRuntimeSpec, *, container_name: str, tree_dir: Path, command: tuple[str, ...]) -> _ContainerResult:
    # Host mounts: the snapshot tree (rw) and, only when the Spec names them,
    # the per-run `home/` (rw, a sibling of `tree/` inside the same runner
    # scratch) and the Spec's read-only server inputs. The agent's Workspace,
    # the Docker socket and `/run` are never visible (§6.7).
    mounts = [f"{tree_dir}:{spec.container_tree_path}:rw"]
    writable_dirs = [tree_dir]
    if spec.home_container_path is not None:
        home_dir = tree_dir.parent / "home"
        mounts.append(f"{home_dir}:{spec.home_container_path}:rw")
        writable_dirs.append(home_dir)
    mounts.extend(f"{mount.host_path}:{mount.container_path}:ro" for mount in spec.readonly_mounts)
    argv = _isolated_docker_run_argv(
        container_name=container_name,
        image_ref=spec.image_ref,
        network_mode=spec.network_mode,
        cpu_limit=spec.cpu_limit,
        memory_limit=spec.memory_limit,
        pids_limit=spec.pids_limit,
        container_user=spec.container_user,
        mounts=mounts,
        workdir=spec.container_tree_path,
        container_env=spec.container_env,
        command=command,
        memory_swap=spec.memory_swap,
        read_only_rootfs=spec.read_only_rootfs,
        tmpfs=spec.tmpfs,
        remove_on_exit=not spec.detect_oom,
    )
    return await _supervise_container(
        argv,
        container_name=container_name,
        timeout_seconds=spec.timeout_seconds,
        log_tail_bytes=spec.log_tail_bytes,
        growth=(writable_dirs, spec.tree_max_bytes, spec.tree_poll_interval_seconds),
        detect_oom=spec.detect_oom,
    )


async def _inspect_oom_killed(container_name: str, *, timeout_seconds: float) -> bool | None:
    """Docker's `State.OOMKilled` of an exited, not-yet-removed container of
    this runner; None when it cannot be determined."""
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "inspect",
            "--format",
            "{{.State.OOMKilled}}",
            container_name,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return None
    try:
        stdout_bytes, _ = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return None
    except asyncio.CancelledError:
        # Cancellation while the short-lived `docker inspect` client is running:
        # kill and reap exactly that child (never a container -- the owner's
        # `finally` removes the container by its own name), then let the
        # original cancellation propagate. The reap is bounded so a wedged child
        # cannot hold the cancellation; a further cancellation during it is
        # remembered by the propagating one, not acted on.
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(process.wait(), timeout=timeout_seconds)
        raise
    if process.returncode != 0:
        return None
    text = stdout_bytes.decode("utf-8", errors="replace").strip()
    return {"true": True, "false": False}.get(text)


async def _supervise_container(
    argv: tuple[str, ...],
    *,
    container_name: str,
    timeout_seconds: float,
    log_tail_bytes: int,
    growth: "tuple[Sequence[Path], int, float] | None",
    detect_oom: bool = False,
) -> _ContainerResult:
    """Runs ONE already-assembled isolated `docker run` and owns everything
    around it: bounded output tails, wall-clock timeout, optional writable-state
    growth bound (`growth` = directories, byte limit, poll interval), kill,
    optional OOM inspection, and force-removal confirmed in `finally`. Shared by
    the tool run itself and by the short result-check containers."""
    growth_event = asyncio.Event()
    growth_watcher = (
        asyncio.ensure_future(_watch_tree_growth(growth[0], growth[1], growth[2], growth_event))
        if growth is not None
        else None
    )
    oom_killed = False
    process: asyncio.subprocess.Process | None = None
    wait_task: asyncio.Future | None = None
    growth_wait: asyncio.Future | None = None
    exit_code: int | None = None
    kind: Literal["exited", "timeout", "tree_limit"] = "exited"
    stdout_task = stderr_task = None
    try:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise InstrumentToolError("docker_unavailable", f"could not start Docker: {exc.strerror or exc}") from None
        stdout_task = asyncio.ensure_future(_drain_stream_tail(process.stdout, log_tail_bytes))
        stderr_task = asyncio.ensure_future(_drain_stream_tail(process.stderr, log_tail_bytes))
        wait_task = asyncio.ensure_future(process.wait())
        waiting: set[asyncio.Future] = {wait_task}
        if growth_watcher is not None:
            growth_wait = asyncio.ensure_future(growth_event.wait())
            waiting.add(growth_wait)
        done, _pending = await asyncio.wait(waiting, timeout=timeout_seconds, return_when=asyncio.FIRST_COMPLETED)
        if wait_task in done:
            exit_code = wait_task.result()
            if detect_oom:
                oom_killed = (
                    await _inspect_oom_killed(
                        container_name, timeout_seconds=DEFAULT_RUNNER_CONFIG.docker_kill_timeout_seconds
                    )
                ) is True
        else:
            kind = "tree_limit" if growth_wait is not None and growth_wait in done else "timeout"
            await _docker_kill(container_name, timeout_seconds=DEFAULT_RUNNER_CONFIG.docker_kill_timeout_seconds)
            try:
                exit_code = await asyncio.wait_for(wait_task, timeout=DEFAULT_RUNNER_CONFIG.docker_kill_timeout_seconds)
            except asyncio.TimeoutError:
                process.kill()
                exit_code = await wait_task
        stdout_tail, out_truncated = await stdout_task
        stderr_tail, err_truncated = await stderr_task
    finally:
        # Cancellation, timeout and every error path end here: the container
        # is killed if it is still running, the local `docker run` process is
        # reaped, the watcher stops, and removal is confirmed (§6.6 item 9).
        auxiliary = [task for task in (growth_watcher, growth_wait) if task is not None]
        for task in auxiliary:
            task.cancel()
        await asyncio.gather(*auxiliary, return_exceptions=True)
        if wait_task is not None and not wait_task.done():
            await _docker_kill(container_name, timeout_seconds=DEFAULT_RUNNER_CONFIG.docker_kill_timeout_seconds)
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(wait_task, timeout=DEFAULT_RUNNER_CONFIG.docker_kill_timeout_seconds)
            if process is not None and process.returncode is None:
                process.kill()
        for drain in (stdout_task, stderr_task):
            if drain is not None and not drain.done():
                drain.cancel()
                await asyncio.gather(drain, return_exceptions=True)
        cleanup_confirmed = await _force_remove_container(
            container_name, timeout_seconds=DEFAULT_RUNNER_CONFIG.docker_kill_timeout_seconds
        )
        if not cleanup_confirmed:
            logger.error("Instrument Tool container removal could not be confirmed name=%s", container_name)
    return _ContainerResult(
        kind=kind,
        exit_code=exit_code,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        truncated=out_truncated or err_truncated,
        cleanup_confirmed=cleanup_confirmed,
        oom_killed=oom_killed,
    )


def _decode_tail(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Worker-thread ownership
#
# Cancelling the awaiting coroutine does not stop a thread. Every blocking
# step of a run therefore goes through `_run_in_worker`, which makes the owner
# (the coroutine) responsible for the worker until it has really returned:
#
#   1. on cancellation the cooperative `cancel` flag is set, so a snapshot
#      worker stops at its next checkpoint (no forced thread termination);
#   2. the owner then WAITS, uninterruptibly, for the worker to finish -- a
#      second or third cancellation only remembers that it must re-raise;
#   3. only then does `CancelledError` propagate, which lets the caller's
#      `finally` remove the scratch directory and lets the host admission
#      lease be released -- both strictly after the worker has stopped.
# ---------------------------------------------------------------------------


async def _run_in_worker(func: Callable[[], object], *, cancel: threading.Event | None = None):
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, func)
    try:
        # Shielded: cancelling the awaiting task must never cancel (and thereby
        # "complete") the future that stands for the still-running worker.
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        if cancel is not None:
            cancel.set()
        while not future.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({future})
        if not future.cancelled():
            future.exception()  # retrieve, so an exception after cancellation is not reported as unretrieved
        raise


# ---------------------------------------------------------------------------
# Short read-only container checks of the result (ADR Revision 6 §6.6 item 6,
# §6.21). Same image, same unprivileged user, `--network none`, `--read-only`
# root, the staged result mounted `:ro`; one fixed argv per run; each container
# is named by the same `craftcore-tool-<32 hex>` contract, so cancellation,
# force-removal and startup reconciliation need no new resource kind.
# ---------------------------------------------------------------------------


def _clip(text: str, limit: int = 1500) -> str:
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


async def _run_result_checks(
    definition: InstrumentToolDefinition, *, content: bytes, scratch_dir: Path, cancel: threading.Event
) -> str | None:
    """Runs the definition's result checks in order over `content`. Returns the
    first problem text (`step <name>: ...`) or None. Raises InstrumentToolError
    for an infrastructure failure (staging, unconfirmed container removal)."""
    spec = definition.spec
    limits = spec.result_check
    if not definition.result_checks or limits is None:
        return None
    check_dir = await _run_in_worker(
        functools.partial(write_check_input, scratch_dir, content, limits.file_name), cancel=cancel
    )
    in_container_path = f"{limits.container_dir}/{limits.file_name}"
    for check in definition.result_checks:
        name = tool_container_name(uuid.uuid4().hex)
        argv = _isolated_docker_run_argv(
            container_name=name,
            image_ref=spec.image_ref,
            network_mode=spec.network_mode,
            cpu_limit=limits.cpu_limit,
            memory_limit=limits.memory_limit,
            memory_swap=limits.memory_limit,
            pids_limit=limits.pids_limit,
            container_user=spec.container_user,
            mounts=[f"{check_dir}:{limits.container_dir}:ro"],
            workdir=limits.container_dir,
            container_env=limits.container_env,
            command=check.build_command(in_container_path),
            read_only_rootfs=True,
            tmpfs=limits.tmpfs,
        )
        outcome = await _supervise_container(
            argv,
            container_name=name,
            timeout_seconds=limits.timeout_seconds,
            log_tail_bytes=limits.output_tail_bytes,
            growth=None,
        )
        if not outcome.cleanup_confirmed:
            raise InstrumentToolError("cleanup_failed", "a result-check container removal could not be confirmed; no result is accepted.")
        stdout, stderr = _decode_tail(outcome.stdout_tail), _decode_tail(outcome.stderr_tail)
        if outcome.kind != "exited":
            return f"step {check.name}: did not finish within {limits.timeout_seconds:g} seconds.\n{_clip(stderr or stdout)}".rstrip()
        problem = check.evaluate(outcome.exit_code, stdout, stderr)
        if problem is not None:
            detail = _clip(stderr or stdout)
            return f"step {check.name}: {problem}" + (f"\n{detail}" if detail else "")
    return None


# ---------------------------------------------------------------------------
# The generic run
# ---------------------------------------------------------------------------


async def run_instrument_tool(
    definition: InstrumentToolDefinition, *, workspace_path: str, root: str, output: str,
    installation_toolchain: str | None = None,
) -> InstrumentToolOutcome:
    """Runs one Instrument Tool attempt end to end (§6.3/§6.6/§6.9/§6.13):
    validate -> admit -> preflight -> snapshot -> verify -> run -> collect ->
    cleanup. Every failure is a controlled `InstrumentToolOutcome` with
    status `error`/`timeout` and no content; nothing raises for an ordinary
    operational failure. Cancellation propagates after cleanup."""
    spec = definition.spec
    started_at = _utc_now_iso()
    selected_image = "" if installation_toolchain is not None and INSTALL_STATE_FILE_ENV in os.environ else spec.image_ref

    def failure(exc: InstrumentToolError, *, snapshot_digest: str | None = None) -> InstrumentToolOutcome:
        return InstrumentToolOutcome(
            status=exc.status,
            message=f"[{exc.code}] {exc.message}",
            started_at=started_at,
            finished_at=_utc_now_iso(),
            image=selected_image,
            input_snapshot_sha256=snapshot_digest,
        )

    try:
        # Lexical validation first, before any file-system access or slot.
        normalized_output = definition.validate_output(output)
        components = normalize_root(root, max_path_bytes=spec.snapshot_limits.max_path_bytes)
        if installation_toolchain is not None:
            reference, digest = toolchain_image(
                installation_toolchain,
                fallback_reference=spec.image_reference,
                fallback_digest=spec.image_digest,
            )
            spec = replace(spec, image_reference=reference, image_digest=digest)
            definition = replace(definition, spec=spec)
            selected_image = spec.image_ref
        if spec.network_mode != "none":
            raise InstrumentToolError(
                "network_mode_not_enabled", f"network mode {spec.network_mode!r} is not enabled for this Tool."
            )
        with _AdmissionSlot():
            return await _run_admitted(definition, workspace_path, components, normalized_output, started_at)
    except InstrumentToolError as exc:
        return failure(exc)
    except InstallationConfigurationError as exc:
        return failure(InstrumentToolError("toolchain_unavailable", str(exc)))


async def _run_admitted(
    definition: InstrumentToolDefinition,
    workspace_path: str,
    components: tuple[str, ...],
    output: str,
    started_at: str,
) -> InstrumentToolOutcome:
    spec = definition.spec
    snapshot_digest: str | None = None
    # §6.6 item 5: the free-resource thresholds are Tool Spec fields. A Spec
    # that sets none (`msi`) uses Build's shared defaults exactly as before.
    overrides: dict[str, int] = {}
    if spec.min_free_disk_bytes is not None:
        overrides["min_free_disk_bytes"] = spec.min_free_disk_bytes
    if spec.min_available_ram_bytes is not None:
        overrides["min_available_ram_bytes"] = spec.min_available_ram_bytes
    preflight = check_resource_preflight(replace(DEFAULT_RUNNER_CONFIG, **overrides) if overrides else DEFAULT_RUNNER_CONFIG)
    if not preflight.ok:
        raise InstrumentToolError("resource_precondition_failed", f"host resources are insufficient: {preflight.reason}")
    # §6.18 item 4 / §6.19 step 2: the Tool's read-only server inputs are
    # checked before any snapshot or container exists.
    if spec.readonly_mounts:
        await _run_in_worker(functools.partial(validate_readonly_mounts, spec))

    run_id = uuid.uuid4().hex
    container_name = tool_container_name(run_id)
    scratch_dir = TOOL_SCRATCH_ROOT / run_id
    # Set on cancellation so a snapshot worker stops at its next checkpoint.
    cancel = threading.Event()
    try:
        try:
            await _run_in_worker(functools.partial(_create_scratch_dir, run_id), cancel=cancel)
        except OSError as exc:
            raise InstrumentToolError("snapshot_io", f"the runner scratch directory could not be created: {exc.strerror or exc}") from None
        if spec.home_container_path is not None:
            await _run_in_worker(functools.partial(prepare_home, scratch_dir, spec), cancel=cancel)
        snapshot = await _run_in_worker(
            functools.partial(
                materialize_snapshot,
                workspace_path=workspace_path,
                root_components=components,
                spec=spec,
                scratch_dir=scratch_dir,
                cancel=cancel,
            ),
            cancel=cancel,
        )
        snapshot_digest = snapshot.digest

        conflict = output_conflicts_with_snapshot(
            snapshot.entries, output, case_insensitive=spec.case_insensitive_paths
        )
        if conflict is not None:
            raise InstrumentToolError("output_exists", conflict)

        command = definition.build_command(snapshot.entries, output)
        await _run_in_worker(functools.partial(verify_materialized_tree, snapshot, spec, cancel), cancel=cancel)

        result = await _run_container(spec, container_name=container_name, tree_dir=snapshot.tree_dir, command=command)
        stdout_tail = _decode_tail(result.stdout_tail)
        stderr_tail = _decode_tail(result.stderr_tail)
        if not result.cleanup_confirmed:
            raise InstrumentToolError("cleanup_failed", "the container removal could not be confirmed; no result is accepted.")
        if result.kind == "timeout":
            return _outcome_error(
                definition, started_at, snapshot_digest, f"[timeout] the tool exceeded the {spec.timeout_seconds:g}-second limit.",
                result, stdout_tail, stderr_tail, status="timeout",
            )
        if result.kind == "tree_limit":
            return _outcome_error(
                definition, started_at, snapshot_digest,
                f"[tree_limit] the working tree grew beyond the {spec.tree_max_bytes}-byte limit; the tool was stopped.",
                result, stdout_tail, stderr_tail,
            )
        if result.oom_killed:
            # Docker's own OOMKilled flag, not the output text (§6.21). Fail
            # closed regardless of the exit code: a build in which the kernel
            # killed a process is not accepted.
            return _outcome_error(
                definition, started_at, snapshot_digest,
                f"[oom] the container exceeded its {spec.memory_limit} memory limit and a process was killed by the kernel; no result is accepted.",
                result, stdout_tail, stderr_tail,
            )
        if result.exit_code != 0:
            message = f"[tool_failed] the tool exited with code {result.exit_code}."
            if definition.describe_failure is not None:
                explanation = definition.describe_failure(stdout_tail, stderr_tail)
                if explanation:
                    message = f"{message}\n{explanation}"
            return _outcome_error(definition, started_at, snapshot_digest, message, result, stdout_tail, stderr_tail)

        try:
            content, result_sha256 = await _run_in_worker(
                functools.partial(read_result_file, snapshot.tree_dir, output, max_bytes=spec.result_max_bytes),
                cancel=cancel,
            )
        except InstrumentToolError as exc:
            return _outcome_error(
                definition, started_at, snapshot_digest, f"[{exc.code}] {exc.message}", result, stdout_tail, stderr_tail
            )
        problem = definition.validate_result(content)
        if problem is None and definition.result_checks:
            problem = await _run_result_checks(definition, content=content, scratch_dir=scratch_dir, cancel=cancel)
        if problem is not None:
            return _outcome_error(
                definition, started_at, snapshot_digest, f"[{definition.result_failure_code}] {problem}",
                result, stdout_tail, stderr_tail,
            )
        return InstrumentToolOutcome(
            status="ok",
            message=f"Built {output} ({len(content)} bytes, sha256 {result_sha256}).",
            started_at=started_at,
            finished_at=_utc_now_iso(),
            image=spec.image_ref,
            exit_code=result.exit_code,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            truncated=result.truncated,
            content=content,
            input_snapshot_sha256=snapshot_digest,
            result_sha256=result_sha256,
            output=output,
        )
    except InstrumentToolError as exc:
        return InstrumentToolOutcome(
            status=exc.status,
            message=f"[{exc.code}] {exc.message}",
            started_at=started_at,
            finished_at=_utc_now_iso(),
            image=spec.image_ref,
            input_snapshot_sha256=snapshot_digest,
        )
    finally:
        # §6.6 item 9: the snapshot, working tree and container output are
        # destroyed after every run -- success, error, timeout, cancellation.
        # Every worker above has already terminated (`_run_in_worker` waits for
        # it before it lets a cancellation propagate), so nothing can still be
        # writing into `scratch_dir`; removal itself is also waited for. The
        # host admission lease is released only after this block returns.
        await _run_in_worker(functools.partial(shutil.rmtree, scratch_dir, True))
        if scratch_dir.exists():
            logger.error("Instrument Tool scratch directory could not be fully removed path=%s", scratch_dir)


def _outcome_error(
    definition: InstrumentToolDefinition,
    started_at: str,
    snapshot_digest: str | None,
    message: str,
    result: _ContainerResult,
    stdout_tail: str,
    stderr_tail: str,
    *,
    status: Literal["error", "timeout"] = "error",
) -> InstrumentToolOutcome:
    return InstrumentToolOutcome(
        status=status,
        message=message,
        started_at=started_at,
        finished_at=_utc_now_iso(),
        image=definition.spec.image_ref,
        exit_code=result.exit_code,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        truncated=result.truncated,
        input_snapshot_sha256=snapshot_digest,
    )


# ---------------------------------------------------------------------------
# Startup reconciliation (§6.6 item 9: residue after a backend crash)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolResidueReport:
    removed_containers: tuple[str, ...] = ()
    removed_scratch_dirs: tuple[str, ...] = ()


async def _list_tool_container_names(*, timeout_seconds: float = 10.0) -> list[str]:
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "ps",
            "-a",
            "--filter",
            f"name=^{TOOL_CONTAINER_NAME_PREFIX}",
            "--format",
            "{{.Names}}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return []
    try:
        stdout_bytes, _ = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return []
    return [line for line in stdout_bytes.decode("utf-8", errors="replace").splitlines() if line.strip()]


async def reconcile_isolated_tool_residue() -> ToolResidueReport:
    """Called once at backend startup, before any run can be admitted: no
    Instrument Tool run can be legitimately active in a freshly started
    process, so every container named EXACTLY `craftcore-tool-<32 lowercase
    hex>` and every scratch directory named by such a run id under
    `storage/tool_scratch` is residue of a crashed run and is removed. The
    prefix alone never establishes ownership (a `craftcore-tool-test` or any
    other name is someone else's and is left alone); Build's namespace is
    never touched."""
    removed_containers: list[str] = []
    for name in await _list_tool_container_names():
        if not is_owned_tool_container_name(name):
            continue
        if await _force_remove_container(name, timeout_seconds=DEFAULT_RUNNER_CONFIG.docker_kill_timeout_seconds):
            removed_containers.append(name)

    removed_scratch: list[str] = []
    if TOOL_SCRATCH_ROOT.is_dir():
        for entry in TOOL_SCRATCH_ROOT.iterdir():
            if entry.is_symlink() or not entry.is_dir() or not _RUN_ID_RE.fullmatch(entry.name):
                continue
            await asyncio.to_thread(shutil.rmtree, entry, True)
            removed_scratch.append(str(entry))
    return ToolResidueReport(removed_containers=tuple(removed_containers), removed_scratch_dirs=tuple(removed_scratch))
