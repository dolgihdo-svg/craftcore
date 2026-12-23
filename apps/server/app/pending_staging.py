"""Descriptor-relative, no-follow creation and removal of the per-invocation
Artifact producer staging directory `<workspace>/.artifacts/.pending/<token>`.

Shared by the five producer staging helpers (`codex_`, `claude_`, `gemini_`,
`mimo_artifact_producer.py` and `qwen_native_artifact_staging.py`). Each of them
creates its staging directory in the backend BEFORE the provider is launched
inside the Product Run confinement, so the confinement's own fail-closed checks
(`product_run_confinement._artifact_read_only_binds`) run too late to prevent a
backend-side write through a substituted symlink. This module is therefore the
pre-confinement guard, using the same pattern as the Artifact Input staging
(`codex_artifact_input.py`) but deliberately independent of it (Artifact Inputs
ADR: input and output staging share no code):

* `.artifacts` and `.artifacts/.pending` are opened relative to descriptors
  already held, with `O_NOFOLLOW | O_DIRECTORY`; a symlink (dangling or not), a
  file, a FIFO or any other object raises `UnsafePendingStagingError` BEFORE
  anything is created beneath it;
* the producer's own `<token>` directory is created and re-opened relative to
  the pinned `.pending` descriptor;
* removal re-walks the chain without following symlinks and deletes only the
  owned `<token>` entry (`shutil.rmtree(dir_fd=...)`, which itself never
  descends through symlinks); if the chain has become unsafe nothing is deleted.

Remaining limitation: the Workspace root is the backend's own registered path and
is opened normally; a process able to replace the Workspace root itself is out of
scope. The returned directory descriptor pins the staging directory for the
reads the producers already do descriptor-relative; the agent, once launched,
writes into that directory by path inside the sandbox as before.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger("ai_platform.pending_staging")


class UnsafePendingStagingError(OSError):
    """`.artifacts` or `.artifacts/.pending` is a symlink (including a dangling
    one) or not a real directory. Raised before anything is created."""


_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _open_child_dir(parent_fd: int, name: str, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(name, dir_fd=parent_fd)
        except FileExistsError:
            pass  # a real directory or an unsafe object -- the no-follow open decides
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise UnsafePendingStagingError(
            f"Unsafe producer staging path: {name!r} is a symlink or not a directory ({type(exc).__name__})."
        ) from exc


def _open_pending_fds(workspace_path: Path, *, create: bool) -> tuple[int, int, int]:
    root_fd = os.open(workspace_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    artifacts_fd = pending_fd = -1
    try:
        artifacts_fd = _open_child_dir(root_fd, ".artifacts", create=create)
        pending_fd = _open_child_dir(artifacts_fd, ".pending", create=create)
        return root_fd, artifacts_fd, pending_fd
    except BaseException:
        for fd in (pending_fd, artifacts_fd, root_fd):
            if fd >= 0:
                os.close(fd)
        raise


def create_pending_staging(workspace_path: Path) -> tuple[Path, int]:
    """Create `<ws>/.artifacts/.pending/<uuid>` and return `(path, directory_fd)`.
    The caller owns the descriptor. Raises `UnsafePendingStagingError` (an
    `OSError`) before creating anything if the parents are unsafe."""
    token = str(uuid4())
    root_fd, artifacts_fd, pending_fd = _open_pending_fds(workspace_path, create=True)
    try:
        os.mkdir(token, dir_fd=pending_fd)
        try:
            directory_fd = _open_child_dir(pending_fd, token, create=False)
        except BaseException:
            try:
                os.rmdir(token, dir_fd=pending_fd)
            except OSError:
                logger.exception("Producer staging directory rollback failed")
            raise
    finally:
        os.close(pending_fd)
        os.close(artifacts_fd)
        os.close(root_fd)
    return workspace_path / ".artifacts" / ".pending" / token, directory_fd


def remove_pending_staging(path: Path) -> None:
    """Idempotent removal of ONLY the owned `<ws>/.artifacts/.pending/<token>`
    directory, descriptor-relative and without following symlinks. Refuses
    (logs, deletes nothing) when the path does not have the expected shape or
    the parent chain has been substituted. Never raises for those cases."""
    pending_dir = path.parent
    if pending_dir.name != ".pending" or pending_dir.parent.name != ".artifacts" or not path.name:
        logger.warning("Producer staging cleanup refused reason=unexpected_path_shape")
        return
    workspace_path = pending_dir.parent.parent
    try:
        root_fd, artifacts_fd, pending_fd = _open_pending_fds(workspace_path, create=False)
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("Producer staging cleanup refused reason=unsafe_parent")
        return
    try:
        shutil.rmtree(path.name, dir_fd=pending_fd)
    except FileNotFoundError:
        return
    finally:
        os.close(pending_fd)
        os.close(artifacts_fd)
        os.close(root_fd)
