"""Codex-only staging and declaration support for produced Artifacts.

This is an internal execution helper, not a generic producer framework or a
filesystem sandbox. It never scans the workspace: only explicitly declared
basenames inside one server-created staging directory are considered.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .artifact_store import MAX_ARTIFACT_BYTES
from .path_safety import is_path_inside_directory
from .pending_staging import create_pending_staging, remove_pending_staging

logger = logging.getLogger("ai_platform.codex_artifact_producer")

MAX_DECLARED_ARTIFACTS = 10
MAX_ARTIFACT_FILENAME_LENGTH = 255
_BEGIN = "BEGIN PRODUCED ARTIFACT DECLARATION"
_END = "END PRODUCED ARTIFACT DECLARATION"
_BLOCK_PATTERN = re.compile(r"```producedartifact[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)
_OPEN_PATTERN = re.compile(r"```producedartifact(?:[ \t]*\r?\n|\b)", re.IGNORECASE)


@dataclass(frozen=True)
class CodexArtifactStaging:
    path: Path
    directory_fd: int


@dataclass(frozen=True)
class CollectedArtifact:
    filename: str
    mime_type: str
    content: bytes


def create_staging_directory(workspace_path: Path) -> CodexArtifactStaging:
    # Descriptor-relative, no-follow creation (see pending_staging.py): an unsafe
    # `.artifacts` / `.pending` raises before anything is created beneath it.
    staging_dir, directory_fd = create_pending_staging(workspace_path)
    return CodexArtifactStaging(path=staging_dir, directory_fd=directory_fd)


def augment_prompt(prompt: str, staging_dir: Path) -> str:
    instruction = (
        "If you intentionally create files to deliver to the user, write only those files "
        f"into this server-created staging directory: {staging_dir}\n"
        "Declare each delivered file by basename only in your final reply using exactly:\n"
        "```producedartifact\n"
        f"{_BEGIN}\n"
        "filename.ext\n"
        f"{_END}\n"
        "```\n"
        "Do not declare paths, MIME types, URLs, or metadata. Omit the block when no file is delivered."
    )
    return f"{prompt}\n\n{instruction}"


# Session-Scoped Stable Instruction Delivery ADR SS19.2 item 2: in native mode
# the static Producer rules live in the Stable Instruction Set and the
# per-invocation staging path (unique on every provider call) is delivered
# separately as dynamic input. Codex-owned wording and headings: the Claude
# renderer text is deliberately not reused (provider-aware rendering).
STAGING_DYNAMIC_HEADING = "[CraftCore Invocation Staging]"
STAGING_DYNAMIC_FOOTER = "[/CraftCore Invocation Staging]"

_DECLARATION_FORMAT_INSTRUCTION = (
    "Declare each delivered file by basename only in your final reply using exactly:\n"
    "```producedartifact\n"
    f"{_BEGIN}\n"
    "filename.ext\n"
    f"{_END}\n"
    "```\n"
    "Do not declare paths, MIME types, URLs, or metadata. Omit the block when no file is delivered."
)


def static_instruction_text() -> str:
    """The static (path-free) Producer rules for the Stable Instruction Set."""
    return (
        "If you intentionally create files to deliver to the user, write only those files "
        f"into the server-created staging directory named in the {STAGING_DYNAMIC_HEADING} section "
        "of each turn's input.\n"
        f"{_DECLARATION_FORMAT_INSTRUCTION}"
    )


def dynamic_staging_block(staging_dir: Path) -> str:
    """The per-invocation dynamic input naming this call's staging directory."""
    return f"{STAGING_DYNAMIC_HEADING}\n{staging_dir}\n{STAGING_DYNAMIC_FOOTER}"


def parse_declarations(reply: str) -> tuple[str, list[str]]:
    declarations: list[str] = []
    seen: set[str] = set()
    malformed_count = 0

    for match in _BLOCK_PATTERN.finditer(reply):
        lines = match.group(1).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        if len(lines) < 2 or lines[0] != _BEGIN or lines[-1] != _END:
            malformed_count += 1
            continue
        entries = lines[1:-1]
        if any(line in {_BEGIN, _END} for line in entries):
            malformed_count += 1
            continue
        for filename in entries:
            if not filename or filename in seen:
                continue
            seen.add(filename)
            if len(declarations) >= MAX_DECLARED_ARTIFACTS:
                logger.warning("Codex artifact declaration rejected reason=count_limit")
                continue
            declarations.append(filename)

    cleaned = _BLOCK_PATTERN.sub("", reply)
    unclosed = _OPEN_PATTERN.search(cleaned)
    if unclosed is not None:
        cleaned = cleaned[: unclosed.start()]
        malformed_count += 1
    if malformed_count:
        logger.info("Codex artifact declaration malformed count=%s", malformed_count)
    return cleaned.strip(), declarations


def collect_declared_artifacts(
    staging: CodexArtifactStaging,
    declarations: list[str],
) -> list[CollectedArtifact]:
    collected: list[CollectedArtifact] = []
    staging_resolved = staging.path.resolve()
    for filename in declarations:
        reason = _validate_filename(filename)
        if reason is not None:
            logger.warning("Codex artifact declaration rejected reason=%s", reason)
            continue

        candidate = staging.path / filename
        try:
            resolved_candidate = candidate.resolve(strict=False)
        except OSError:
            logger.warning("Codex artifact declaration rejected reason=resolve_failed")
            continue
        if not is_path_inside_directory(resolved_candidate, staging_resolved):
            logger.warning("Codex artifact declaration rejected reason=containment")
            continue

        item = _read_declared_file(staging.directory_fd, filename)
        if item is not None:
            collected.append(item)
    return collected


def cleanup_staging_directory(staging: CodexArtifactStaging) -> None:
    try:
        os.close(staging.directory_fd)
    except OSError:
        logger.exception("Codex artifact staging descriptor cleanup failed")
    # Descriptor-relative removal of only the owned directory; never follows a
    # substituted parent symlink (see pending_staging.py).
    try:
        remove_pending_staging(staging.path)
    except OSError:
        logger.exception("Codex artifact staging directory cleanup failed")


def _validate_filename(filename: str) -> str | None:
    if not filename:
        return "empty"
    if len(filename) > MAX_ARTIFACT_FILENAME_LENGTH:
        return "filename_length"
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in filename):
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
        logger.warning("Codex artifact declaration rejected reason=nofollow_unavailable")
        return None
    try:
        file_fd = os.open(filename, os.O_RDONLY | nofollow | os.O_NONBLOCK, dir_fd=directory_fd)
    except FileNotFoundError:
        logger.info("Codex artifact declaration skipped reason=missing")
        return None
    except OSError:
        logger.warning("Codex artifact declaration rejected reason=open_failed")
        return None

    try:
        metadata = os.fstat(file_fd)
        if not stat.S_ISREG(metadata.st_mode):
            logger.warning("Codex artifact declaration rejected reason=not_regular")
            return None
        if metadata.st_size > MAX_ARTIFACT_BYTES:
            logger.warning("Codex artifact declaration rejected reason=oversized_metadata")
            return None
        content = _read_bounded(file_fd, MAX_ARTIFACT_BYTES + 1)
        if len(content) > MAX_ARTIFACT_BYTES:
            logger.warning("Codex artifact declaration rejected reason=oversized_read")
            return None
    finally:
        os.close(file_fd)

    mime_type, _ = mimetypes.guess_type(filename, strict=True)
    return CollectedArtifact(
        filename=filename,
        mime_type=mime_type or "application/octet-stream",
        content=content,
    )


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
