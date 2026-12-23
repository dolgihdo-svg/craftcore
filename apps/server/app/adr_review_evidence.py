"""Authoritative structured ADR Review Evidence
(docs/decisions/project-local-canonical-adr-lifecycle-adr.md, Accepted
Revision 4, SS5.2a).

Pure domain types and checks -- no database, no filesystem. The durable
record lives in PostgreSQL (`adr_review_evidence`, owned by `ChatStore`
next to `chat_runs`), OUTSIDE the agent-writable Workspace. It is a
Supporting Entity: an append-only audit record of one real Review
Execution result, with no lifecycle, no transitions and no acceptance.

Trust model: the Workspace Artifact manifest, the Review report prose, a
caller-supplied role string and a `completed` Run status are NOT evidence of
a Review `PASS`. Only a record created by the server-owned
`adr_review/record_review` capability inside a governed ADR Review Run, and
re-verified against `chat_runs` at promotion, is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

ADR_REVIEW_ROLE: Final = "ADR Review"

# The four canonical verdicts of `roles/adr-review.md`. Only PASS is
# promotion-eligible; "PASS WITH NON-BLOCKING NOTES" is deliberately NOT a
# structured value (the notes live in the human-readable report).
VERDICT_PASS: Final = "PASS"
CANONICAL_REVIEW_VERDICTS: Final[tuple[str, ...]] = (
    VERDICT_PASS,
    "APPROVED WITH REQUIRED CHANGES",
    "REJECTED",
    "BLOCKED BY MISSING EVIDENCE",
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_REVISION_RE = re.compile(r"[0-9]{1,4}")


@dataclass(frozen=True)
class AdrReviewEvidence:
    """One authoritative Review Evidence record (ADR SS5.2a schema)."""

    review_artifact_id: str
    review_artifact_sha256: str
    run_id: str
    message_id: str
    invocation_index: int
    project_id: str
    workspace_id: str
    candidate_artifact_id: str
    candidate_revision: str
    candidate_sha256: str
    verdict: str


@dataclass(frozen=True)
class ReviewRunAuthority:
    """What `chat_runs` (+ its Chat's Project/Workspace) persistently says
    about a Run. The role is always re-read from here, never trusted from a
    caller or from the evidence record."""

    run_id: str
    effective_role: str | None
    project_id: str | None
    workspace_id: str | None


def evidence_is_well_formed(evidence: AdrReviewEvidence) -> bool:
    """Closed-schema check; a malformed record is treated as absent."""
    texts = (
        evidence.review_artifact_id,
        evidence.run_id,
        evidence.message_id,
        evidence.project_id,
        evidence.workspace_id,
        evidence.candidate_artifact_id,
    )
    return (
        all(isinstance(value, str) and value.strip() for value in texts)
        and isinstance(evidence.invocation_index, int)
        and not isinstance(evidence.invocation_index, bool)
        and evidence.invocation_index >= 1
        and bool(_SHA256_RE.fullmatch(evidence.review_artifact_sha256 or ""))
        and bool(_SHA256_RE.fullmatch(evidence.candidate_sha256 or ""))
        and bool(_REVISION_RE.fullmatch(evidence.candidate_revision or ""))
        and evidence.verdict in CANONICAL_REVIEW_VERDICTS
    )
