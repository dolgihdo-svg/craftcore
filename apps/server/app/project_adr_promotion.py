"""Project-local canonical ADR promotion
(docs/decisions/project-local-canonical-adr-lifecycle-adr.md, Accepted Revision 2).

One narrow, server-owned, `internal` capability (`project_adr` /
`promote`, conceptually `promote_project_adr`): it publishes ONE already
accepted ADR candidate Artifact as
`<Workspace.path>/docs/adr/<canonical_basename>.md`.

It is NOT a file manager. It never accepts a source path, a destination
path, a repository root or a cross-Project/cross-Workspace Artifact. It
grants no acceptance: operator acceptance is explicit evidence handed in by
the governed post-acceptance task; the backend only checks the structural
and contextual conditions it can verify (ADR SS5.4) and records that
evidence in the operation's audit result. No persistent ADR entity exists.

Content delta (ADR SS5.3): the candidate must contain exactly one delimited
`Status / Acceptance metadata` envelope; promotion replaces only that
envelope. Everything outside it stays byte-for-byte identical, which the
operation proves by comparing both documents after normalizing the envelope
away. The acceptance timestamp in the canonical bytes comes from the
operator acceptance evidence, never from the wall clock, so a retry with the
same evidence yields the same bytes (idempotency).

Review gate (ADR Revision 4 SS5.2a): the closing Review `PASS` is proven ONLY
by the authoritative server-owned Review Evidence record (PostgreSQL, outside
the Workspace) handed in by the caller together with the persisted Run
authority; the Workspace manifest, the report prose and a completed Run are
never consulted. Operator acceptance stays a separate gate.

Publication (ADR SS5.5/SS5.6): descriptor-relative, no-follow traversal of
`docs` and `docs/adr` beneath the trusted Workspace root; the content is
written to an operation-owned temporary file and published with a hard
link, which fails if the destination exists (a no-clobber primitive that
holds even under a validation/publication race); the temporary name is then
removed. `.git/` is never touched.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .adr_review_evidence import (
    ADR_REVIEW_ROLE,
    VERDICT_PASS,
    AdrReviewEvidence,
    ReviewRunAuthority,
    evidence_is_well_formed,
)
from .artifact_store import ArtifactNotFoundError, ArtifactStore

ADR_PROMOTION_ROLE = "ADR"
ENVELOPE_BEGIN = "<!-- craftcore:adr-status-envelope:begin -->"
ENVELOPE_END = "<!-- craftcore:adr-status-envelope:end -->"
_NORMALIZED_PLACEHOLDER = "<ENVELOPE>"
MAX_ADR_BYTES = 1024 * 1024
MAX_REVIEW_BYTES = 8 * 1024 * 1024

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_BASENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
_REVISION_RE = re.compile(r"[0-9]{1,4}")
_REFERENCE_RE = re.compile(r"[^\x00-\x1f\x7f<>]{1,200}")
_ENVELOPE_FIELD_RE = re.compile(r"^- (Status|Revision): (.+)$")
# Any status/lifecycle declaration line outside the envelope conflicts with
# the single-envelope rule (ADR SS5.3) and fails promotion closed.
_OUTSIDE_STATUS_RE = re.compile(r"^[\s>#*_\-]*(?:status|статус)\b[^\n]*[:：]", re.IGNORECASE | re.MULTILINE)
_NO_FOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

ACCEPTED_BUT_UNPROMOTED_NOTICE = (
    "Operator acceptance remains valid, but the canonical Project ADR does not exist: the lifecycle has "
    "incomplete canonical persistence and Implementation stays blocked (the accepted Artifact is not a "
    "fallback source). Retry promotion with the same accepted candidate and acceptance evidence."
)


class ProjectAdrPromotionError(Exception):
    """Promotion failed closed; no partial canonical ADR exists."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PromotionRequest:
    project_id: str
    workspace_id: str
    source_artifact_id: str
    expected_revision: str
    expected_source_sha256: str
    canonical_basename: str
    closing_adr_review_reference: str
    operator_acceptance_reference: str
    operator_accepted_at: str


@dataclass(frozen=True)
class PromotionOutcome:
    outcome: str  # "published" | "already_promoted"
    audit: dict[str, object]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_acceptance_timestamp(value: str) -> str:
    """Deterministic UTC rendering of the operator's own acceptance time."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ProjectAdrPromotionError(
            "invalid_acceptance_evidence", "operator_accepted_at is not an ISO-8601 timestamp."
        ) from None
    if parsed.tzinfo is None:
        raise ProjectAdrPromotionError(
            "invalid_acceptance_evidence", "operator_accepted_at must carry an explicit UTC offset."
        )
    return parsed.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def mask_fenced_code(text: str) -> str:
    """Blanks every line of a properly CLOSED CommonMark fenced code block
    (fence lines included) so an illustrative `Status: Proposed` inside an
    example is not mistaken for an ADR lifecycle declaration. An unclosed
    fence is NOT treated as code -- its content stays scanned (fail closed).
    Line count and the text outside fences are preserved."""
    lines = text.split("\n")
    masked = list(lines)
    index = 0
    while index < len(lines):
        opener = _FENCE_RE.match(lines[index])
        if opener is None:
            index += 1
            continue
        fence = opener.group(1)
        closer = None
        for probe in range(index + 1, len(lines)):
            match = _FENCE_RE.match(lines[probe])
            if (
                match is not None
                and match.group(1)[0] == fence[0]
                and len(match.group(1)) >= len(fence)
                and not lines[probe].strip().strip(fence[0])
            ):
                closer = probe
                break
        if closer is None:
            index += 1
            continue
        for blanked in range(index, closer + 1):
            masked[blanked] = ""
        index = closer + 1
    return "\n".join(masked)


def _locate_envelope(text: str) -> tuple[int, int]:
    if text.count(ENVELOPE_BEGIN) != 1 or text.count(ENVELOPE_END) != 1:
        raise ProjectAdrPromotionError(
            "envelope_invalid", "The candidate must contain exactly one Status / Acceptance metadata envelope."
        )
    begin = text.index(ENVELOPE_BEGIN)
    end = text.index(ENVELOPE_END)
    if end < begin:
        raise ProjectAdrPromotionError("envelope_invalid", "The envelope end marker precedes its begin marker.")
    for marker, position in ((ENVELOPE_BEGIN, begin), (ENVELOPE_END, end)):
        starts_line = position == 0 or text[position - 1] == "\n"
        after = position + len(marker)
        ends_line = after == len(text) or text[after] in "\r\n"
        if not (starts_line and ends_line):
            raise ProjectAdrPromotionError("envelope_invalid", "Envelope markers must each stand on their own line.")
    return begin, end + len(ENVELOPE_END)


def _normalize(text: str, span: tuple[int, int]) -> str:
    return text[: span[0]] + _NORMALIZED_PLACEHOLDER + text[span[1] :]


def validate_candidate(text: str, *, expected_revision: str) -> tuple[int, int]:
    """Candidate structure gate (ADR SS5.3). Returns the envelope span."""
    span = _locate_envelope(text)
    inner = text[span[0] + len(ENVELOPE_BEGIN) : span[1] - len(ENVELOPE_END)]
    fields: dict[str, str] = {}
    for line in inner.splitlines():
        if not line.strip():
            continue
        match = _ENVELOPE_FIELD_RE.match(line.rstrip("\r"))
        if match is None or match.group(1) in fields:
            raise ProjectAdrPromotionError("envelope_invalid", "The candidate envelope has a malformed or duplicate field.")
        fields[match.group(1)] = match.group(2).strip()
    if set(fields) != {"Status", "Revision"}:
        raise ProjectAdrPromotionError(
            "envelope_invalid", "The candidate envelope must carry exactly `Status` and `Revision`."
        )
    if fields["Status"] != "Proposed":
        raise ProjectAdrPromotionError("envelope_invalid", "The candidate envelope Status must be `Proposed`.")
    if fields["Revision"] != expected_revision:
        raise ProjectAdrPromotionError(
            "revision_mismatch", "The candidate envelope Revision differs from expected_revision."
        )
    if _OUTSIDE_STATUS_RE.search(mask_fenced_code(_normalize(text, span))):
        raise ProjectAdrPromotionError(
            "conflicting_lifecycle_declaration",
            "A status/lifecycle declaration exists outside the single metadata envelope.",
        )
    return span


def build_canonical_text(text: str, span: tuple[int, int], request: PromotionRequest, *, accepted_at: str) -> str:
    envelope = "\n".join(
        (
            ENVELOPE_BEGIN,
            "- Status: Accepted",
            f"- Accepted revision: {request.expected_revision}",
            f"- Acceptance timestamp: {accepted_at}",
            f"- Closing ADR Review reference: {request.closing_adr_review_reference}",
            f"- Operator acceptance reference: {request.operator_acceptance_reference}",
            f"- Source Artifact ID: {request.source_artifact_id}",
            f"- Source SHA-256: {request.expected_source_sha256}",
            ENVELOPE_END,
        )
    )
    return text[: span[0]] + envelope + text[span[1] :]


def _validate_request(request: PromotionRequest, *, context_project_id: str, context_workspace_id: str) -> None:
    if request.project_id != context_project_id or request.workspace_id != context_workspace_id:
        raise ProjectAdrPromotionError(
            "cross_workspace_rejected", "project_id/workspace_id must equal the governed Run's own Project/Workspace."
        )
    if not _SHA256_RE.fullmatch(request.expected_source_sha256):
        raise ProjectAdrPromotionError("invalid_input", "expected_source_sha256 must be 64 lowercase hex characters.")
    if not _BASENAME_RE.fullmatch(request.canonical_basename):
        raise ProjectAdrPromotionError("invalid_basename", "canonical_basename is not a safe basename.")
    if not _REVISION_RE.fullmatch(request.expected_revision):
        raise ProjectAdrPromotionError("invalid_input", "expected_revision must be a decimal revision number.")
    for name, value in (
        ("closing_adr_review_reference", request.closing_adr_review_reference),
        ("operator_acceptance_reference", request.operator_acceptance_reference),
        ("source_artifact_id", request.source_artifact_id),
    ):
        if not _REFERENCE_RE.fullmatch(value or ""):
            raise ProjectAdrPromotionError("invalid_acceptance_evidence", f"{name} is missing or malformed.")


def _artifact_in_context(artifact, *, project_id: str, workspace_id: str) -> bool:
    produced_by = getattr(artifact, "produced_by", None)
    declared_project = getattr(produced_by, "project_id", None)
    declared_workspace = getattr(produced_by, "workspace_id", None)
    if declared_project is not None and declared_project != project_id:
        return False
    if declared_workspace is not None and declared_workspace != workspace_id:
        return False
    return True


def extract_candidate_revision(text: str) -> str:
    """The `Revision` the candidate's single envelope declares (ADR SS5.3).
    Raises `ProjectAdrPromotionError` for a missing/malformed envelope."""
    span = _locate_envelope(text)
    inner = text[span[0] + len(ENVELOPE_BEGIN) : span[1] - len(ENVELOPE_END)]
    for line in inner.splitlines():
        match = _ENVELOPE_FIELD_RE.match(line.rstrip("\r"))
        if match is not None and match.group(1) == "Revision":
            revision = match.group(2).strip()
            if _REVISION_RE.fullmatch(revision):
                return revision
    raise ProjectAdrPromotionError("envelope_invalid", "The candidate envelope carries no valid Revision.")


def _verify_review_evidence(
    request: PromotionRequest,
    *,
    review_evidence: AdrReviewEvidence | None,
    review_run: ReviewRunAuthority | None,
    workspace_path: str,
    artifact_store: ArtifactStore,
) -> None:
    """ADR Revision 4 SS5.2a promotion checks 2-6. Any failure is closed;
    no fallback to the manifest, the report prose or a completed Run."""
    if review_evidence is None or not evidence_is_well_formed(review_evidence):
        raise ProjectAdrPromotionError(
            "review_evidence_missing",
            "No authoritative server-owned ADR Review Evidence record exists for the closing Review Artifact.",
        )
    if review_evidence.review_artifact_id != request.closing_adr_review_reference:
        raise ProjectAdrPromotionError(
            "review_evidence_mismatch", "The Review Evidence record belongs to a different Review Artifact."
        )
    try:
        _metadata, review_bytes = artifact_store.read_bytes(workspace_path, request.closing_adr_review_reference)
    except ArtifactNotFoundError:
        raise ProjectAdrPromotionError("review_reference_unresolved", "The Review Artifact bytes could not be read.") from None
    if len(review_bytes) > MAX_REVIEW_BYTES or _sha256(review_bytes) != review_evidence.review_artifact_sha256:
        raise ProjectAdrPromotionError(
            "review_artifact_hash_mismatch",
            "The Review Artifact bytes differ from the SHA-256 the authoritative Review Evidence recorded.",
        )
    if review_evidence.project_id != request.project_id or review_evidence.workspace_id != request.workspace_id:
        raise ProjectAdrPromotionError(
            "cross_workspace_rejected", "The Review Evidence record belongs to another Project/Workspace."
        )
    if (
        review_run is None
        or review_run.run_id != review_evidence.run_id
        or review_run.project_id != request.project_id
        or review_run.workspace_id != request.workspace_id
    ):
        raise ProjectAdrPromotionError(
            "review_run_unresolved",
            "The Run that produced the Review Evidence does not exist in this Project/Workspace.",
        )
    if review_run.effective_role != ADR_REVIEW_ROLE:
        raise ProjectAdrPromotionError(
            "review_run_role_invalid", "The Run that produced the Review Evidence was not a governed `ADR Review` Run."
        )
    if (
        review_evidence.candidate_artifact_id != request.source_artifact_id
        or review_evidence.candidate_revision != request.expected_revision
        or review_evidence.candidate_sha256 != request.expected_source_sha256
    ):
        raise ProjectAdrPromotionError(
            "review_candidate_mismatch",
            "The Review Evidence was recorded for a different candidate Artifact, revision or bytes.",
        )
    if review_evidence.verdict != VERDICT_PASS:
        raise ProjectAdrPromotionError(
            "review_verdict_not_pass", "The authoritative Review verdict is not `PASS`; only `PASS` is promotion-eligible."
        )


def _resolve_source(request: PromotionRequest, *, workspace_path: str, artifact_store: ArtifactStore) -> str:
    review = artifact_store.get_artifact(workspace_path, request.closing_adr_review_reference)
    if review is None or review.id == request.source_artifact_id:
        raise ProjectAdrPromotionError(
            "review_reference_unresolved",
            "closing_adr_review_reference does not resolve to a distinct Review Artifact of this Workspace.",
        )
    if not _artifact_in_context(review, project_id=request.project_id, workspace_id=request.workspace_id):
        raise ProjectAdrPromotionError("cross_workspace_rejected", "The Review Artifact belongs to another Project/Workspace.")
    source = artifact_store.get_artifact(workspace_path, request.source_artifact_id)
    if source is None:
        raise ProjectAdrPromotionError("source_not_found", "The source Artifact does not exist in this Workspace.")
    if not _artifact_in_context(source, project_id=request.project_id, workspace_id=request.workspace_id):
        raise ProjectAdrPromotionError("cross_workspace_rejected", "The source Artifact belongs to another Project/Workspace.")
    try:
        _metadata, data = artifact_store.read_bytes(workspace_path, request.source_artifact_id)
    except ArtifactNotFoundError:
        raise ProjectAdrPromotionError("source_not_found", "The source Artifact bytes could not be read.") from None
    if len(data) > MAX_ADR_BYTES:
        raise ProjectAdrPromotionError("source_invalid", "The source Artifact exceeds the ADR size limit.")
    if _sha256(data) != request.expected_source_sha256:
        raise ProjectAdrPromotionError("source_hash_mismatch", "The source Artifact SHA-256 differs from expected_source_sha256.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ProjectAdrPromotionError("source_invalid", "The source Artifact is not valid UTF-8.") from None
    if "\x00" in text:
        raise ProjectAdrPromotionError("source_invalid", "The source Artifact contains a NUL character.")
    return text


def _open_dir_component(parent_fd: int, name: str, *, create: bool) -> int:
    """No-follow open of one directory component; creates it when missing
    (only ever beneath the already-trusted parent descriptor)."""
    try:
        return os.open(name, _NO_FOLLOW_DIR, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ProjectAdrPromotionError(
                "unsafe_destination", f"`{name}` is a symlink or not a directory beneath the Workspace."
            ) from None
        raise
    try:
        os.mkdir(name, 0o755, dir_fd=parent_fd)
    except FileExistsError:
        pass
    try:
        return os.open(name, _NO_FOLLOW_DIR, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ProjectAdrPromotionError(
                "unsafe_destination", f"`{name}` is a symlink or not a directory beneath the Workspace."
            ) from None
        raise


def _read_existing_destination(adr_fd: int, filename: str) -> bytes:
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=adr_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ProjectAdrPromotionError("unsafe_destination", "The canonical destination is a symlink.") from None
        raise ProjectAdrPromotionError("destination_collision", "The canonical destination exists and is unreadable.") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ADR_BYTES:
            raise ProjectAdrPromotionError(
                "destination_collision", "The canonical destination exists and is not a regular ADR file."
            )
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read(MAX_ADR_BYTES + 1)
    finally:
        os.close(fd)


def _publish_no_clobber(workspace_root: Path, basename: str, content: bytes) -> str:
    """Returns `published` or `already_promoted`; raises on any other state."""
    filename = f"{basename}.md"
    root_fd = os.open(workspace_root, _NO_FOLLOW_DIR)
    docs_fd = adr_fd = -1
    temp_name = f".adr-promote-{uuid.uuid4().hex}.tmp"
    temp_created = False
    try:
        docs_fd = _open_dir_component(root_fd, "docs", create=True)
        adr_fd = _open_dir_component(docs_fd, "adr", create=True)
        real_adr = Path(os.path.realpath(f"/proc/self/fd/{adr_fd}"))
        if real_adr != workspace_root / "docs" / "adr":
            raise ProjectAdrPromotionError("unsafe_destination", "The destination escaped the Workspace boundary.")

        def existing_outcome() -> str:
            if _read_existing_destination(adr_fd, filename) == content:
                return "already_promoted"
            raise ProjectAdrPromotionError(
                "destination_collision", "A different file already exists at the canonical destination."
            )

        try:
            os.stat(filename, dir_fd=adr_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            return existing_outcome()

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        temp_fd = os.open(temp_name, flags, 0o644, dir_fd=adr_fd)
        temp_created = True
        try:
            view = memoryview(content)
            while view:
                view = view[os.write(temp_fd, view) :]
            os.fsync(temp_fd)
        finally:
            os.close(temp_fd)
        try:
            os.link(temp_name, filename, src_dir_fd=adr_fd, dst_dir_fd=adr_fd, follow_symlinks=False)
        except FileExistsError:
            return existing_outcome()
        except OSError as exc:
            raise ProjectAdrPromotionError("publication_failed", f"Atomic no-clobber publication failed ({exc.strerror}).") from None
        os.fsync(adr_fd)
        return "published"
    except ProjectAdrPromotionError:
        raise
    except OSError as exc:
        raise ProjectAdrPromotionError("publication_failed", f"Publication failed ({exc.strerror or type(exc).__name__}).") from None
    finally:
        if temp_created and adr_fd >= 0:
            try:
                os.unlink(temp_name, dir_fd=adr_fd)
            except OSError:
                pass
        for descriptor in (adr_fd, docs_fd, root_fd):
            if descriptor >= 0:
                os.close(descriptor)


def promote_project_adr(
    request: PromotionRequest,
    *,
    effective_role: str | None,
    context_project_id: str,
    context_workspace_id: str,
    run_id: str,
    workspace_path: str,
    artifact_store: ArtifactStore,
    review_evidence: AdrReviewEvidence | None,
    review_run: ReviewRunAuthority | None,
) -> PromotionOutcome:
    """The whole operation. Raises `ProjectAdrPromotionError`; on any
    failure no canonical ADR is left behind."""
    if effective_role != ADR_PROMOTION_ROLE:
        raise ProjectAdrPromotionError(
            "role_not_authorized", "Promotion is available only to a governed Run whose resolved role is `ADR`."
        )
    _validate_request(request, context_project_id=context_project_id, context_workspace_id=context_workspace_id)
    accepted_at = normalize_acceptance_timestamp(request.operator_accepted_at)
    try:
        workspace_root = Path(workspace_path).resolve(strict=True)
    except OSError:
        raise ProjectAdrPromotionError("workspace_unavailable", "The Workspace directory is not available.") from None

    source_text = _resolve_source(request, workspace_path=workspace_path, artifact_store=artifact_store)
    span = validate_candidate(source_text, expected_revision=request.expected_revision)
    _verify_review_evidence(
        request,
        review_evidence=review_evidence,
        review_run=review_run,
        workspace_path=workspace_path,
        artifact_store=artifact_store,
    )
    canonical_text = build_canonical_text(source_text, span, request, accepted_at=accepted_at)

    # Integrity proof: re-locate the envelope in the RESULT independently and
    # compare both documents with the envelope normalized away.
    canonical_span = _locate_envelope(canonical_text)
    source_normalized = _normalize(source_text, span)
    canonical_normalized = _normalize(canonical_text, canonical_span)
    if source_normalized != canonical_normalized:
        raise ProjectAdrPromotionError("integrity_failure", "Content outside the metadata envelope differs from the candidate.")
    canonical_bytes = canonical_text.encode("utf-8")

    outcome = _publish_no_clobber(workspace_root, request.canonical_basename, canonical_bytes)
    audit: dict[str, object] = {
        "capability": "project_adr/promote",
        "outcome": outcome,
        "project_id": request.project_id,
        "workspace_id": request.workspace_id,
        "run_id": run_id,
        "effective_role": effective_role,
        "source_artifact_id": request.source_artifact_id,
        "source_revision": request.expected_revision,
        "source_sha256": request.expected_source_sha256,
        "closing_adr_review_reference": request.closing_adr_review_reference,
        "review_evidence_run_id": review_evidence.run_id,
        "review_evidence_verdict": review_evidence.verdict,
        "review_artifact_sha256": review_evidence.review_artifact_sha256,
        "operator_acceptance_reference": request.operator_acceptance_reference,
        "acceptance_timestamp": accepted_at,
        "canonical_path": f"docs/adr/{request.canonical_basename}.md",
        "canonical_sha256": _sha256(canonical_bytes),
        "normalized_sha256": _sha256(canonical_normalized.encode("utf-8")),
        "normalized_comparison": "identical_outside_envelope",
        # Operational audit metadata only -- never part of the canonical bytes.
        "executed_at": datetime.now(timezone.utc).isoformat(),
    }
    return PromotionOutcome(outcome=outcome, audit=audit)


def audit_json(audit: dict[str, object]) -> str:
    return json.dumps(audit, sort_keys=True, ensure_ascii=False)
