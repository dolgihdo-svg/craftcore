"""Qwen-only inline-content Artifact support.

Real Agent Artifact Producer Phase 4, Qwen Code Inline-Content Artifact
Producer Architecture (docs/decisions/
real-agent-artifact-producer-phase4-qwen-code-inline-content-adr.md)
replaces the earlier write_file/staging-and-declaration mechanism (Qwen
Code Supersession, now Historical) with schema-validated structured
output: every Qwen Chat Run adds a fixed `--json-schema` flag requiring a
`reply` string and an optional `artifact` object, delivered inline,
base64-encoded, inside the model's own response -- never written to the
workspace filesystem by the model. This module owns that schema, the
fixed prompt instruction that accompanies it, and the server-side
integrity validation the accepted decision's SS2.6 requires.

This is an internal execution helper, not a generic producer framework.
Structurally parallel to, but independent of, codex_artifact_producer.py,
claude_artifact_producer.py, and mimo_artifact_producer.py. Duplication
between these modules is accepted and intentional at this stage.
"""

from __future__ import annotations

import base64
import binascii
import logging
import re
from dataclasses import dataclass

from .artifact_store import MAX_ARTIFACT_BYTES
from .codex_runner import ProducedArtifact

logger = logging.getLogger("ai_platform.qwen_artifact_producer")

MAX_ARTIFACT_FILENAME_LENGTH = 255

# Exact five-field artifact contract (ADR SS2.1 item 1, SS2.6 table).
# `structured_output` (the CLI's own synthetic tool, registered by
# `--json-schema`) enforces this shape via Ajv before the tool call is
# even accepted -- reaching this module's own validation below already
# proves JSON Schema conformance; it does not prove the declared
# values are truthful, which is exactly what that validation checks.
ARTIFACT_RESPONSE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "artifact": {
            "type": ["object", "null"],
            "properties": {
                "filename": {"type": "string"},
                "mime_type": {"type": "string"},
                "content_base64": {"type": "string"},
                "size_bytes": {"type": "integer"},
                "content_checksum": {"type": "string"},
            },
            "required": [
                "filename",
                "mime_type",
                "content_base64",
                "size_bytes",
                "content_checksum",
            ],
            "additionalProperties": False,
        },
    },
    "required": ["reply", "artifact"],
    "additionalProperties": False,
}

_MIME_TYPE_PATTERN = re.compile(r"^[\w.+-]+/[\w.+-]+$")


def build_json_schema_argument() -> str:
    """The literal `--json-schema=<value>` payload (no `@file` reference --
    confirmed live that the CLI's yargs parser accepts an inline JSON
    literal through the same `=`-bound single-argv-element form already
    used for `--prompt=`, avoiding any new filesystem write). Kept as a
    plain function (not a module-level pre-serialized constant) so tests
    can assert on `ARTIFACT_RESPONSE_SCHEMA` directly without depending on
    JSON key ordering.
    """
    import json

    return json.dumps(ARTIFACT_RESPONSE_SCHEMA)


def static_instruction_text() -> str:
    """The whole structured-output instruction is static (it names no per-call
    value): SIS ADR SS19.2 item 2 delivers it in the Stable Instruction Set for
    the Qwen headless path. `augment_prompt` below appends exactly this text."""
    return (
        "Respond only through the required structured schema (`reply`, and "
        "`artifact` when delivering a file). You may use your file and shell "
        "tools for ordinary Workspace work (reading and editing project files, "
        "running commands and Python, installing dependencies), but do not use "
        "write_file, edit, or any shell command to create or deliver an "
        "Artifact -- Artifact file content is delivered only through the "
        "schema's `artifact` field.\n"
        "Always populate `reply` with your ordinary chat message text, even "
        "when also delivering a file. If any other instruction above requires "
        "your reply to contain a specific fenced block (for example a "
        "`workspace_update_proposal` block), include it inside the `reply` "
        "string value itself, correctly JSON-string-escaped -- never as a "
        "separate field.\n"
        "Only include `artifact` when you are intentionally delivering a "
        "file; otherwise set it to null.\n"
        "When delivering a file, populate all five `artifact` fields:\n"
        "- filename: the file's name.\n"
        "- mime_type: the file's MIME type.\n"
        "- content_base64: the standard base64 encoding of the exact file "
        "content bytes.\n"
        "- size_bytes: the exact number of bytes in the file content before "
        "base64 encoding.\n"
        "- content_checksum: add together the byte value (0-255) of every "
        "byte in the exact file content, take the total modulo 256, and "
        'write the result as a decimal integer string (for example "137").'
    )


def augment_prompt(prompt: str) -> str:
    """Append the fixed instruction requiring every response -- with or
    without a file -- to go through the `--json-schema`-enforced
    structured schema (ADR SS2.1 item 3). Revision 2 (SS19.2 item 2) narrowed
    the prohibition: `write_file`/`edit`/shell remain forbidden as a way to
    create or deliver an *Artifact*, but ordinary Workspace work with files
    and commands is no longer forbidden. Also states, per ADR SS2.5, that any fenced block a
    separate, existing prompt instruction (e.g. `workspace_update_proposal`)
    requires belongs inside the `reply` string value, not as a sibling
    field -- `augment_prompt` composes on top of whatever instructions the
    caller already appended to `prompt`, it does not know their content.
    """
    return f"{prompt}\n\n{static_instruction_text()}"


def compute_content_checksum(content: bytes) -> str:
    """`sum_mod256`: sum of every decoded byte value (0-255), modulo 256,
    formatted as a decimal integer string. Selected by the bounded
    checksum-algorithm experiment required by ADR SS2.6 (Implementation
    precondition) -- the only one of three tested candidates (alongside
    unmodified SHA-256 and a byte-XOR checksum) with zero checksum-value
    mismatches across every trial that reached a complete response, and
    the highest completion rate at every tested content size.
    """
    return str(sum(content) % 256)


def _decode_base64_strict(value: str) -> bytes | None:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def _is_valid_mime_type(value: str) -> bool:
    if not value or len(value) > 255:
        return False
    return bool(_MIME_TYPE_PATTERN.match(value))


def _validate_filename(filename: str) -> str | None:
    if not filename:
        return "empty"
    if len(filename) > MAX_ARTIFACT_FILENAME_LENGTH:
        return "length"
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in filename):
        return "control_character"
    if filename in {".", ".."}:
        return "traversal"
    if filename.startswith("/"):
        return "absolute_path"
    if "/" in filename or "\\" in filename:
        return "nested_path"
    return None


@dataclass(frozen=True)
class ArtifactRejection:
    """Diagnostic-only: why `artifact` was rejected. Never surfaced to the
    user or turned into a Chat Run failure (ADR SS2.1 item 4, SS2.6) --
    logged, and the caller falls back to a text-only reply.
    """

    reason: str


def extract_artifact(structured: dict) -> tuple[ProducedArtifact | None, ArtifactRejection | None]:
    """Validate and decode the `artifact` field of a schema-conformant
    `structured_result` dict (ADR SS2.1 item 4, SS2.6). Returns
    `(ProducedArtifact, None)` on success, `(None, None)` when no artifact
    was offered (`artifact` is `null`/absent -- an ordinary reply-only
    turn), or `(None, ArtifactRejection)` when an artifact was offered but
    failed validation.

    Every check here is a *self-consistency* check the server independently
    recomputes and compares against values the model itself declared -- not
    an independent cryptographic attestation of the originally intended
    content (ADR SS2.6). This function never raises on malformed input; it
    only ever rejects.
    """
    artifact = structured.get("artifact")
    if artifact is None:
        return None, None
    if not isinstance(artifact, dict):
        return None, ArtifactRejection("artifact_not_object")

    filename = artifact.get("filename")
    mime_type = artifact.get("mime_type")
    content_b64 = artifact.get("content_base64")
    size_bytes = artifact.get("size_bytes")
    checksum = artifact.get("content_checksum")

    if not isinstance(filename, str):
        return None, ArtifactRejection("filename_not_string")
    filename_reason = _validate_filename(filename)
    if filename_reason is not None:
        return None, ArtifactRejection(f"filename_{filename_reason}")

    if not isinstance(mime_type, str) or not _is_valid_mime_type(mime_type):
        return None, ArtifactRejection("mime_type_invalid")

    if not isinstance(content_b64, str):
        return None, ArtifactRejection("content_base64_not_string")

    decoded = _decode_base64_strict(content_b64)
    if decoded is None:
        return None, ArtifactRejection("base64_invalid_syntax")

    if base64.b64encode(decoded).decode("ascii") != content_b64:
        return None, ArtifactRejection("base64_not_canonical")

    if len(decoded) > MAX_ARTIFACT_BYTES:
        return None, ArtifactRejection("oversized")

    if not isinstance(size_bytes, int) or isinstance(size_bytes, bool):
        return None, ArtifactRejection("size_bytes_malformed")
    if size_bytes != len(decoded):
        return None, ArtifactRejection("size_bytes_mismatch")

    if not isinstance(checksum, str) or not checksum.strip():
        return None, ArtifactRejection("checksum_missing_or_malformed")

    expected_checksum = compute_content_checksum(decoded)
    if checksum.strip() != expected_checksum:
        return None, ArtifactRejection("checksum_mismatch")

    return ProducedArtifact(filename=filename, mime_type=mime_type, content=decoded), None
