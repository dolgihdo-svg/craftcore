"""Project Files: human-operator listing and manual deletion of the ordinary
working contents of one selected Project Workspace.

Governing decision: docs/decisions/project-files-adr.md (Accepted, Revision 3).

Everything here is a plain synchronous function meant to run under
`asyncio.to_thread`. There is no store, no state and no database. The client
supplies only a path *relative* to the registered `Workspace.path`; every
component is opened descriptor-relative with `O_NOFOLLOW` and no path is ever
resolved by string joining or `Path.resolve()` after the root is opened.

Deliberate non-properties (ADR SS5.10-SS5.12, SS5.14.1): `expected_kind` /
`expected_identity` are best-effort stale-selection checks, NOT an atomic
inode binding; the final `unlink` / `rmdir` address a *name*, so a
residual pathname race exists and is accepted; deletion is not
transactional and may be partial. Confinement to the Workspace does not
depend on any of that.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone

from .artifact_store import ARTIFACTS_DIR_NAME
from .models import ProjectFileEntry, ProjectFilesDeleteResponse, ProjectFilesListResponse
from .product_run_confinement import ProductRunConfinementError, validate_workspace_root
from .workspace_memory_store import MEMORY_DIR_NAME

# Same flags as isolated_tool_runner._DIR_FLAGS (duplicated on purpose so that
# Project Files does not depend on the Tool runner / Build executor; ADR SS5.0 C).
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

# ADR SS5.9: exact, case-sensitive, first-component-only protection.
# `.mimocode` is created by the external mimo CLI; the platform has no constant.
PROJECT_FILES_PROTECTED_TOP_LEVEL = frozenset({ARTIFACTS_DIR_NAME, MEMORY_DIR_NAME, ".mimocode"})

MAX_COMPONENT_BYTES = 255
MAX_PATH_BYTES = 4096
MAX_PATH_DEPTH = 64
LISTING_LIMIT = 2000
MAX_DELETE_DEPTH = 64
MAX_DELETE_ENTRIES = 100_000

_IDENTITY_RE = re.compile(r"^[0-9]+:[0-9]+$")
_KINDS = ("file", "directory", "symlink", "other")


class ProjectFilesError(Exception):
    """A closed, mapped failure. `status` is the HTTP status the route returns."""

    def __init__(self, status: int, code: str, message: str, deleted_entries: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.deleted_entries = deleted_entries


# ---------------------------------------------------------------------------
# Path parsing (ADR SS5.4) and protected areas (SS5.9)
# ---------------------------------------------------------------------------


def parse_relative_path(path: str) -> list[str]:
    """Split a client path into components; reject anything unsafe (never
    normalise an unsafe path into a safe-looking one). Empty string = root."""
    if path == "":
        return []
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError:
        raise ProjectFilesError(422, "invalid_path", "Path is not valid UTF-8.") from None
    if len(encoded) > MAX_PATH_BYTES:
        raise ProjectFilesError(422, "invalid_path", "Path is too long.")
    if "\x00" in path:
        raise ProjectFilesError(422, "invalid_path", "Path contains a NUL character.")
    if path.startswith("/"):
        raise ProjectFilesError(422, "invalid_path", "Absolute paths are not allowed.")
    components = path.split("/")
    if len(components) > MAX_PATH_DEPTH:
        raise ProjectFilesError(422, "invalid_path", "Path is too deep.")
    for component in components:
        if component == "":
            raise ProjectFilesError(422, "invalid_path", "Empty path component.")
        if component in (".", ".."):
            raise ProjectFilesError(422, "invalid_path", "'.' and '..' are not allowed.")
        if len(component.encode("utf-8")) > MAX_COMPONENT_BYTES:
            raise ProjectFilesError(422, "invalid_path", "Path component is too long.")
    return components


def _reject_protected(components: list[str]) -> None:
    # Same response as a missing path: existence of protected areas is not leaked.
    if components and components[0] in PROJECT_FILES_PROTECTED_TOP_LEVEL:
        raise ProjectFilesError(404, "path_not_found", "Path not found.")


# ---------------------------------------------------------------------------
# Root and traversal (ADR SS5.5, SS5.6, SS5.8)
# ---------------------------------------------------------------------------


def _open_root(workspace_path: str) -> tuple[int, int]:
    """Validate and open the registered Workspace root. Returns `(fd, root_dev)`;
    the caller owns the descriptor."""
    try:
        canonical = validate_workspace_root(workspace_path, require_exists=True).canonical
    except ProductRunConfinementError:
        raise ProjectFilesError(409, "workspace_unsafe", "The Workspace root is not safe to open.") from None
    try:
        fd = os.open(canonical, _DIR_FLAGS)
    except OSError:
        raise ProjectFilesError(409, "workspace_unsafe", "The Workspace root could not be opened.") from None
    try:
        checked = os.stat(canonical)
        opened = os.fstat(fd)
        if (checked.st_dev, checked.st_ino) != (opened.st_dev, opened.st_ino):
            raise ProjectFilesError(409, "workspace_unsafe", "The Workspace root changed while it was being opened.")
        return fd, opened.st_dev
    except BaseException:
        os.close(fd)
        raise


def _open_chain(root_fd: int, root_dev: int, components: list[str]) -> int:
    """Open `components` below `root_fd`, each relative to its parent's
    descriptor with O_NOFOLLOW. Always returns a NEW descriptor (a dup of
    `root_fd` when `components` is empty); the caller owns it."""
    fd = os.dup(root_fd)
    try:
        for component in components:
            try:
                next_fd = os.open(component, _DIR_FLAGS, dir_fd=fd)
            except OSError:
                # missing, not a directory, or a symlink
                raise ProjectFilesError(404, "path_not_found", "Path not found.") from None
            os.close(fd)
            fd = next_fd
            if os.fstat(fd).st_dev != root_dev:
                raise ProjectFilesError(409, "mount_boundary", "Path crosses a device boundary.")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _kind_of(st: os.stat_result, root_dev: int) -> str:
    mode = st.st_mode
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        # A mount point is shown but never opened or recursed into (SS5.8).
        return "directory" if st.st_dev == root_dev else "other"
    if stat.S_ISREG(mode):
        return "file"
    return "other"


def _identity_of(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}"


# ---------------------------------------------------------------------------
# Listing (ADR SS5.3, SS5.7)
# ---------------------------------------------------------------------------


def list_directory(workspace_path: str, path: str) -> ProjectFilesListResponse:
    components = parse_relative_path(path)
    _reject_protected(components)

    root_fd, root_dev = _open_root(workspace_path)
    try:
        dir_fd = _open_chain(root_fd, root_dev, components)
    finally:
        os.close(root_fd)
    try:
        names = os.listdir(dir_fd)
        omitted = 0
        rows: list[tuple[bytes, ProjectFileEntry]] = []
        for name in names:
            if not components and name in PROJECT_FILES_PROTECTED_TOP_LEVEL:
                continue  # protected: neither listed nor counted as omitted
            try:
                encoded = name.encode("utf-8")
            except UnicodeEncodeError:
                omitted += 1  # non-UTF-8 name: not addressable
                continue
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                omitted += 1
                continue
            kind = _kind_of(st, root_dev)
            rows.append(
                (
                    encoded,
                    ProjectFileEntry(
                        name=name,
                        kind=kind,
                        size=st.st_size if kind == "file" else None,
                        modified=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                        identity=_identity_of(st),
                    ),
                )
            )
    except OSError:
        raise ProjectFilesError(409, "os_error", "The directory could not be read.") from None
    finally:
        os.close(dir_fd)

    # Directories first, then everything else; byte order of UTF-8 names within each.
    rows.sort(key=lambda row: (0 if row[1].kind == "directory" else 1, row[0]))
    truncated = len(rows) > LISTING_LIMIT
    if truncated:
        omitted += len(rows) - LISTING_LIMIT
        rows = rows[:LISTING_LIMIT]
    return ProjectFilesListResponse(
        path="/".join(components),
        entries=[row[1] for row in rows],
        omitted_entries=omitted,
        truncated=truncated,
    )


# ---------------------------------------------------------------------------
# Deletion (ADR SS5.10-SS5.13)
# ---------------------------------------------------------------------------


@dataclass
class _Counter:
    deleted: int = 0

    def before_delete(self) -> None:
        if self.deleted >= MAX_DELETE_ENTRIES:
            raise ProjectFilesError(409, "limit_exceeded", "Too many entries to delete in one operation.")


def _remove_contents(dir_fd: int, root_dev: int, depth: int, counter: _Counter) -> None:
    """Bottom-up removal of everything inside the open directory `dir_fd`.
    Works only through descriptors; never follows symlinks; never crosses a device."""
    for name in os.listdir(dir_fd):
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            counter.before_delete()
            try:
                os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            counter.deleted += 1
            continue
        if st.st_dev != root_dev:
            raise ProjectFilesError(409, "mount_boundary", "Encountered a device boundary inside the directory.")
        if depth + 1 > MAX_DELETE_DEPTH:
            raise ProjectFilesError(409, "limit_exceeded", "Directory tree is too deep.")
        try:
            child_fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        except OSError:
            raise ProjectFilesError(409, "tree_changed", "The directory tree changed during deletion.") from None
        try:
            opened = os.fstat(child_fd)
            if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
                raise ProjectFilesError(409, "tree_changed", "The directory tree changed during deletion.")
            if opened.st_dev != root_dev:
                raise ProjectFilesError(409, "mount_boundary", "Encountered a device boundary inside the directory.")
            _remove_contents(child_fd, root_dev, depth + 1, counter)
        finally:
            os.close(child_fd)
        _rmdir(name, dir_fd, counter)


def _rmdir(name: str, parent_fd: int, counter: _Counter) -> None:
    counter.before_delete()
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
            raise ProjectFilesError(409, "tree_changed", "The directory tree changed during deletion.") from None
        raise ProjectFilesError(409, "os_error", "A directory could not be removed.") from None
    counter.deleted += 1


def delete_entry(
    workspace_path: str,
    path: str,
    expected_kind: str,
    expected_identity: str,
    recursive: bool,
) -> ProjectFilesDeleteResponse:
    if expected_kind not in _KINDS:
        raise ProjectFilesError(422, "invalid_request", "Unknown expected_kind.")
    if not _IDENTITY_RE.match(expected_identity):
        raise ProjectFilesError(422, "invalid_request", "Malformed expected_identity.")
    if expected_kind == "directory" and not recursive:
        raise ProjectFilesError(422, "invalid_request", "Deleting a directory requires recursive=true.")
    if expected_kind != "directory" and recursive:
        raise ProjectFilesError(422, "invalid_request", "recursive is only allowed for directories.")

    components = parse_relative_path(path)
    if not components:
        raise ProjectFilesError(422, "invalid_path", "The Workspace root cannot be deleted.")
    _reject_protected(components)

    root_fd, root_dev = _open_root(workspace_path)
    try:
        parent_fd = _open_chain(root_fd, root_dev, components[:-1])
    finally:
        os.close(root_fd)
    try:
        name = components[-1]
        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            raise ProjectFilesError(404, "entry_not_found", "Entry not found.") from None
        except OSError:
            raise ProjectFilesError(409, "os_error", "The entry could not be inspected.") from None
        # Best-effort stale-selection check only (ADR SS5.3, SS5.10 step 4).
        if _kind_of(st, root_dev) != expected_kind or _identity_of(st) != expected_identity:
            raise ProjectFilesError(409, "entry_changed", "The entry changed since it was listed.")

        if expected_kind != "directory":
            try:
                os.unlink(name, dir_fd=parent_fd)
            except FileNotFoundError:
                raise ProjectFilesError(404, "entry_not_found", "Entry not found.") from None
            except OSError as exc:
                if exc.errno in (errno.EISDIR, errno.EPERM):
                    raise ProjectFilesError(409, "not_deletable", "The entry cannot be deleted as a file.") from None
                raise ProjectFilesError(409, "os_error", "The entry could not be deleted.") from None
            return ProjectFilesDeleteResponse(deleted_kind=expected_kind, deleted_entries=1)

        try:
            target_fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            raise ProjectFilesError(404, "entry_not_found", "Entry not found.") from None
        except OSError:
            # e.g. replaced by a symlink or a file (O_NOFOLLOW / O_DIRECTORY)
            raise ProjectFilesError(409, "entry_changed", "The entry changed since it was listed.") from None
        counter = _Counter()
        try:
            try:
                opened = os.fstat(target_fd)
                if _identity_of(opened) != expected_identity:
                    raise ProjectFilesError(409, "entry_changed", "The entry changed since it was listed.")
                if opened.st_dev != root_dev:
                    raise ProjectFilesError(409, "mount_boundary", "Path crosses a device boundary.")
                _remove_contents(target_fd, root_dev, 0, counter)
            finally:
                os.close(target_fd)
            _rmdir(name, parent_fd, counter)
        except ProjectFilesError as exc:
            exc.deleted_entries = counter.deleted
            raise
        except OSError:
            raise ProjectFilesError(
                409, "os_error", "The directory could not be deleted.", deleted_entries=counter.deleted
            ) from None
        return ProjectFilesDeleteResponse(deleted_kind="directory", deleted_entries=counter.deleted)
    finally:
        os.close(parent_fd)
