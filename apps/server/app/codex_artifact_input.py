"""Codex-and-Claude-Code materialization of existing Artifacts as bounded,
isolated input copies for a single Chat execution (Artifact Inputs
Foundation Phase 1 -- see
docs/decisions/artifact-inputs-foundation-phase1-codex-adr.md -- extended to
Claude Code by Artifact Inputs Foundation Phase 2, Claude Code Parity -- see
docs/decisions/artifact-inputs-foundation-phase2-claude-code-parity-adr.md).
This module's name stays `codex_artifact_input.py`; Phase 2 deliberately
does not rename it -- see that ADR's §9.

This is a deliberately separate mechanism from Artifact *output*
(codex_artifact_producer.py). It never imports from that module and that
module never imports from this one -- staging directory names, ownership,
and lifecycle differ, and the ADR requires them to stay independent until at
least two real implementations justify a shared primitive.

Domain model: an Artifact Input is not a new entity. It is an
execution-scoped, temporary use of an existing, already-registered Artifact
(ArtifactStore/ArtifactMetadata). Selection is View/UI-only composer state;
a materialized copy and its staging directory are temporary execution state
that never becomes an Artifact, never enters `.artifacts/.manifest.json`, and
is never visible through Snapshot, Workspace Memory, or public Artifact APIs.

Every function in this module is synchronous and performs blocking
filesystem/descriptor work. Callers on the asyncio event loop must offload
the top-level entry point (`materialize_artifact_inputs`) through
`asyncio.to_thread()` or an equivalent mechanism -- this module never awaits
anything itself.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from .artifact_store import ArtifactStore, MAX_ARTIFACT_BYTES
from .models import AttachmentMetadata
from .path_safety import is_path_inside_directory, sanitize_filename

logger = logging.getLogger("ai_platform.codex_artifact_input")

# Fixed per the ADR: an execution resource boundary, not Artifact metadata,
# not persisted, not configurable in Phase 1.
MAX_ARTIFACT_INPUT_BYTES_PER_REQUEST = 50 * 1024 * 1024

ALL_INPUTS_FAILED_WARNING = (
    "None of the selected Artifacts could be supplied as Artifact Inputs. "
    "The chat is continuing without Artifact Inputs."
)
CODEX_ONLY_WARNING = "Artifact Inputs are only supported for Codex, Claude Code, Mimo Code, Gemini CLI, and Qwen Code CLI chats. The chat is continuing without Artifact Inputs."
SUPPORTED_NATIVE_VISION_MIME_TYPES = {"image/png", "image/jpeg"}
_NATIVE_VISION_STAGING_SUFFIXES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
}


@dataclass(frozen=True)
class ArtifactInputStaging:
    """A per-execution, backend-owned `.artifacts/.inputs/<token>/` directory.

    Not an Artifact, not persisted, not referenced by any manifest. Ownership
    transfers from the request path to the queued background execution the
    moment `background_tasks.add_task(...)` is successfully called -- see
    main.py's chat() and _run_chat_codex_background_inner().
    """

    path: Path


@dataclass(frozen=True)
class MaterializedArtifactInput:
    """One successfully copied input, ready to be announced in the Codex
    prompt. Deliberately carries no Artifact id, Workspace id, or canonical
    path -- only what the prompt announcement is allowed to contain.
    """

    display_filename: str
    temporary_path: str
    mime_type: str


@dataclass(frozen=True)
class MaterializedAttachment:
    """Outcome for ONE file the operator attached directly to a Chat message.

    Either `temporary_path` is set (a staged copy inside the Workspace, which
    a confined agent can read) or `unavailable_reason` is (a short, fixed,
    path-free reason). Never both.
    """

    attachment_id: str
    original_filename: str
    mime_type: str
    size: int
    temporary_path: str | None = None
    unavailable_reason: str | None = None


@dataclass(frozen=True)
class ArtifactInputMaterializationResult:
    staging: ArtifactInputStaging | None
    materialized: list[MaterializedArtifactInput]
    # Directly attached Chat files staged into the SAME per-Run staging
    # directory (see `materialize_attachment_inputs`). Empty by default so
    # every Artifact-Input-only caller is unchanged.
    attachments: list[MaterializedAttachment] = field(default_factory=list)


def deduplicate_artifact_ids(artifact_ids: list[str]) -> list[str]:
    """First-occurrence, deterministic deduplication, before any resolution."""
    seen: set[str] = set()
    deduplicated: list[str] = []
    for artifact_id in artifact_ids:
        if artifact_id in seen:
            continue
        seen.add(artifact_id)
        deduplicated.append(artifact_id)
    return deduplicated


def materialize_artifact_inputs(
    *,
    workspace_path: str,
    artifact_ids: list[str],
    artifact_store: ArtifactStore,
) -> ArtifactInputMaterializationResult:
    """Synchronous entry point. Callers on the event loop must offload this
    call (e.g. `await asyncio.to_thread(materialize_artifact_inputs, ...)`).

    Never raises for ordinary per-input problems (missing/oversized/corrupt/
    over-budget/etc: each is skipped and logged). An unexpected failure
    degrades to "zero materialized inputs" rather than failing the caller,
    consistent with the ADR's fail-closed-for-Artifact-Inputs-only semantics.
    Staging-directory creation failure is the one exception that propagates,
    so the caller can log/handle "could not even start" distinctly.
    """
    deduplicated = deduplicate_artifact_ids(artifact_ids)
    if not deduplicated:
        return ArtifactInputMaterializationResult(staging=None, materialized=[])

    # Raises UnsafeStagingPathError BEFORE any file bytes are read or written
    # when `.artifacts` / `.inputs` is a symlink or not a real directory.
    staging = _create_staging_directory(Path(workspace_path))

    staging_fd: int | None = None
    try:
        staging_fd = _open_staging_dir_fd(Path(workspace_path), staging.path.name)
        materialized: list[MaterializedArtifactInput] = []
        used_names: set[str] = set()
        remaining_budget = MAX_ARTIFACT_INPUT_BYTES_PER_REQUEST

        for artifact_id in deduplicated:
            if remaining_budget <= 0:
                logger.info("Artifact Input skipped reason=aggregate_budget_exhausted")
                continue

            try:
                item = _materialize_one(
                    artifact_store=artifact_store,
                    workspace_path=workspace_path,
                    artifact_id=artifact_id,
                    staging_dir=staging.path,
                    staging_fd=staging_fd,
                    remaining_budget=remaining_budget,
                    used_names=used_names,
                )
            except Exception:
                logger.exception("Artifact Input materialization failed for one candidate reason=unexpected")
                continue

            if item is None:
                continue

            materialized.append(item.reference)
            used_names.add(item.reference.display_filename)
            remaining_budget -= item.consumed_bytes
    except Exception:
        logger.exception("Artifact Input materialization failed unexpectedly")
        _cleanup_staging_directory(staging)
        return ArtifactInputMaterializationResult(staging=None, materialized=[])
    finally:
        if staging_fd is not None:
            os.close(staging_fd)

    if not materialized:
        _cleanup_staging_directory(staging)
        return ArtifactInputMaterializationResult(staging=None, materialized=[])

    return ArtifactInputMaterializationResult(staging=staging, materialized=materialized)


ATTACHMENT_UNAVAILABLE_MISSING = "the uploaded file is missing or not a regular file"
ATTACHMENT_UNAVAILABLE_TOO_LARGE = "the file exceeds the per-request size budget"
ATTACHMENT_UNAVAILABLE_FAILED = "the file could not be copied into the Workspace"


def materialize_attachment_inputs(
    *,
    workspace_path: str,
    attachments: list[AttachmentMetadata],
    uploads_files_dir: Path,
    existing: ArtifactInputMaterializationResult | None = None,
) -> ArtifactInputMaterializationResult:
    """Synchronous (offload with `asyncio.to_thread`). Copies the files the
    operator attached directly to a Chat message into the per-Run staging
    directory inside the Workspace, because the uploads directory itself
    (`storage/uploads/`, under the CraftCore repository tree) is masked inside
    the confined agent's filesystem view and a bare path to it is unreadable.

    Reuses the Artifact Input staging directory (the `existing` result's, when
    it has one, else a new one), its bounded descriptor-based read, its
    no-overwrite write, its filename sanitation/deduplication and its
    lifecycle: the returned result's `staging` is cleaned by the same
    `cleanup_artifact_input_staging` call as before. Every attachment gets an
    outcome; a failure of one never fails the others or the Run. The
    `existing` Artifact Input copies are returned untouched.
    """
    existing_materialized = list(existing.materialized) if existing is not None else []
    existing_staging = existing.staging if existing is not None else None
    if not attachments:
        return existing if existing is not None else ArtifactInputMaterializationResult(
            staging=None, materialized=[]
        )

    staging = existing_staging
    created_staging = False
    staging_fd: int | None = None
    outcomes: list[MaterializedAttachment] = []
    try:
        if staging is None:
            staging = _create_staging_directory(Path(workspace_path))
            created_staging = True
        # Pin the staging directory by descriptor (no-follow from the
        # Workspace root) before any upload byte is read or written; an unsafe
        # `.artifacts` / `.inputs` raises here and every attachment degrades to
        # "unavailable" with nothing written.
        staging_fd = _open_staging_dir_fd(Path(workspace_path), staging.path.name)

        used_names: set[str] = {item.display_filename for item in existing_materialized}
        remaining_budget = MAX_ARTIFACT_INPUT_BYTES_PER_REQUEST
        files_root = uploads_files_dir.resolve()
        any_staged = False

        for attachment in attachments:
            outcome = _materialize_one_attachment(
                attachment=attachment,
                files_root=files_root,
                staging_dir=staging.path,
                staging_fd=staging_fd,
                remaining_budget=remaining_budget,
                used_names=used_names,
            )
            outcomes.append(outcome)
            if outcome.temporary_path is not None:
                any_staged = True
                used_names.add(Path(outcome.temporary_path).name)
                remaining_budget -= outcome.size
    except Exception:
        logger.exception("Attachment materialization failed unexpectedly")
        if created_staging and staging is not None:
            _cleanup_staging_directory(staging)
        staging = existing_staging
        created_staging = False
        outcomes = [
            MaterializedAttachment(
                attachment_id=attachment.id,
                original_filename=attachment.original_filename,
                mime_type=attachment.mime_type,
                size=attachment.size,
                unavailable_reason=ATTACHMENT_UNAVAILABLE_FAILED,
            )
            for attachment in attachments
        ]
        any_staged = False
    finally:
        if staging_fd is not None:
            os.close(staging_fd)

    if created_staging and not any_staged and staging is not None:
        _cleanup_staging_directory(staging)
        staging = None

    return ArtifactInputMaterializationResult(
        staging=staging,
        materialized=existing_materialized,
        attachments=outcomes,
    )


def _materialize_one_attachment(
    *,
    attachment: AttachmentMetadata,
    files_root: Path,
    staging_dir: Path,
    staging_fd: int,
    remaining_budget: int,
    used_names: set[str],
) -> MaterializedAttachment:
    def unavailable(reason: str) -> MaterializedAttachment:
        return MaterializedAttachment(
            attachment_id=attachment.id,
            original_filename=attachment.original_filename,
            mime_type=attachment.mime_type,
            size=attachment.size,
            unavailable_reason=reason,
        )

    # `local_path` comes from the server-owned attachment registry, never from
    # the client; containment is still re-checked against the resolved
    # (symlink-followed) target while the descriptor is opened on the
    # unresolved path so O_NOFOLLOW keeps a final component to reject.
    unresolved_path = Path(attachment.local_path)
    try:
        resolved_path = unresolved_path.resolve()
    except (OSError, RuntimeError):
        return unavailable(ATTACHMENT_UNAVAILABLE_MISSING)
    if not is_path_inside_directory(resolved_path, files_root):
        logger.warning("Attachment Input rejected reason=containment")
        return unavailable(ATTACHMENT_UNAVAILABLE_MISSING)

    content = _read_canonical_bounded(unresolved_path, remaining_budget)
    if content is None:
        # `_read_canonical_bounded` logs the precise reason; distinguish the
        # budget case for the agent/operator with one cheap stat.
        try:
            too_large = resolved_path.stat().st_size > remaining_budget
        except OSError:
            too_large = False
        return unavailable(
            ATTACHMENT_UNAVAILABLE_TOO_LARGE if too_large else ATTACHMENT_UNAVAILABLE_MISSING
        )

    safe_name = sanitize_filename(attachment.original_filename)
    if not safe_name:
        safe_name = f"attachment{Path(attachment.stored_filename).suffix}"
    staging_name = _canonicalize_native_vision_staging_suffix(safe_name, attachment.mime_type)
    destination_name = _deduplicate_destination_name(staging_name, used_names)
    if not _write_new_file_at(staging_fd, destination_name, content):
        return unavailable(ATTACHMENT_UNAVAILABLE_FAILED)

    return MaterializedAttachment(
        attachment_id=attachment.id,
        original_filename=attachment.original_filename,
        mime_type=attachment.mime_type,
        size=len(content),
        temporary_path=str(staging_dir / destination_name),
    )


def cleanup_artifact_input_staging(staging: ArtifactInputStaging) -> None:
    """Idempotent. Logged and tolerated on failure (Phase 1: no TTL, no
    sweeper, no orphan recovery -- see the ADR). Never exposes a path or
    exception text beyond the server log.
    """
    _cleanup_staging_directory(staging)


def build_artifact_input_announcement(
    materialized: list[MaterializedArtifactInput],
    validated_native_vision_paths: set[str] | None = None,
) -> str:
    """Short, fixed, bounded section appended to the Codex prompt -- only
    for successful materializations. Contains no Artifact id, Workspace id,
    canonical path, manifest path, or rejected selection.
    """
    lines = [
        "",
        "Artifact Input copies (temporary, read-only for this task, not canonical Artifact storage):",
    ]
    for item in materialized:
        lines.append(f"- {item.display_filename}: {item.temporary_path}")
    if validated_native_vision_paths:
        lines.append(
            "Validated PNG/JPEG Artifact images are provided directly to the executor. "
            "Inspect the actual image content when the user asks about those images."
        )
    return "\n".join(lines)


def validated_native_vision_path(
    item: MaterializedArtifactInput,
    staging: ArtifactInputStaging,
) -> str | None:
    """Return a materialized Artifact image only after MIME, containment, and
    PNG/JPEG magic-byte checks.

    The caller can supply this result to the existing ``image_paths`` contract
    only after resolving the Artifact through the current Workspace and
    materializing it into the backend-owned staging directory. This helper
    deliberately accepts no client path and never resolves canonical Artifact
    storage.
    """
    if item.mime_type not in SUPPORTED_NATIVE_VISION_MIME_TYPES:
        return None

    try:
        candidate = Path(item.temporary_path).resolve()
        staging_path = staging.path.resolve()
    except (OSError, RuntimeError):
        return None
    if not is_path_inside_directory(candidate, staging_path):
        return None
    if not candidate.is_file():
        return None

    try:
        with candidate.open("rb") as image_file:
            header = image_file.read(16)
    except OSError:
        return None

    if not _image_magic_bytes_match(item.mime_type, header):
        return None
    return str(candidate)


def _image_magic_bytes_match(mime_type: str, header: bytes) -> bool:
    if mime_type == "image/png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "image/jpeg":
        return header.startswith(b"\xff\xd8\xff")
    return False


@dataclass(frozen=True)
class _MaterializedItem:
    reference: MaterializedArtifactInput
    consumed_bytes: int


def _materialize_one(
    *,
    artifact_store: ArtifactStore,
    workspace_path: str,
    artifact_id: str,
    staging_dir: Path,
    staging_fd: int,
    remaining_budget: int,
    used_names: set[str],
) -> _MaterializedItem | None:
    # Metadata selection AND the canonical read happen inside ONE
    # descriptor-pinned `.artifacts` (ArtifactStore.read_bytes_bounded): nothing
    # reconstructs `<workspace>/.artifacts/<stored_filename>` and reopens it by
    # path afterwards, so a `.artifacts` substituted after the lookup cannot
    # redirect the read. The store only ever searches this Workspace's own
    # manifest, so a missing, deleted, cross-workspace or foreign id is simply
    # "missing" -- no other Workspace lookup, fallback or filesystem discovery.
    allowed = min(MAX_ARTIFACT_BYTES, remaining_budget)
    result = artifact_store.read_bytes_bounded(workspace_path, artifact_id, max_bytes=allowed)
    if result.status == "missing":
        logger.info("Artifact Input skipped reason=missing_or_foreign")
        return None
    if result.status == "unsafe":
        logger.warning("Artifact Input rejected reason=unsafe_canonical_object")
        return None
    if result.status == "too_large":
        if result.size is not None and result.size > MAX_ARTIFACT_BYTES:
            logger.warning("Artifact Input rejected reason=oversized")
        else:
            logger.info("Artifact Input skipped reason=aggregate_budget")
        return None
    metadata, content = result.metadata, result.content
    assert metadata is not None and content is not None

    safe_name = sanitize_filename(metadata.filename)
    if not safe_name:
        logger.warning("Artifact Input rejected reason=unsafe_display_name")
        return None

    # Claude Code determines an image content-block media type from the
    # supplied path suffix. For declared PNG/JPEG candidates, use a suffix
    # controlled by the backend's authoritative metadata rather than the
    # user-provided Artifact filename. ``validated_native_vision_path()``
    # still requires matching magic bytes before this path may enter
    # ``image_paths``. This is one file in the existing staging lifecycle,
    # not a second vision copy.
    staging_name = _canonicalize_native_vision_staging_suffix(safe_name, metadata.mime_type)
    destination_name = _deduplicate_destination_name(staging_name, used_names)
    destination = staging_dir / destination_name
    if not _write_new_file_at(staging_fd, destination_name, content):
        return None

    return _MaterializedItem(
        reference=MaterializedArtifactInput(
            display_filename=destination_name,
            temporary_path=str(destination),
            mime_type=metadata.mime_type,
        ),
        consumed_bytes=len(content),
    )


def _read_canonical_bounded(canonical_path: Path, remaining_budget: int) -> bytes | None:
    """Descriptor-based bounded read of the canonical Artifact file.

    One open file descriptor for validation and reading: open without
    following a final-component symlink, fstat() that same descriptor,
    confirm a regular file, enforce both the per-Artifact limit and the
    remaining aggregate budget, read at most (allowed + 1) bytes from that
    same descriptor, reject overflow, never reopen the path. This is never
    weakened to a path-based stat() followed by a separate read.

    Mirrors codex_artifact_producer.py's own descriptor-open pattern:
    O_NOFOLLOW is required, not optional (fail closed if unavailable rather
    than silently opening without symlink protection), and O_NONBLOCK is
    always included so a canonical path replaced with a FIFO cannot block
    this call indefinitely -- the fstat()/S_ISREG check below then rejects
    it as a non-regular file, exactly like any other special file.
    """
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        logger.warning("Artifact Input rejected reason=nofollow_unavailable")
        return None
    try:
        fd = os.open(canonical_path, os.O_RDONLY | os.O_NONBLOCK | nofollow)
    except FileNotFoundError:
        logger.info("Artifact Input skipped reason=canonical_missing")
        return None
    except OSError:
        logger.warning("Artifact Input rejected reason=canonical_open_failed")
        return None

    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            logger.warning("Artifact Input rejected reason=not_regular")
            return None
        if metadata.st_size > MAX_ARTIFACT_BYTES:
            logger.warning("Artifact Input rejected reason=oversized")
            return None
        allowed = min(MAX_ARTIFACT_BYTES, remaining_budget)
        if metadata.st_size > allowed:
            logger.info("Artifact Input skipped reason=aggregate_budget")
            return None

        content = _read_bounded(fd, allowed + 1)
        if len(content) > allowed:
            logger.warning("Artifact Input rejected reason=grew_beyond_limit")
            return None
        return content
    finally:
        os.close(fd)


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


def _write_new_file_at(staging_fd: int, name: str, content: bytes) -> bool:
    """Create-without-overwrite write of already-bounded bytes into the pinned
    staging directory, relative to its descriptor and without following a
    final-component symlink (`O_EXCL | O_NOFOLLOW`). `name` is always a bare
    sanitized basename. A failure removes any partial file before returning --
    a rejected candidate never leaves a partial staged file behind.
    """
    if not name or "/" in name or name in (".", ".."):
        logger.warning("Artifact Input destination rejected reason=unsafe_name")
        return False
    try:
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=staging_fd,
        )
    except OSError:
        logger.exception("Artifact Input destination creation failed")
        return False

    try:
        _write_all(fd, content)
    except OSError:
        logger.exception("Artifact Input destination write failed")
        os.close(fd)
        try:
            os.unlink(name, dir_fd=staging_fd)
        except OSError:
            logger.exception("Artifact Input partial destination removal failed")
        return False

    os.close(fd)
    return True


def _write_all(fd: int, content: bytes) -> None:
    view = memoryview(content)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _deduplicate_destination_name(name: str, used: set[str]) -> str:
    """Deterministic, order-preserving suffixing -- independent from, and
    intentionally not shared with, ArtifactStore's own output-side
    deduplication.
    """
    if name not in used:
        return name

    stem = Path(name).stem
    suffix = Path(name).suffix
    counter = 2
    while True:
        candidate = f"{stem}-{counter}{suffix}"
        if candidate not in used:
            return candidate
        counter += 1


def _canonicalize_native_vision_staging_suffix(filename: str, mime_type: str) -> str:
    suffix = _NATIVE_VISION_STAGING_SUFFIXES.get(mime_type)
    if suffix is None:
        return filename
    return f"{Path(filename).stem}{suffix}"


class UnsafeStagingPathError(OSError):
    """`.artifacts` or `.artifacts/.inputs` is a symlink (including a dangling
    one), not a real directory, or the staging path is not the expected
    `<workspace>/.artifacts/.inputs/<token>` shape. Raised BEFORE any file
    bytes are written, so nothing is ever written through an unsafe link."""


_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _open_child_dir(parent_fd: int, name: str, *, create: bool) -> int:
    """Open `name` under `parent_fd` as a directory WITHOUT following a
    symlink at that component (`O_NOFOLLOW | O_DIRECTORY`), creating it first
    when absent and `create` is set. A symlink (dangling or not), file, FIFO
    or any other object is rejected with `UnsafeStagingPathError`. Every
    component is resolved relative to a descriptor already held, never through
    the path string, so a symlink swapped in later cannot redirect the walk.
    """
    if create:
        try:
            os.mkdir(name, dir_fd=parent_fd)
        except FileExistsError:
            pass  # may be a real directory or a symlink -- the open below decides
    try:
        return os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        raise  # genuinely absent (only reachable with create=False): not an unsafe object
    except OSError as exc:
        raise UnsafeStagingPathError(
            f"Unsafe staging path: {name!r} is missing, a symlink, or not a directory ({type(exc).__name__})."
        ) from exc


def _open_inputs_dir_fd(workspace_path: Path, *, create: bool) -> tuple[int, int, int]:
    """(workspace_fd, artifacts_fd, inputs_fd), each pinned by descriptor. The
    caller closes all three. The Workspace root itself is the backend's own
    registered path and is opened normally; everything below it is no-follow."""
    root_fd = os.open(workspace_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    artifacts_fd = inputs_fd = -1
    try:
        artifacts_fd = _open_child_dir(root_fd, ".artifacts", create=create)
        inputs_fd = _open_child_dir(artifacts_fd, ".inputs", create=create)
        return root_fd, artifacts_fd, inputs_fd
    except BaseException:
        for fd in (inputs_fd, artifacts_fd, root_fd):
            if fd >= 0:
                os.close(fd)
        raise


def _open_staging_dir_fd(workspace_path: Path, token: str) -> int:
    """Pin an existing staging directory `<ws>/.artifacts/.inputs/<token>` by
    descriptor, re-validating the whole chain without following symlinks."""
    root_fd, artifacts_fd, inputs_fd = _open_inputs_dir_fd(workspace_path, create=False)
    try:
        return _open_child_dir(inputs_fd, token, create=False)
    finally:
        os.close(inputs_fd)
        os.close(artifacts_fd)
        os.close(root_fd)


def _create_staging_directory(workspace_path: Path) -> ArtifactInputStaging:
    token = str(uuid4())
    root_fd, artifacts_fd, inputs_fd = _open_inputs_dir_fd(workspace_path, create=True)
    try:
        try:
            os.mkdir(token, dir_fd=inputs_fd)
        except OSError as exc:
            raise UnsafeStagingPathError(
                f"Staging directory could not be created ({type(exc).__name__})."
            ) from exc
    finally:
        os.close(inputs_fd)
        os.close(artifacts_fd)
        os.close(root_fd)
    return ArtifactInputStaging(path=workspace_path / ".artifacts" / ".inputs" / token)


def _cleanup_staging_directory(staging: ArtifactInputStaging) -> None:
    """Idempotent, descriptor-relative removal of ONLY the owned
    `<ws>/.artifacts/.inputs/<token>` directory. The chain is re-walked without
    following symlinks; if `.artifacts` / `.inputs` has since become a symlink
    or the path does not have the expected shape, nothing is deleted (the
    anomaly is logged) -- cleanup never follows a link out of the Workspace,
    and `shutil.rmtree(dir_fd=...)` itself refuses to descend through symlinks.
    """
    path = staging.path
    inputs_dir = path.parent
    if inputs_dir.name != ".inputs" or inputs_dir.parent.name != ".artifacts" or not path.name:
        logger.warning("Artifact Input staging cleanup refused reason=unexpected_path_shape")
        return
    workspace_path = inputs_dir.parent.parent
    try:
        root_fd, artifacts_fd, inputs_fd = _open_inputs_dir_fd(workspace_path, create=False)
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("Artifact Input staging cleanup refused reason=unsafe_parent")
        return
    try:
        shutil.rmtree(path.name, dir_fd=inputs_fd)
    except FileNotFoundError:
        return
    except OSError:
        logger.exception("Artifact Input staging cleanup failed")
    finally:
        os.close(inputs_fd)
        os.close(artifacts_fd)
        os.close(root_fd)
