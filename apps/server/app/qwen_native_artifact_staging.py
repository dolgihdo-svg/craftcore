"""Qwen `native_console` staging and declaration support for produced Artifacts
(docs/decisions/chat-console-unified-governed-execution-adr.md Revision 5.0,
R5 SS5.8a, requirements S1-S10).

This is the provider-specific counterpart of `claude_artifact_producer.py` /
`codex_artifact_producer.py` for the interactive Qwen path ONLY (the headless
Qwen path keeps its inline-content producer, `qwen_artifact_producer.py`,
unchanged). It is an internal execution helper, not a producer framework or a
filesystem sandbox, and it never scans the workspace: only explicitly declared
basenames inside ONE server-created staging directory are candidates, and the
runner calls `collect_declared_artifacts` only after the whole Qwen process
group has been confirmed gone (S2) and only on the verified success path (S7).
"""

from __future__ import annotations

import logging
import mimetypes
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .artifact_store import MAX_ARTIFACT_BYTES
from .codex_artifact_producer import (
    MAX_DECLARED_ARTIFACTS,
    STAGING_DYNAMIC_FOOTER,
    STAGING_DYNAMIC_HEADING,
    parse_declarations,
)
from .path_safety import is_path_inside_directory
from .pending_staging import create_pending_staging, remove_pending_staging

logger = logging.getLogger("ai_platform.qwen_native_artifact_staging")

MAX_ARTIFACT_FILENAME_LENGTH = 255

# The declaration grammar is the one shared by Claude and Codex (BEGIN/END
# `producedartifact` block, <= MAX_DECLARED_ARTIFACTS, basenames only).
_DECLARATION_FORMAT_INSTRUCTION = (
    "Declare each delivered file by basename only in your final reply using exactly:\n"
    "```producedartifact\n"
    "BEGIN PRODUCED ARTIFACT DECLARATION\n"
    "filename.ext\n"
    "END PRODUCED ARTIFACT DECLARATION\n"
    "```\n"
    "Do not declare paths, MIME types, URLs, or metadata. Files in staging that are not declared are ignored. "
    "Omit the block when no file is delivered."
)

__all__ = [
    "MAX_DECLARED_ARTIFACTS",
    "QwenArtifactStaging",
    "CollectedArtifact",
    "create_staging_directory",
    "augment_prompt",
    "collect_declared_artifacts",
    "cleanup_staging_directory",
    "parse_declarations",
]


@dataclass(frozen=True)
class QwenArtifactStaging:
    path: Path
    directory_fd: int


@dataclass(frozen=True)
class CollectedArtifact:
    filename: str
    mime_type: str
    content: bytes


def create_staging_directory(workspace_path: Path) -> QwenArtifactStaging:
    """S1: a server-created directory per invocation in the existing Workspace
    location `.artifacts/.pending/<uuid>`, held open by a directory fd. No new
    writable root is introduced."""
    # Descriptor-relative, no-follow creation (see pending_staging.py): an unsafe
    # `.artifacts` / `.pending` raises before anything is created beneath it.
    staging_dir, directory_fd = create_pending_staging(workspace_path)
    return QwenArtifactStaging(path=staging_dir, directory_fd=directory_fd)


def augment_prompt(prompt: str, staging_dir: Path) -> str:
    """`conversation_legacy` (and any Run whose Qwen SIS flag is off): the
    per-invocation staging instruction is part of the conversation input, like
    Codex's. A `native_system` Run uses `static_instruction_text` (in the SIS)
    plus `dynamic_staging_block` (in the input) instead."""
    instruction = (
        "If you intentionally create files to deliver to the user, write only those files "
        f"into this server-created staging directory: {staging_dir}\n"
        f"{_DECLARATION_FORMAT_INSTRUCTION}"
    )
    return f"{prompt}\n\n{instruction}"


def static_instruction_text() -> str:
    """SIS ADR SS19.2 item 2: the static (path-free) Producer rules of the Qwen
    native artifact channel for the Stable Instruction Set."""
    return (
        "If you intentionally create files to deliver to the user, write only those files "
        f"into the server-created staging directory named in the {STAGING_DYNAMIC_HEADING} section "
        "of each turn's input.\n"
        f"{_DECLARATION_FORMAT_INSTRUCTION}"
    )


def dynamic_staging_block(staging_dir: Path) -> str:
    """The per-invocation dynamic input naming this call's staging directory."""
    return f"{STAGING_DYNAMIC_HEADING}\n{staging_dir}\n{STAGING_DYNAMIC_FOOTER}"


def collect_declared_artifacts(
    staging: QwenArtifactStaging,
    declarations: list[str],
) -> list[CollectedArtifact]:
    """S3-S5: only declared basenames; every rejection (traversal, absolute or
    nested path, symlink, FIFO/device/directory, oversize, missing) skips that
    element with a log line and never fails the Run."""
    collected: list[CollectedArtifact] = []
    staging_resolved = staging.path.resolve()
    seen: set[str] = set()
    for filename in declarations[:MAX_DECLARED_ARTIFACTS]:
        if filename in seen:
            continue  # S9: no duplicates from a repeated declaration
        seen.add(filename)
        reason = _validate_filename(filename)
        if reason is not None:
            logger.warning("Qwen native artifact declaration rejected reason=%s", reason)
            continue
        candidate = staging.path / filename
        try:
            resolved_candidate = candidate.resolve(strict=False)
        except OSError:
            logger.warning("Qwen native artifact declaration rejected reason=resolve_failed")
            continue
        if not is_path_inside_directory(resolved_candidate, staging_resolved):
            logger.warning("Qwen native artifact declaration rejected reason=containment")
            continue
        item = _read_declared_file(staging.directory_fd, filename)
        if item is not None:
            collected.append(item)
    return collected


def cleanup_staging_directory(staging: QwenArtifactStaging) -> None:
    """S8/S10: the descriptor is closed and the tree removed in every outcome;
    an error is logged and never fails the Run."""
    try:
        os.close(staging.directory_fd)
    except OSError:
        logger.exception("Qwen native artifact staging descriptor cleanup failed")
    # Descriptor-relative removal of only the owned directory; never follows a
    # substituted parent symlink (see pending_staging.py).
    try:
        remove_pending_staging(staging.path)
    except OSError:
        logger.exception("Qwen native artifact staging directory cleanup failed")


def _validate_filename(filename: str) -> str | None:
    if not filename:
        return "empty"
    if len(filename) > MAX_ARTIFACT_FILENAME_LENGTH:
        return "filename_length"
    if any(not char.isprintable() or ord(char) == 127 for char in filename):
        return "control_character"
    if filename in {".", ".."}:
        return "traversal"
    if Path(filename).is_absolute():
        return "absolute_path"
    if "/" in filename or "\\" in filename or Path(filename).name != filename:
        return "nested_path"
    return None


def _read_declared_file(directory_fd: int, filename: str) -> CollectedArtifact | None:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        logger.warning("Qwen native artifact declaration rejected reason=nofollow_unavailable")
        return None
    try:
        file_fd = os.open(filename, os.O_RDONLY | nofollow | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory_fd)
    except FileNotFoundError:
        logger.info("Qwen native artifact declaration skipped reason=missing")
        return None
    except OSError:
        logger.warning("Qwen native artifact declaration rejected reason=open_failed")
        return None

    try:
        metadata = os.fstat(file_fd)
        if not stat.S_ISREG(metadata.st_mode):
            logger.warning("Qwen native artifact declaration rejected reason=not_regular")
            return None
        if metadata.st_size > MAX_ARTIFACT_BYTES:
            logger.warning("Qwen native artifact declaration rejected reason=oversized_metadata")
            return None
        content = _read_bounded(file_fd, MAX_ARTIFACT_BYTES + 1)
        if len(content) > MAX_ARTIFACT_BYTES:
            logger.warning("Qwen native artifact declaration rejected reason=oversized_read")
            return None
    finally:
        os.close(file_fd)

    mime_type, _ = mimetypes.guess_type(filename, strict=True)
    return CollectedArtifact(filename=filename, mime_type=mime_type or "application/octet-stream", content=content)


def _read_bounded(file_fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit
    while remaining > 0:
        chunk = os.read(file_fd, min(64 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)
