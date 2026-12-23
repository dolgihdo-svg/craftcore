"""Artifacts: workspace-scoped outputs an agent explicitly declares it
produced during a chat run (Artifacts Foundation Phase 1).

Domain model (see docs/decisions/artifacts-foundation-adr.md):

- Artifacts are physically owned by the Workspace, exactly like Workspace
  Memory (workspace_memory_store.py) — stored at
  <workspace_path>/.artifacts/, resolved server-side from
  (project_id, workspace_id) via ProjectStore.get_workspace(), never from a
  client-supplied path. This is what lets an artifact be referenced from,
  and reused across, more than one chat in the same workspace.
- An Assistant Message only ever stores a reference (ArtifactReference: id
  + display fields) — never these bytes, never this manifest entry
  directly. See models.ArtifactReference and chat_store.py.
- Artifacts are a separate Supporting Entity from Workspace Memory: this
  module never imports workspace_memory_store.py, and the reverse is also
  true. The only sanctioned Artifact -> Memory transition ("Save to
  Memory") is orchestrated one level up, in main.py, by reading an
  artifact's bytes here and handing them to WorkspaceMemoryStore.save_files
  unchanged — this store has no knowledge that Memory exists.

Phase 1 is deliberately narrow, mirroring Workspace Memory Phase 1's own
non-goals: no TTL, no automatic cleanup, no versioning, no cascade-delete
when the producing chat is deleted (an artifact is not nested inside its
chat; it lives at the workspace level until someone explicitly acts on it).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator, Literal

from .models import (
    ArtifactMetadata,
    ArtifactProducedBy,
    BuildArtifactProvenance,
    BuildProducedBy,
    RunReportProvenance,
    ToolArtifactProvenance,
)
from .path_safety import is_path_inside_directory, sanitize_filename

logger = logging.getLogger("ai_platform.artifact_store")

ARTIFACTS_DIR_NAME = ".artifacts"
MANIFEST_FILENAME = ".manifest.json"
# The same-directory temporary a replacement manifest is prepared in (same
# filesystem => atomic rename). A stale one is never read as a manifest.
MANIFEST_TMP_FILENAME = ".manifest.json.tmp"

# Process-wide serialization of every manifest read-modify-write (Build ADR
# §6.26 R7 / Artifacts ADR §12.2 item 5). It is a `threading` lock -- NOT an
# `asyncio.Lock` -- because Build finalization runs the synchronous
# ArtifactStore calls in worker threads (`asyncio.to_thread`) while the
# existing callers still run on the event-loop thread: only a thread lock
# excludes both. It is deliberately per-process (module level, shared by every
# `ArtifactStore` instance): the accepted topology is ONE backend process; a
# multi-process backend would need an architecture review (§6.26.13), not a
# distributed lock here. Re-entrant so the private helpers may compose.
_MANIFEST_MUTATION_LOCK = threading.RLock()

# Generous cap for arbitrary agent output: artifacts are not just images,
# and are never handed to an agent as a command-line argument, so no
# image-style magic-byte verification is needed here either.
MAX_ARTIFACT_BYTES = 220 * 1024 * 1024


# Build Infrastructure — Foundation ADR §6.13.1 (BIF-03): the exact set of
# `ArtifactProducedBy` fields that existed BEFORE `producer_kind` was
# introduced -- confirmed against the pre-ADR model in git history
# (`git show HEAD:apps/server/app/models.py`, the commit this ADR's
# implementation started from), not guessed: `project_id`, `workspace_id`,
# `chat_id` (required), `message_id`, `run_id`, `agent_id` (optional). A
# legacy manifest entry is normalized only when its `produced_by` has
# EXACTLY this key set -- no more, no fewer (Implementation Review IR-01:
# a payload with all of these PLUS an extra, build-like key such as
# `build_job_id` is not this shape, and must not be normalized as Chat).
_LEGACY_PRODUCED_BY_REQUIRED_STRING_FIELDS = ("project_id", "workspace_id", "chat_id")
_LEGACY_PRODUCED_BY_OPTIONAL_STRING_OR_NULL_FIELDS = ("message_id", "run_id", "agent_id")
_LEGACY_PRODUCED_BY_ALLOWED_FIELDS = frozenset(
    _LEGACY_PRODUCED_BY_REQUIRED_STRING_FIELDS + _LEGACY_PRODUCED_BY_OPTIONAL_STRING_OR_NULL_FIELDS
)


def _normalize_legacy_produced_by(item: dict) -> dict:
    """Build Infrastructure — Foundation ADR §6.13.1 (BIF-03): normalize a
    legacy (pre-`producer_kind`) `produced_by` block to an explicit
    `producer_kind="chat"` BEFORE typed (discriminated-union) validation,
    so an existing on-disk Artifact manifest -- written before this field
    existed -- stays readable and stays visible in list/read projections,
    with no manifest rewrite required.

    Deliberately narrow (§6.13.1 "Границы этого правила"), tightened by
    Implementation Review finding IR-01:

    - only applies when `produced_by` is present, is a dict, and has no
      `producer_kind` key at all;
    - only applies when `produced_by`'s key set is a subset of EXACTLY
      the pre-ADR `ArtifactProducedBy` fields
      (`_LEGACY_PRODUCED_BY_ALLOWED_FIELDS`) -- a single extra key of any
      kind (a build-like `build_job_id`, or any other unrelated/future
      key) means this is NOT the legacy Chat shape, and the payload is
      left untouched rather than normalized (IR-01: previously only the
      three required fields were checked for presence, so a payload that
      happened to ALSO carry `build_job_id` was wrongly accepted as
      legacy Chat -- unknown fields are never silently discarded to make
      a payload fit);
    - only applies when the three required fields (`project_id`,
      `workspace_id`, `chat_id`) are all non-empty strings, and any of
      the three optional fields present (`message_id`, `run_id`,
      `agent_id`) is either `None` or a string -- never a partial or
      malformed payload (missing `chat_id`, wrong types, etc.), which is
      left untouched and falls through to ordinary discriminated-union
      validation (i.e. it fails closed, the same as any other malformed
      manifest entry always has);
    - never applied when `producer_kind` is already present (explicit
      "build" or "chat" producers, and any other explicit value, are
      passed through unchanged -- an unrecognized explicit value fails
      closed at typed validation, it is never defaulted here);
    - never invents a `chat_id` for a Build producer -- this function only
      ever adds `producer_kind="chat"` to a payload that already looks
      exactly like a legacy Chat producer, and never to one that also
      carries any build-related or otherwise unrecognized field.

    Returns a new dict when normalization applies (the input `item` is
    never mutated in place); returns `item` unchanged otherwise.
    """
    produced_by = item.get("produced_by")
    if not isinstance(produced_by, dict) or "producer_kind" in produced_by:
        return item

    if not set(produced_by.keys()) <= _LEGACY_PRODUCED_BY_ALLOWED_FIELDS:
        return item

    for field in _LEGACY_PRODUCED_BY_REQUIRED_STRING_FIELDS:
        value = produced_by.get(field)
        if not isinstance(value, str) or not value:
            return item

    for field in _LEGACY_PRODUCED_BY_OPTIONAL_STRING_OR_NULL_FIELDS:
        if field in produced_by and produced_by[field] is not None and not isinstance(produced_by[field], str):
            return item

    return {**item, "produced_by": {**produced_by, "producer_kind": "chat"}}


class ArtifactError(Exception):
    """Raised when registering an artifact is rejected (unsafe name, too large)."""


class ArtifactNotFoundError(Exception):
    """Raised when an artifact id does not exist in the given workspace."""


class ArtifactIdentityConflictError(ArtifactError):
    """A trusted predetermined-id registration was refused BEFORE anything was
    written because the id already has a manifest entry or a physical
    leftover (Artifacts ADR §12.2 item 1). Nothing of this call exists on
    disk, so a caller must not "compensate" by removing what it did not
    create."""


class ArtifactOwnershipError(ArtifactError):
    """An id-scoped removal found a manifest entry for the id that the
    caller's Build Job does not own (Build ADR §6.26 R5). Nothing was
    mutated."""


# -- durability seams --------------------------------------------------------
# Module-level so a test can record their order or inject a failure at exactly
# one barrier (Build ADR §6.26.11). Each one only delegates to the OS.


def _flush_handle(handle) -> None:
    handle.flush()


def _fsync_fd(fd: int) -> None:
    os.fsync(fd)


def _atomic_replace(source: Path, destination: Path) -> None:
    os.replace(source, destination)


def _fsync_existing_file(path: Path) -> None:
    # O_NONBLOCK + the regular-file check below: a FIFO substituted at `path`
    # can neither be followed (O_NOFOLLOW) nor block the backend on open.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ArtifactError("Refusing to fsync an object that is not a regular file.")
        _fsync_fd(fd)
    finally:
        os.close(fd)


def _is_pinned_fd_path(path: Path) -> bool:
    """True for this process's own `/proc/self/fd/<n>` magic link yielded by
    `_pinned_artifacts_dir` (a symlink by construction, so `O_NOFOLLOW` cannot
    be used to open it; it can only name a descriptor this process holds)."""
    text = str(path)
    return text.startswith("/proc/self/fd/") and text[len("/proc/self/fd/"):].isdigit()


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    if not _is_pinned_fd_path(path):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        _fsync_fd(fd)
    finally:
        os.close(fd)


def _open_for_write(path: Path, *, exclusive: bool) -> int:
    """Opens `path` for writing without following a symlink. `exclusive` creates
    it atomically and refuses an existing path (`FileExistsError`) -- which is
    also how a physical path is RESERVED: once this returns, the name exists and
    no other registration may claim it; otherwise the file is truncated."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    flags |= os.O_EXCL if exclusive else os.O_TRUNC
    # O_NONBLOCK: opening a FIFO write-only never blocks the backend (without a
    # reader it fails with ENXIO; with one it opens, and the fstat below refuses
    # it). It is a no-op for the regular files this helper is meant for.
    fd = os.open(path, flags | os.O_NONBLOCK, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ArtifactError("Refusing to write to an object that is not a regular file.")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_open_fd(fd: int, data: bytes, *, sync: bool) -> None:
    """Writes `data` to an already opened descriptor and closes it. With `sync`
    the runtime buffers are flushed and the file is fsynced before returning
    (R2′ steps 2-3 / 5-6)."""
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        if sync:
            _flush_handle(handle)
            _fsync_fd(handle.fileno())


def _write_file(path: Path, data: bytes, *, exclusive: bool, sync: bool) -> None:
    _write_open_fd(_open_for_write(path, exclusive=exclusive), data, sync=sync)


_PINNED_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


@contextmanager
def _pinned_artifacts_dir(
    workspace_root: Path, *, create: bool, on_unsafe: Literal["raise", "none"] = "raise"
) -> Iterator[Path | None]:
    """Pin `<workspace_root>/.artifacts` by DESCRIPTOR, without following a
    symlink, and yield a path that addresses exactly that pinned directory.
    Used by EVERY ArtifactStore operation that reads or writes canonical
    content or the manifest.

    `.artifacts` is opened relative to the Workspace root descriptor with
    `O_NOFOLLOW | O_DIRECTORY` (creating it first when `create` is set), so a
    symlink -- dangling or not --, a regular file, a FIFO or any other object
    is refused BEFORE anything is created, read or written: `on_unsafe="raise"`
    raises `ArtifactError`; `on_unsafe="none"` (the public read accessors)
    logs and yields `None`, i.e. "nothing readable here", so list/get/read never
    follow it and the HTTP endpoints keep their existing not-found handling. The
    later file operations cannot be redirected by a path substituted afterwards:
    they go through the pinned directory itself. The yielded path is
    `/proc/self/fd/<n>`; the kernel resolves that magic link to the pinned
    directory inode and every child below it is a single final-component lookup
    (the `O_NOFOLLOW` open helpers then refuse a symlink at that last
    component). This keeps the store's module-level seams (`_open_for_write`,
    `_atomic_replace`, ...) and its path-based call shapes unchanged. It needs a
    Linux procfs and fails closed (an `OSError` from `open`) without one. With
    `create` unset and no `.artifacts` (or no Workspace directory), yields
    `None`. The Workspace root is the backend's own registered path and is opened
    normally (created first, as before, when `create` is set and it is missing).
    """
    if create:
        workspace_root.mkdir(parents=True, exist_ok=True)
    try:
        root_fd = os.open(workspace_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    except (FileNotFoundError, NotADirectoryError):
        if create:
            raise
        yield None
        return
    try:
        if create:
            try:
                os.mkdir(ARTIFACTS_DIR_NAME, dir_fd=root_fd)
            except FileExistsError:
                pass  # a real directory or an unsafe object -- the no-follow open decides
        try:
            artifacts_fd = os.open(ARTIFACTS_DIR_NAME, _PINNED_DIR_FLAGS, dir_fd=root_fd)
        except FileNotFoundError:
            yield None
            return
        except OSError as exc:
            if on_unsafe == "none":
                logger.warning("Artifact store: unsafe .artifacts treated as unreadable (%s)", type(exc).__name__)
                yield None
                return
            raise ArtifactError(
                "Refusing a symlinked or non-directory .artifacts directory; nothing was written."
            ) from exc
        try:
            yield Path(f"/proc/self/fd/{artifacts_fd}")
        finally:
            os.close(artifacts_fd)
    finally:
        os.close(root_fd)


def _read_manifest_text_strict(manifest_path: Path) -> str | None:
    """The manifest text, or None when absent. Opened without following a
    symlink and only if it is a regular file; anything else (symlink -- also
    dangling --, FIFO, directory, ...) raises `ArtifactError` instead of being
    read or later replaced."""
    try:
        fd = os.open(
            manifest_path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0),
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ArtifactError("Refusing an unsafe Artifact manifest (a symlink or unreadable object).") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ArtifactError("Refusing an unsafe Artifact manifest (not a regular file).")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8")


def _require_absent_or_regular(path: Path, what: str) -> bool:
    """True when `path` exists as a regular file, False when absent; any other
    object (symlink, FIFO, directory, device) raises `ArtifactError` so it is
    neither opened (a FIFO would block) nor overwritten."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ArtifactError(f"Refusing to write over {what}: it is not a regular file.")
    return True


def _read_regular_file_nofollow(path: Path) -> bytes | None:
    """The bytes of `path`, opened without following a symlink and only if it is
    a regular file; None when it is absent, a symlink (also dangling), a FIFO,
    a directory or any other object. Never blocks (`O_NONBLOCK`)."""
    try:
        fd = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _canonical_artifact_id(artifact_id: str) -> str:
    """The trusted predetermined id must be a canonical (lower-case, hyphenated)
    UUID: it becomes a physical-name component, so nothing else is accepted."""
    try:
        parsed = uuid.UUID(artifact_id)
    except (ValueError, AttributeError, TypeError):
        raise ArtifactError("A predetermined Artifact id must be a UUID.") from None
    if str(parsed) != artifact_id:
        raise ArtifactError("A predetermined Artifact id must be a canonical lower-case UUID.")
    return artifact_id


_BUILD_PACKAGE_NAME_PREFIX = "build-package-"
_BUILD_PACKAGE_NAME_SUFFIX = ".bin"


def is_build_package_stored_filename(name: str) -> bool:
    """True ONLY for the exact server-derived trusted Build package physical name,
    `build-package-<canonical lower-case UUID>.bin` -- the reserved namespace of
    `build_package_stored_filename()`. A lookalike (`build-package-notes.bin`,
    an upper-case or un-hyphenated id, an extra suffix such as the `-2` a
    deduplicated legacy name gets) is an ordinary name and is NOT protected."""
    if not (name.startswith(_BUILD_PACKAGE_NAME_PREFIX) and name.endswith(_BUILD_PACKAGE_NAME_SUFFIX)):
        return False
    candidate = name[len(_BUILD_PACKAGE_NAME_PREFIX) : -len(_BUILD_PACKAGE_NAME_SUFFIX)]
    try:
        return str(uuid.UUID(candidate)) == candidate
    except ValueError:
        return False


def build_package_stored_filename(artifact_id: str) -> str:
    """The server-derived, id-bearing physical name of a trusted predetermined-id
    Artifact (Artifacts ADR §12.2 item 2): the full id is an exact component and
    the whole name is a function of the id ALONE, so a durable id locates the
    file and no display filename (agent/user-influenced metadata) is involved."""
    return f"build-package-{_canonical_artifact_id(artifact_id)}.bin"


_RUN_REPORT_NAME_PREFIX = "run-report-"
_RUN_REPORT_NAME_SUFFIX = ".md"


def is_run_report_stored_filename(name: str) -> bool:
    """True ONLY for the exact server-derived Run final-report physical name,
    `run-report-<canonical lower-case UUID>.md` -- the reserved namespace of
    `run_report_stored_filename()` (Run Completion Contract ADR SS11.1). A
    lookalike (`run-report-notes.md`, an upper-case id, an extra suffix) is an
    ordinary name and is NOT protected."""
    if not (name.startswith(_RUN_REPORT_NAME_PREFIX) and name.endswith(_RUN_REPORT_NAME_SUFFIX)):
        return False
    candidate = name[len(_RUN_REPORT_NAME_PREFIX) : -len(_RUN_REPORT_NAME_SUFFIX)]
    try:
        return str(uuid.UUID(candidate)) == candidate
    except ValueError:
        return False


def run_report_stored_filename(artifact_id: str) -> str:
    """The server-derived, id-bearing physical name of a Run's canonical final
    report: a function of the (deterministic) id ALONE, never of any agent- or
    user-influenced display name."""
    return f"{_RUN_REPORT_NAME_PREFIX}{_canonical_artifact_id(artifact_id)}{_RUN_REPORT_NAME_SUFFIX}"


def _is_reserved_stored_filename(name: str) -> bool:
    return is_build_package_stored_filename(name) or is_run_report_stored_filename(name)


@dataclass(frozen=True)
class BuildArtifactInspection:
    """Identity-scoped, serialized look at what exists for ONE predetermined id
    (Build ADR §6.26 R5′ item 5 / R4). Produced without scanning `.artifacts/`:
    it reads the canonical manifest (an ordinary read) and `lstat`s exactly the
    server-derived path."""

    directory_exists: bool
    manifest_exists: bool
    manifest_readable: bool
    entry_present: bool  # a raw manifest entry carries this id (valid or not)
    entry: ArtifactMetadata | None  # that entry, when it passes typed validation
    entry_owned_by_job: bool  # every entry with this id is a Build entry of the given Job
    path_claimed_by_other: bool  # a manifest entry with ANOTHER id names this id's physical path as its own
    physical: Literal["absent", "file", "other"]
    other_job_artifact_ids: tuple[str, ...]  # entries attributed to the Job under a different id


@dataclass(frozen=True)
class IdScopedRemoval:
    """What one durable id-scoped removal actually did (evidence, not a status)."""

    pristine_absence: bool  # B1: nothing existed, nothing was mutated, nothing was fsynced
    entry_removed: bool
    file_removed: bool
    anchors_confirmed: tuple[str, ...]  # B2: the existing anchors that were fsynced ("manifest", "artifacts_dir")


@dataclass(frozen=True)
class BoundedCanonicalRead:
    """Outcome of `ArtifactStore.read_bytes_bounded`: metadata and bytes that
    were selected and read inside ONE descriptor-pinned `.artifacts`.

    `status`: "ok" (`metadata`, `content` set); "missing" (no such Artifact in
    this Workspace, or no readable `.artifacts`/manifest/file); "unsafe" (the
    canonical object is a symlink, FIFO, directory or other non-regular
    object, or its stored name is not a bare basename); "too_large" (it, or
    its size, exceeds `max_bytes`; `size` is the observed size when known).
    No filesystem path or descriptor is ever part of the result.
    """

    status: Literal["ok", "missing", "unsafe", "too_large"]
    metadata: ArtifactMetadata | None = None
    content: bytes | None = None
    size: int | None = None


class ArtifactStore:
    """Reads/writes a single workspace's .artifacts/ directory at a time.

    Stateless across calls, exactly like WorkspaceMemoryStore: every method
    takes workspace_path explicitly, resolved server-side by the caller
    (ProjectStore.get_workspace()) — this store never accepts or trusts a
    client-supplied path.
    """

    def artifacts_dir(self, workspace_path: str) -> Path:
        return Path(workspace_path).expanduser().resolve() / ARTIFACTS_DIR_NAME

    def _pinned_for_read(self, workspace_path: str):
        """Pinned `.artifacts` for the public readers: an unsafe one is treated
        as unreadable (None), never followed."""
        return _pinned_artifacts_dir(Path(workspace_path).expanduser().resolve(), create=False, on_unsafe="none")

    def _read_manifest_for_read(self, artifacts_dir: Path) -> list[ArtifactMetadata]:
        try:
            return self._read_manifest(artifacts_dir, strict=True)
        except ArtifactError:
            logger.warning("Artifact store: unsafe manifest treated as unreadable")
            return []

    def list_artifacts(self, workspace_path: str) -> list[ArtifactMetadata]:
        with self._pinned_for_read(workspace_path) as artifacts_dir:
            if artifacts_dir is None:
                return []
            return self._read_manifest_for_read(artifacts_dir)

    def get_artifact(self, workspace_path: str, artifact_id: str) -> ArtifactMetadata | None:
        for artifact in self.list_artifacts(workspace_path):
            if artifact.id == artifact_id:
                return artifact
        return None

    def read_bytes(self, workspace_path: str, artifact_id: str) -> tuple[ArtifactMetadata, bytes]:
        """Resolve an artifact id to its metadata and file contents.

        Everything happens against ONE descriptor-pinned `.artifacts` (a
        symlinked/unsafe one is "not found", never followed). The physical name
        is re-derived only from the manifest's own stored_filename and must be a
        bare basename (a manifest entry pointing elsewhere is "not found"); the
        file is opened without following a symlink and only if it is a regular
        file, so containment is a property of the verified directory, not of an
        already-resolved path.
        """
        with self._pinned_for_read(workspace_path) as artifacts_dir:
            if artifacts_dir is None:
                raise ArtifactNotFoundError(artifact_id)
            artifact = next(
                (item for item in self._read_manifest_for_read(artifacts_dir) if item.id == artifact_id), None
            )
            if artifact is None:
                raise ArtifactNotFoundError(artifact_id)
            name = artifact.stored_filename
            if not name or name in (".", "..") or name != Path(name).name:
                raise ArtifactNotFoundError(artifact_id)
            content = _read_regular_file_nofollow(artifacts_dir / name)
            if content is None:
                raise ArtifactNotFoundError(artifact_id)
            return artifact, content

    def read_bytes_bounded(self, workspace_path: str, artifact_id: str, *, max_bytes: int) -> BoundedCanonicalRead:
        """Bounded canonical read for consumers that copy Artifact bytes (Artifact
        Inputs), with metadata selection and the content read inside ONE
        descriptor-pinned `.artifacts`.

        Unlike `get_artifact()` followed by a path-based open, nothing is
        reconstructed from a Workspace pathname after the lookup: the manifest is
        read and the canonical file opened (`O_NOFOLLOW | O_NONBLOCK`) through the
        same pinned directory, so a `.artifacts` substituted after validation
        cannot redirect the read. The file must be a regular file (checked with
        `fstat` on the SAME descriptor); at most `max_bytes` (+1, to detect growth)
        are read, so memory is bounded by the caller's budget, not by the file.
        Failures are explicit statuses and are never raised for unsafe objects.
        """
        nofollow = getattr(os, "O_NOFOLLOW", None)
        with self._pinned_for_read(workspace_path) as artifacts_dir:
            if artifacts_dir is None:
                return BoundedCanonicalRead("missing")
            artifact = next(
                (item for item in self._read_manifest_for_read(artifacts_dir) if item.id == artifact_id), None
            )
            if artifact is None:
                return BoundedCanonicalRead("missing")
            name = artifact.stored_filename
            if not name or name in (".", "..") or name != Path(name).name:
                return BoundedCanonicalRead("unsafe", artifact)
            if nofollow is None:  # fail closed rather than open without symlink protection
                return BoundedCanonicalRead("unsafe", artifact)
            try:
                fd = os.open(artifacts_dir / name, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | nofollow)
            except FileNotFoundError:
                return BoundedCanonicalRead("missing", artifact)
            except OSError:
                return BoundedCanonicalRead("unsafe", artifact)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return BoundedCanonicalRead("unsafe", artifact)
                if info.st_size > max_bytes:
                    return BoundedCanonicalRead("too_large", artifact, size=info.st_size)
                chunks: list[bytes] = []
                remaining = max_bytes + 1
                while remaining > 0:
                    chunk = os.read(fd, min(64 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                content = b"".join(chunks)
            finally:
                os.close(fd)
            if len(content) > max_bytes:
                return BoundedCanonicalRead("too_large", artifact, size=len(content))
            return BoundedCanonicalRead("ok", artifact, content, len(content))

    def register_artifact(
        self,
        workspace_path: str,
        *,
        filename: str,
        mime_type: str,
        content: bytes,
        produced_by: ArtifactProducedBy | BuildProducedBy,
        build_provenance: BuildArtifactProvenance | None = None,
        tool_provenance: ToolArtifactProvenance | None = None,
    ) -> ArtifactMetadata:
        """Write `content` under this workspace's .artifacts/ and record it.

        Unlike Workspace Memory's upload (a human typing a filename once),
        an artifact is produced by an execution pipeline and a name
        collision is an expected, not exceptional, case (the same agent may
        legitimately produce "logo_v1.png" across two different runs) — so
        this deduplicates the on-disk name instead of rejecting the whole
        registration.

        `produced_by` now also accepts `BuildProducedBy` (Build
        Infrastructure — Foundation ADR §6.13.1) — every existing caller
        passing `ArtifactProducedBy` is unaffected. `build_provenance` is
        additive and `None` for every non-build producer (§6.13.2); no
        Phase 1 caller passes it yet (there is no Build Executor Runner to
        produce real provenance), but the parameter exists so the future
        Build Job finalization step (§6.16, Phase 5) can register a
        provenance-carrying Artifact through this same, single entry
        point rather than a second one.

        `tool_provenance` (Agent-Driven Project Build Execution ADR §6.10) is
        likewise additive and `None` for every existing caller; it is stored
        in the same manifest entry, and `ArtifactMetadata` itself refuses it
        for a non-chat producer or together with `build_provenance`.
        """
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ArtifactError(
                f"{filename!r} is too large ({len(content)} bytes; limit is {MAX_ARTIFACT_BYTES})."
            )

        safe_filename = sanitize_filename(filename)
        if not safe_filename:
            raise ArtifactError(f"Unsafe or empty filename: {filename!r}.")

        # `.artifacts` is pinned by descriptor without following a symlink
        # (`_pinned_artifacts_dir`): an unsafe `.artifacts` raises BEFORE any
        # directory, content or manifest write, and every write below goes
        # through that pinned directory, never through the workspace path.
        with _pinned_artifacts_dir(Path(workspace_path).expanduser().resolve(), create=True) as artifacts_dir:
            # R7: the whole read-modify-write is one critical section (see
            # `_MANIFEST_MUTATION_LOCK`); behavior for the caller is unchanged.
            with _MANIFEST_MUTATION_LOCK:
                existing = self._read_manifest(artifacts_dir, strict=True)
                blocked_filenames = {artifact.stored_filename for artifact in existing}

                # Historical semantics for every ORDINARY name: deduplication is by
                # manifest entries only, and the write replaces whatever unmanifested
                # file sits there (no new orphan policy). The ONE exception is the
                # reserved trusted Build package namespace: an unmanifested physical
                # object there is a trusted predetermined-id registration in its
                # manifest gap (or its residue), which legacy registration must never
                # claim or overwrite (Build ADR §6.26 R2/R5). Such a name is treated as
                # taken -- the caller gets the usual `-2` -- and, as a backstop, the
                # write into that namespace is exclusive.
                stored_filename = _deduplicate_filename(
                    safe_filename,
                    blocked_filenames,
                    exists=lambda name: _is_reserved_stored_filename(name) and os.path.lexists(artifacts_dir / name),
                )
                # `safe_filename` is a bare sanitized basename (plus a numeric
                # suffix), so the destination is a single child of the pinned directory.
                if stored_filename != Path(stored_filename).name or stored_filename in ("", ".", ".."):
                    raise ArtifactError(f"Rejected unsafe destination for {filename!r}.")
                destination = artifacts_dir / stored_filename

                created_content = False
                try:
                    if _is_reserved_stored_filename(stored_filename):
                        try:
                            _write_file(destination, content, exclusive=True, sync=False)
                        except FileExistsError:
                            # Not ours: someone else's reservation. Never rolled back.
                            raise ArtifactError(
                                f"Refusing to overwrite a reserved Artifact path for {filename!r}."
                            ) from None
                        except BaseException:
                            created_content = True  # the exclusive create succeeded; the write did not
                            raise
                        created_content = True
                    else:
                        # An unmanifested regular file is replaced (historical orphan
                        # semantics); a symlink / FIFO / directory at that name is refused,
                        # never written through or blocked on.
                        existed = _require_absent_or_regular(destination, f"the Artifact path for {filename!r}")
                        # Set BEFORE the write: a write that fails after the file was
                        # created must still roll that new (partial) file back.
                        created_content = not existed
                        _write_file(destination, content, exclusive=False, sync=False)

                    artifact = ArtifactMetadata(
                        id=str(uuid.uuid4()),
                        filename=filename,
                        stored_filename=stored_filename,
                        mime_type=mime_type,
                        size=len(content),
                        created_at=datetime.now(UTC).isoformat(),
                        build_provenance=build_provenance,
                        tool_provenance=tool_provenance,
                        produced_by=produced_by,
                    )
                    self._write_manifest(artifacts_dir, [*existing, artifact])
                except BaseException:
                    # Rollback: a content file THIS call newly created is removed when
                    # the registration did not complete, so a failed registration leaves
                    # no unreferenced new file. An overwritten pre-existing orphan cannot
                    # be restored and is left as written. The manifest itself is only ever
                    # replaced atomically, so it is never left truncated.
                    if created_content:
                        try:
                            destination.unlink(missing_ok=True)
                        except OSError:
                            pass
                    raise
        return artifact

    def delete_artifact(self, workspace_path: str, artifact_id: str) -> bool:
        """Delete one artifact by id. Returns False if no such artifact exists.

        Mirrors WorkspaceMemoryStore.delete_document() exactly: the
        physical path is re-derived only from the manifest's own
        stored_filename (never a client-supplied path), containment is
        re-checked before unlinking, and deletion is missing-file-tolerant
        (`unlink(missing_ok=True)`) — metadata whose physical file is
        already gone is still removed from the manifest and this still
        returns True. This never scans the directory for orphan files: a
        physical file with no matching manifest entry is never touched.

        `destination` is deliberately left unresolved before `unlink()`
        (only `.resolve()`'d inline for the containment comparison), the
        same as WorkspaceMemoryStore.delete_document() — so that if
        stored_filename ever pointed to a symlink whose resolved target is
        still inside .artifacts/ (never produced by register_artifact(),
        which only ever writes plain bytes, but a manifest could in
        principle contain one), unlinking removes that symlink entry
        itself rather than the file it resolves to. If the resolved
        destination instead escapes .artifacts/ entirely (a malformed or
        malicious manifest entry), the containment check fails and
        unlink() is skipped outright — the external file is never touched
        — but the manifest entry is still removed below, the same
        tolerant-cleanup posture already established for a missing file.
        """
        # Same pinned, no-follow `.artifacts` as `register_artifact`: deleting
        # (and rewriting the manifest) through a substituted symlink is refused.
        with _pinned_artifacts_dir(Path(workspace_path).expanduser().resolve(), create=False) as artifacts_dir:
            if artifacts_dir is None:
                return False
            with _MANIFEST_MUTATION_LOCK:  # R7
                artifacts = self._read_manifest(artifacts_dir, strict=True)
                target = next((artifact for artifact in artifacts if artifact.id == artifact_id), None)
                if target is None:
                    return False

                destination = artifacts_dir / target.stored_filename
                if is_path_inside_directory(destination.resolve(), artifacts_dir.resolve()):
                    destination.unlink(missing_ok=True)

                remaining = [artifact for artifact in artifacts if artifact.id != artifact_id]
                self._write_manifest(artifacts_dir, remaining)
        return True

    def _read_manifest(self, artifacts_dir: Path, *, strict: bool = False) -> list[ArtifactMetadata]:
        """`strict` (used only by the legacy WRITE paths, which read the manifest
        right before rewriting it) additionally refuses a manifest that is a
        symlink or not a regular file instead of reading through it."""
        manifest_path = artifacts_dir / MANIFEST_FILENAME
        if strict:
            text = _read_manifest_text_strict(manifest_path)
            if text is None:
                return []
        else:
            if not manifest_path.exists():
                return []
            text = manifest_path.read_text(encoding="utf-8")

        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return []

        if not isinstance(raw, list):
            return []

        artifacts: list[ArtifactMetadata] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                artifacts.append(ArtifactMetadata.model_validate(_normalize_legacy_produced_by(item)))
            except ValueError:
                continue

        return artifacts

    def _write_manifest(self, artifacts_dir: Path, artifacts: list[ArtifactMetadata]) -> None:
        """The shared (non-Build) manifest write. Behavior-preserving for its
        callers (same content, no new failure they must handle beyond the
        OSError they already could get) but published by an atomic same-directory
        rename instead of an in-place truncate-and-write, so a reader in another
        thread -- Build finalization reads the manifest from worker threads --
        can never observe a torn manifest and mistake it for "no Artifacts"
        (§6.26.2 item 8). It deliberately adds NO fsync barrier: the durability
        protocol is the trusted predetermined-id path's (`_publish_manifest_
        durably`); other producers are not made to adopt it (Artifacts ADR
        §12.3)."""
        manifest_path = artifacts_dir / MANIFEST_FILENAME
        temporary = artifacts_dir / MANIFEST_TMP_FILENAME
        payload = [artifact.model_dump() for artifact in artifacts]
        # A stale temporary must be a plain file (or absent): a symlink / FIFO
        # there is refused rather than written through or blocked on. A failed
        # write or rename removes the temporary again.
        _require_absent_or_regular(temporary, "the manifest temporary")
        try:
            _write_file(temporary, json.dumps(payload, indent=2).encode("utf-8"), exclusive=False, sync=False)
            _atomic_replace(temporary, manifest_path)
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    # -- trusted predetermined-id path (Artifacts ADR §12.2; Build ADR §6.26) ----
    #
    # Everything below is ADDITIVE and for trusted backend code only: the id is
    # never accepted from a request, an agent or any caller-shaped input, and no
    # HTTP route reaches these methods. Existing producers keep `register_
    # artifact()` exactly as it was.

    def _read_manifest_raw(self, artifacts_dir: Path) -> tuple[list | None, bool]:
        """(raw entries, manifest exists). Entries are `None` when the manifest
        exists but is not readable as a JSON list -- which, for every Build
        purpose, is the same as "no visible Artifact" (§6.26 R4) but which a
        publication must never silently overwrite. Unlike `_read_manifest()`
        this keeps entries that fail typed validation, so a rewrite for one id
        never drops another entry."""
        manifest_path = artifacts_dir / MANIFEST_FILENAME
        # Opened without following a symlink; a symlink / FIFO / directory raises
        # `ArtifactError` (fail closed) instead of being read through or replaced.
        try:
            text = _read_manifest_text_strict(manifest_path)
        except UnicodeDecodeError:
            return None, True
        if text is None:
            return [], False
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return None, True
        if not isinstance(raw, list):
            return None, True
        return raw, True

    def _refuse_symlinked_directory(self, artifacts_dir: Path) -> None:
        if artifacts_dir.is_symlink():
            raise ArtifactError("Refusing a symlinked .artifacts directory.")

    def _publish_manifest_durably(self, artifacts_dir: Path, entries: list) -> None:
        """R2′ steps 4-8 (also R5′ item 2): the complete replacement manifest is
        prepared in a same-directory temporary file, its buffers flushed, the
        temporary fsynced, then it atomically replaces the canonical manifest,
        and finally the `.artifacts` directory is fsynced. Any failure raises
        (fail closed); the replacement itself is the single visibility
        linearization point, the directory fsync is what makes it durable. No
        two-file atomicity is claimed."""
        temporary = artifacts_dir / MANIFEST_TMP_FILENAME
        try:
            _write_file(temporary, json.dumps(entries, indent=2).encode("utf-8"), exclusive=False, sync=True)
            _atomic_replace(temporary, artifacts_dir / MANIFEST_FILENAME)
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)  # best effort; a stale temporary is never a manifest
            except OSError:
                pass
            raise
        _fsync_directory(artifacts_dir)

    def register_artifact_with_id(
        self,
        workspace_path: str,
        *,
        artifact_id: str,
        filename: str,
        mime_type: str,
        content: bytes,
        produced_by: BuildProducedBy,
        build_provenance: BuildArtifactProvenance,
    ) -> ArtifactMetadata:
        """Registers `content` as the Artifact whose id the trusted caller (the
        Build Job, which durably recorded it before calling) already issued.

        Publication order (R2′), each step confirmed before the next, all under
        the fail-closed rule that ANY failure raises and X is not published:

        1. the package file is written under its id-bearing name, exclusively,
           without any manifest visibility; 2. runtime buffers flushed;
        3. the file is fsynced; 4.-6. the complete replacement manifest is
        written to a same-directory temporary, flushed and fsynced; 7. it
        atomically replaces the canonical manifest (the single visibility
        linearization point); 8. the `.artifacts` directory is fsynced.
        Only when this method RETURNS is X durably published (step 9); it still
        needs the caller's verification (step 10) before a success commit.

        Refusals: an id that already has a manifest entry or a physical
        leftover raises `ArtifactIdentityConflictError` before anything is
        written; a manifest that exists but cannot be read is never overwritten
        (`ArtifactError`). The display `filename` stays metadata and is never
        used to build the physical name. This method never cleans up after
        itself: the caller that issued the id owns compensation (R5), through
        `remove_artifact_by_id()`.
        """
        artifact_id = _canonical_artifact_id(artifact_id)
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ArtifactError(
                f"{filename!r} is too large ({len(content)} bytes; limit is {MAX_ARTIFACT_BYTES})."
            )
        if not sanitize_filename(filename):
            raise ArtifactError(f"Unsafe or empty filename: {filename!r}.")

        stored_filename = build_package_stored_filename(artifact_id)
        # Typed validation BEFORE anything touches the disk.
        artifact = ArtifactMetadata(
            id=artifact_id,
            filename=filename,
            stored_filename=stored_filename,
            mime_type=mime_type,
            size=len(content),
            created_at=datetime.now(UTC).isoformat(),
            build_provenance=build_provenance,
            produced_by=produced_by,
        )

        workspace_root = Path(workspace_path).expanduser().resolve()
        directory_created = not os.path.lexists(workspace_root / ARTIFACTS_DIR_NAME)
        # `.artifacts` is pinned by descriptor without following a symlink: an
        # unsafe one (symlink -- also dangling --, file, FIFO) raises BEFORE any
        # directory, content or manifest write, and every operation below goes
        # through that pinned directory (see `_pinned_artifacts_dir`).
        with _pinned_artifacts_dir(workspace_root, create=True) as artifacts_dir:
            destination = artifacts_dir / stored_filename
            if directory_created:
                _fsync_directory(workspace_root)  # the new `.artifacts` entry itself

            # The identity/path conflict check and the exclusive physical RESERVATION
            # are ONE critical section under the manifest lock: a legacy registration
            # (which holds the same lock for its whole filename-choice/write/publish)
            # can neither slip its own claim on this path in between, nor -- once the
            # name exists on disk -- choose or overwrite it afterwards. The slow part
            # (writing and fsyncing the package) then runs OUTSIDE the lock, so a large
            # package never holds the event-loop-facing lock through its fsync.
            with _MANIFEST_MUTATION_LOCK:
                raw, manifest_exists = self._read_manifest_raw(artifacts_dir)
                if manifest_exists and raw is None:
                    raise ArtifactError("The Artifact manifest exists but cannot be read; refusing to overwrite it.")
                if _raw_entries_claim(raw or [], artifact_id, stored_filename):
                    raise ArtifactIdentityConflictError(f"Artifact id {artifact_id} already has a manifest entry.")
                try:
                    reserved_fd = _open_for_write(destination, exclusive=True)
                except FileExistsError:
                    raise ArtifactIdentityConflictError(
                        f"Artifact id {artifact_id} already has a physical leftover."
                    ) from None

            # Steps 1-3 on the reserved path.
            _write_open_fd(reserved_fd, content, sync=True)

            # Steps 4-8, serialized with every other manifest mutation in the process.
            with _MANIFEST_MUTATION_LOCK:
                raw, manifest_exists = self._read_manifest_raw(artifacts_dir)
                if manifest_exists and raw is None:
                    raise ArtifactError("The Artifact manifest exists but cannot be read; refusing to overwrite it.")
                if _raw_entries_claim(raw or [], artifact_id, stored_filename):
                    raise ArtifactError(f"Artifact id {artifact_id} appeared in the manifest during registration.")
                self._publish_manifest_durably(artifacts_dir, [*(raw or []), artifact.model_dump()])
            return artifact

    def inspect_build_artifact(
        self, workspace_path: str, artifact_id: str, *, build_job_id: str
    ) -> BuildArtifactInspection:
        """Identity-scoped inspection of ONE id (Build ADR §6.26 R4, R5′ item 5),
        serialized under the manifest boundary. Reads the canonical manifest by
        the ordinary rules, `lstat`s the server-derived path, never guesses a
        name and never scans `.artifacts/`. Mutates nothing."""
        artifact_id = _canonical_artifact_id(artifact_id)
        with _pinned_artifacts_dir(Path(workspace_path).expanduser().resolve(), create=False) as artifacts_dir:
            with _MANIFEST_MUTATION_LOCK:
                return self._inspect_locked(artifacts_dir, artifact_id, build_job_id)

    def _inspect_locked(
        self, artifacts_dir: Path | None, artifact_id: str, build_job_id: str
    ) -> BuildArtifactInspection:
        """`artifacts_dir` is the descriptor-pinned directory, or None when there
        is no `.artifacts` (pristine absence)."""
        if artifacts_dir is None:
            return BuildArtifactInspection(
                directory_exists=False,
                manifest_exists=False,
                manifest_readable=True,
                entry_present=False,
                entry=None,
                entry_owned_by_job=False,
                path_claimed_by_other=False,
                physical="absent",
                other_job_artifact_ids=(),
            )
        raw, manifest_exists = self._read_manifest_raw(artifacts_dir)
        entries = [item for item in (raw or []) if isinstance(item, dict)]
        with_id = [item for item in entries if item.get("id") == artifact_id]
        typed: ArtifactMetadata | None = None
        if with_id:
            try:
                typed = ArtifactMetadata.model_validate(_normalize_legacy_produced_by(with_id[0]))
            except ValueError:
                typed = None
        derived_name = build_package_stored_filename(artifact_id)
        path_claimed_by_other = any(
            item.get("stored_filename") == derived_name and item.get("id") != artifact_id for item in entries
        )
        other_ids = tuple(
            str(item.get("id"))
            for item in entries
            if item.get("id") != artifact_id and _raw_entry_is_build_job(item, build_job_id)
        )
        try:
            info = os.lstat(artifacts_dir / build_package_stored_filename(artifact_id))
        except FileNotFoundError:
            physical: Literal["absent", "file", "other"] = "absent"
        else:
            physical = "file" if stat.S_ISREG(info.st_mode) else "other"
        return BuildArtifactInspection(
            directory_exists=artifacts_dir.is_dir(),
            manifest_exists=manifest_exists,
            manifest_readable=not (manifest_exists and raw is None),
            entry_present=bool(with_id),
            entry=typed,
            entry_owned_by_job=bool(with_id) and all(_raw_entry_is_build_job(item, build_job_id) for item in with_id),
            path_claimed_by_other=path_claimed_by_other,
            physical=physical,
            other_job_artifact_ids=other_ids,
        )

    def confirm_durable_publication(self, workspace_path: str, artifact_id: str) -> None:
        """Re-confirms, for an Artifact X that is already visible, the barriers a
        process that did not see them complete cannot assume (§6.26 R3):
        `fsync` of the package file, of the canonical manifest and of the
        `.artifacts` directory -- in that order. Raises on any failure (`OSError`;
        `ArtifactNotFoundError` when a required object is not there). Used by
        recovery before a success commit, and by the finalization boundary."""
        artifact_id = _canonical_artifact_id(artifact_id)
        with _pinned_artifacts_dir(Path(workspace_path).expanduser().resolve(), create=False) as artifacts_dir:
            if artifacts_dir is None:
                raise ArtifactNotFoundError(artifact_id)
            with _MANIFEST_MUTATION_LOCK:
                package = artifacts_dir / build_package_stored_filename(artifact_id)
                manifest = artifacts_dir / MANIFEST_FILENAME
                try:
                    if not stat.S_ISREG(os.lstat(package).st_mode) or not stat.S_ISREG(os.lstat(manifest).st_mode):
                        raise ArtifactNotFoundError(artifact_id)
                except FileNotFoundError:
                    raise ArtifactNotFoundError(artifact_id) from None
                _fsync_existing_file(package)
                _fsync_existing_file(manifest)
                _fsync_directory(artifacts_dir)

    def remove_artifact_by_id(self, workspace_path: str, artifact_id: str, *, build_job_id: str) -> IdScopedRemoval:
        """The narrow, durable, id-scoped removal of ONE trusted predetermined-id
        Artifact (R2 (e)-(f), R5, R5′). It removes exactly that id's manifest
        entry and its server-derived physical file -- nothing else, no scan, no
        filename guessing, never another entry, never a symlink target. It is
        idempotent and tolerant of missing parts, and it returns only when every
        barrier that applies has succeeded (any failure raises, leaving the
        caller non-terminal).

        Deletion authority: the caller supplies the durably recorded id and its
        `build_job_id`; a manifest entry for the id whose producer is not that
        Build Job's raises `ArtifactOwnershipError` and nothing is mutated.

        * Case A (something to remove): a changed manifest is published FIRST by
          the durable protocol (R2′ 4-8), then the physical file is unlinked, then
          the directory is fsynced.
        * B1 (pristine absence: no entry, no file, no manifest, no directory):
          nothing is mutated and nothing is fsynced.
        * B2 (absent, but an anchor exists): every EXISTING anchor is fsynced --
          the canonical manifest, then the directory -- because the absence may be
          the visible result of an earlier removal whose durability was never
          confirmed. A nonexistent object is never fsynced.
        """
        artifact_id = _canonical_artifact_id(artifact_id)
        with _pinned_artifacts_dir(Path(workspace_path).expanduser().resolve(), create=False) as artifacts_dir:
            with _MANIFEST_MUTATION_LOCK:
                state = self._inspect_locked(artifacts_dir, artifact_id, build_job_id)
                if artifacts_dir is None:  # B1: pristine absence -- nothing exists, nothing is mutated or fsynced
                    return IdScopedRemoval(True, False, False, ())
                physical = artifacts_dir / build_package_stored_filename(artifact_id)
                manifest_path = artifacts_dir / MANIFEST_FILENAME
                if state.entry_present and not state.entry_owned_by_job:
                    raise ArtifactOwnershipError(
                        f"Artifact id {artifact_id}: a manifest entry exists that Build Job {build_job_id} does not own."
                    )
                if state.path_claimed_by_other:
                    # Another Artifact legitimately owns this physical path: its bytes are
                    # not X's residue, whatever the manifest says about X. Nothing is
                    # mutated (R5: only what the durable identity PROVES is ours).
                    raise ArtifactOwnershipError(
                        f"Artifact id {artifact_id}: its physical path is owned by another manifest entry; nothing was removed."
                    )
                if state.physical == "other":
                    raise ArtifactError(f"The physical object for Artifact {artifact_id} is not a regular file; refusing.")

                if not state.entry_present and state.physical == "absent":
                    if not state.directory_exists and not state.manifest_exists:  # B1
                        return IdScopedRemoval(True, False, False, ())
                    anchors: list[str] = []  # B2
                    if state.manifest_exists:
                        _fsync_existing_file(manifest_path)
                        anchors.append("manifest")
                    if state.directory_exists:
                        _fsync_directory(artifacts_dir)
                        anchors.append("artifacts_dir")
                    return IdScopedRemoval(False, False, False, tuple(anchors))

                entry_removed = False
                if state.entry_present:
                    raw, _ = self._read_manifest_raw(artifacts_dir)
                    kept = [item for item in (raw or []) if not (isinstance(item, dict) and item.get("id") == artifact_id)]
                    self._publish_manifest_durably(artifacts_dir, kept)  # BEFORE the file is unlinked
                    entry_removed = True
                file_removed = False
                if state.physical == "file":
                    physical.unlink()
                    file_removed = True
                    _fsync_directory(artifacts_dir)  # the unlink's directory-entry barrier
                return IdScopedRemoval(False, entry_removed, file_removed, ())

    # -- Run final report (Run Completion Contract ADR SS11) ----------------------
    #
    # Trusted backend code only (the Finalizer): the id is derived from the
    # `run_id`, never accepted from a request or an agent. Canonical status is
    # NOT decided here -- PostgreSQL (`chat_runs.final_report_artifact_id`) is
    # the authority; the manifest only carries the bytes and the
    # `run_report_provenance` evidence register-or-adopt needs.

    def register_run_report(
        self,
        workspace_path: str,
        *,
        artifact_id: str,
        filename: str,
        content: bytes,
        produced_by: ArtifactProducedBy,
        run_report_provenance: RunReportProvenance,
    ) -> ArtifactMetadata:
        """Registers (or ADOPTS) a Run's final report under its deterministic id
        (ADR SS11.3). Idempotent for a retry/recovery: when the manifest already
        has an entry for the id carrying `run_report_provenance` with the same
        `run_id` and the same `content_sha256` as `content`, that entry is
        returned unchanged (adoption), repairing only a missing physical file;
        a physical leftover whose bytes match (the crash window between the file
        and the manifest) is adopted by publishing its entry. Anything else --
        a foreign entry, a divergent hash, divergent bytes -- raises
        `ArtifactIdentityConflictError` and nothing is overwritten. Publication
        is durable (the Build `R2'` protocol: file fsync, manifest fsync +
        atomic replace, directory fsync), so a returned report survives a crash.
        """
        artifact_id = _canonical_artifact_id(artifact_id)
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ArtifactError(
                f"{filename!r} is too large ({len(content)} bytes; limit is {MAX_ARTIFACT_BYTES})."
            )
        if not sanitize_filename(filename):
            raise ArtifactError(f"Unsafe or empty filename: {filename!r}.")
        content_sha256 = hashlib.sha256(content).hexdigest()
        if run_report_provenance.content_sha256 != content_sha256:
            raise ArtifactError("run_report_provenance.content_sha256 does not match the report content.")

        stored_filename = run_report_stored_filename(artifact_id)
        artifact = ArtifactMetadata(
            id=artifact_id,
            filename=filename,
            stored_filename=stored_filename,
            mime_type="text/markdown",
            size=len(content),
            created_at=datetime.now(UTC).isoformat(),
            run_report_provenance=run_report_provenance,
            produced_by=produced_by,
        )

        workspace_root = Path(workspace_path).expanduser().resolve()
        directory_created = not os.path.lexists(workspace_root / ARTIFACTS_DIR_NAME)
        # Same descriptor-pinned, no-follow `.artifacts` as the other writers.
        with _pinned_artifacts_dir(workspace_root, create=True) as artifacts_dir:
            destination = artifacts_dir / stored_filename
            if directory_created:
                _fsync_directory(workspace_root)

            with _MANIFEST_MUTATION_LOCK:
                raw, manifest_exists = self._read_manifest_raw(artifacts_dir)
                if manifest_exists and raw is None:
                    raise ArtifactError("The Artifact manifest exists but cannot be read; refusing to overwrite it.")
                entries = [item for item in (raw or []) if isinstance(item, dict)]
                existing = next((item for item in entries if item.get("id") == artifact_id), None)
                path_claimed_by_other = any(
                    item.get("stored_filename") == stored_filename and item.get("id") != artifact_id for item in entries
                )
                if path_claimed_by_other:
                    raise ArtifactIdentityConflictError(
                        f"The physical path of Artifact {artifact_id} is claimed by another manifest entry."
                    )
                physical = self._run_report_physical_state(destination)

                if existing is not None:
                    provenance = existing.get("run_report_provenance")
                    if not (
                        isinstance(provenance, dict)
                        and provenance.get("run_id") == run_report_provenance.run_id
                        and provenance.get("content_sha256") == content_sha256
                        and existing.get("stored_filename") == stored_filename
                    ):
                        raise ArtifactIdentityConflictError(
                            f"Artifact id {artifact_id} already has a manifest entry that is not this Run's report."
                        )
                    if physical == "other":
                        raise ArtifactError(f"The physical object for Artifact {artifact_id} is not a regular file.")
                    if physical == "file":
                        stored = _read_regular_file_nofollow(destination)
                        if stored is None or hashlib.sha256(stored).hexdigest() != content_sha256:
                            raise ArtifactIdentityConflictError(
                                f"Artifact {artifact_id}: the stored bytes do not match the report content."
                            )
                    else:
                        # The manifest entry survived but the bytes did not: restore
                        # them durably under the same name.
                        _write_file(destination, content, exclusive=True, sync=True)
                        _fsync_directory(artifacts_dir)
                    return ArtifactMetadata.model_validate(_normalize_legacy_produced_by(existing))

                if physical == "other":
                    raise ArtifactError(f"The physical object for Artifact {artifact_id} is not a regular file.")
                if physical == "file":
                    leftover = _read_regular_file_nofollow(destination)
                    if leftover is None or hashlib.sha256(leftover).hexdigest() != content_sha256:
                        raise ArtifactIdentityConflictError(
                            f"Artifact id {artifact_id} already has a physical leftover with different bytes."
                        )
                    _fsync_existing_file(destination)  # adopt the leftover: only the manifest entry is missing
                else:
                    _write_file(destination, content, exclusive=True, sync=True)
                self._publish_manifest_durably(artifacts_dir, [*(raw or []), artifact.model_dump()])
            return artifact

    def _run_report_physical_state(self, destination: Path) -> Literal["absent", "file", "other"]:
        try:
            info = os.lstat(destination)
        except FileNotFoundError:
            return "absent"
        return "file" if stat.S_ISREG(info.st_mode) else "other"

    def remove_run_report(self, workspace_path: str, artifact_id: str, *, run_id: str) -> bool:
        """Durable, id-scoped removal of ONE Run's report (ADR SS10.5/SS17
        compensation): exactly that id's manifest entry and its server-derived
        file -- nothing else, no scan. Idempotent; returns whether anything was
        removed. A manifest entry for the id that does not carry this Run's
        `run_report_provenance` raises `ArtifactOwnershipError` and nothing is
        mutated. The changed manifest is published BEFORE the file is unlinked,
        so a crash leaves an unreferenced file, never a dangling entry.
        """
        artifact_id = _canonical_artifact_id(artifact_id)
        with _pinned_artifacts_dir(Path(workspace_path).expanduser().resolve(), create=False) as artifacts_dir:
            if artifacts_dir is None:
                return False
            destination = artifacts_dir / run_report_stored_filename(artifact_id)
            with _MANIFEST_MUTATION_LOCK:
                raw, manifest_exists = self._read_manifest_raw(artifacts_dir)
                if manifest_exists and raw is None:
                    raise ArtifactError("The Artifact manifest exists but cannot be read; refusing to rewrite it.")
                entries = list(raw or [])
                with_id = [item for item in entries if isinstance(item, dict) and item.get("id") == artifact_id]
                for item in with_id:
                    provenance = item.get("run_report_provenance")
                    if not (isinstance(provenance, dict) and provenance.get("run_id") == run_id):
                        raise ArtifactOwnershipError(
                            f"Artifact id {artifact_id}: a manifest entry exists that is not Run {run_id}'s report."
                        )
                physical = self._run_report_physical_state(destination)
                if physical == "other":
                    raise ArtifactError(f"The physical object for Artifact {artifact_id} is not a regular file; refusing.")
                if not with_id and physical == "absent":
                    return False
                if with_id:
                    kept = [item for item in entries if not (isinstance(item, dict) and item.get("id") == artifact_id)]
                    self._publish_manifest_durably(artifacts_dir, kept)
                if physical == "file":
                    destination.unlink()
                    _fsync_directory(artifacts_dir)
                return True


def _deduplicate_filename(filename: str, blocked: set[str], exists=None) -> str:
    def taken(name: str) -> bool:
        return name in blocked or (exists is not None and exists(name))

    if not taken(filename):
        return filename

    stem = Path(filename).stem
    suffix = Path(filename).suffix
    counter = 2
    while True:
        candidate = f"{stem}-{counter}{suffix}"
        if not taken(candidate):
            return candidate
        counter += 1


def _raw_entry_is_build_job(item: object, build_job_id: str) -> bool:
    """A raw manifest entry attributed to exactly this Build Job (typed or not):
    `produced_by` is a Build producer whose `build_job_id` is the Job's."""
    if not isinstance(item, dict):
        return False
    produced_by = item.get("produced_by")
    return (
        isinstance(produced_by, dict)
        and produced_by.get("producer_kind") == "build"
        and produced_by.get("build_job_id") == build_job_id
    )


def _raw_entries_claim(entries: list, artifact_id: str, stored_filename: str) -> bool:
    return any(
        isinstance(item, dict) and (item.get("id") == artifact_id or item.get("stored_filename") == stored_filename)
        for item in entries
    )
