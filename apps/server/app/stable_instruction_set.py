"""Session-Scoped Stable Instruction Delivery (docs/decisions/
session-scoped-stable-instruction-delivery-adr.md, Accepted Revision 2),
Slice 1 / Claude: the single renderer of the Stable Instruction Set (SIS),
its SIS identity, the closed native-delivery qualification table, the
per-provider feature flag, the identity comparison, and the ephemeral
content-addressed instruction file.

SIS is a deterministic DERIVED runtime rendering (ADR I1) of the canonical
sources -- `AGENTS.md`, `roles/*.md`, the managed-machine policy (all via the
Run's governance snapshot) -- and the code-owned Execution Contract (Tool
catalog, Tool Invocation contract, Outcome contract, static Producer and
Artifact-usage rules). It is never a second source of truth and is never
materialized inside a Workspace (ADR SS5.3).

Slice 1 delivers it to Claude Code. Amendment 2 (ADR SS19) extends the same
renderer, identity and checks to Codex `native_console` (app-server
`developerInstructions`) and Qwen (identity file, both execution paths); the
provider-specific static Producer rules are the only rendering difference
(ADR SS19.2 item 2). Every other provider -- and Codex headless -- stays on
`conversation_legacy` (ADR SS5.9, SS13, SS19).
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from . import (
    claude_artifact_producer,
    codex_artifact_producer,
    codex_outcome_declaration,
    qwen_artifact_producer,
    qwen_native_artifact_staging,
)
from . import (
    tool_invocation_catalog,
    tool_invocation_declaration,
    workspace_artifact_catalog,
    workspace_memory_catalog,
)
from .product_run_confinement import QWEN_SYSTEM_IDENTITY_ENV  # noqa: F401 -- ADR SS19.4 variable name
from .role_execution import GovernanceSnapshot, render_governance_blocks

# ADR SS5.4 item 3: the version of the SIS format/template and the
# governance/Execution-Contract wrapper below. MUST be bumped whenever the
# text this module (or any static block it composes) renders changes
# deliberately; any bump is a material identity change (new Run -> fresh
# native session, established Run -> fail closed).
# Version 2: the code-owned Execution Contract now carries the Platform
# Completion Contract (Run Completion Contract ADR SS5.5/SS22.4).
# Version 3: the static Artifact usage rules now carry the direct-reading
# contract for existing Artifacts (`.artifacts/.manifest.json`, read-only).
INSTRUCTION_RENDERER_VERSION = 3

DELIVERY_MODE_NATIVE_SYSTEM = "native_system"
DELIVERY_MODE_CONVERSATION_LEGACY = "conversation_legacy"

# ADR SS5.8 / SS5.4 failure reasons (values of the existing chat_runs
# `failure_reason` vocabulary; no new Run state).
FAILURE_REASON_INSTRUCTION_DELIVERY_UNAVAILABLE = "instruction_delivery_unavailable"
FAILURE_REASON_STABLE_INSTRUCTION_IDENTITY_CHANGED = "stable_instruction_identity_changed"
FAILURE_REASON_GOVERNANCE_CONTEXT_CHANGED = "governance_context_changed"

# ADR SS5.10 continuation-decision vocabulary.
DECISION_RESUMED = "resumed"
DECISION_FRESH_NO_CANDIDATE = "fresh_no_candidate"
DECISION_FRESH_IDENTITY_MISMATCH = "fresh_identity_mismatch"
DECISION_REJECTED_IDENTITY_MISMATCH = "rejected_identity_mismatch"
# A pre-provider rejection for a delivery failure (ADR SS5.8: "отказ
# доставки" must stay distinguishable from an identity change).
DECISION_REJECTED_DELIVERY_UNAVAILABLE = "rejected_delivery_unavailable"

CLAUDE_NATIVE_SESSION_PROVIDER = "claude-code"
CODEX_NATIVE_SESSION_PROVIDER = "codex"
QWEN_NATIVE_SESSION_PROVIDER = "qwen-code"

# ADR SS13 Slice 1 item 6 / SS19.2 item 1: per-provider enablement flag, OFF by
# default. It determines the delivery mode of NEW Runs only (ADR SS14); it
# never changes the mode of an established Run. The flags are independent.
CLAUDE_NATIVE_SIS_ENABLED_ENV = "CRAFTCORE_CLAUDE_NATIVE_SIS_ENABLED"
CODEX_NATIVE_SIS_ENABLED_ENV = "CRAFTCORE_CODEX_NATIVE_SIS_ENABLED"
QWEN_NATIVE_SIS_ENABLED_ENV = "CRAFTCORE_QWEN_NATIVE_SIS_ENABLED"
_NATIVE_SIS_FLAG_ENV: dict[str, str] = {
    CLAUDE_NATIVE_SESSION_PROVIDER: CLAUDE_NATIVE_SIS_ENABLED_ENV,
    CODEX_NATIVE_SESSION_PROVIDER: CODEX_NATIVE_SIS_ENABLED_ENV,
    QWEN_NATIVE_SESSION_PROVIDER: QWEN_NATIVE_SIS_ENABLED_ENV,
}

# ADR SS19.2 item 1: the execution paths on which a provider's native delivery
# exists. Codex headless `codex exec` stays `conversation_legacy`; Qwen has a
# native channel on both paths. `None` = Claude, whose path is decided AFTER the
# mode (its native console requires native SIS), so it is not path-gated here.
_NATIVE_PATHS: dict[str, frozenset[str] | None] = {
    CLAUDE_NATIVE_SESSION_PROVIDER: None,
    CODEX_NATIVE_SESSION_PROVIDER: frozenset({"native_console"}),
    QWEN_NATIVE_SESSION_PROVIDER: frozenset({"headless", "native_console"}),
}

# ADR SS5.3: the ephemeral instruction file lives in a CraftCore directory
# OUTSIDE every Workspace/agent-writable tree, readable inside the
# confinement (`--ro-bind / /`; deliberately not /tmp, /run, /root or the
# repository, which the confinement masks or replaces).
INSTRUCTION_FILE_DIR_ENV = "CRAFTCORE_INSTRUCTION_FILE_DIR"
DEFAULT_INSTRUCTION_FILE_DIR = Path("/var/lib/craftcore/stable-instructions")

# ADR SS5.9 (operator-approved amendment): the code-owned qualification is a
# per-provider MINIMUM CLI version only -- the earliest release on which native
# instruction delivery (`--append-system-prompt-file` +
# `--system-prompt-snapshot off`) was canary-proven (ADR SS2.3, SS15). There is
# deliberately NO maximum, minor-version ceiling or patch allowlist: a routine
# CLI update must never disable native delivery solely because the version
# number grew. A real delivery failure is still caught by the per-launch
# validation (file hash, readable-in-confinement, argv carries the flag) and
# fails closed with `instruction_delivery_unavailable`. An undetected or
# unparsable version is never qualified (the minimum cannot be checked).
# Anything not covered is `conversation_legacy`. Raising the minimum IS the
# emergency revocation (ADR SS14).
# ADR SS19.2 item 6: Codex and Qwen get the same lower-bound-only table. The
# values are the CLI versions installed when Amendment 2 was implemented (Codex
# 0.164.0 -- its schema carries `developerInstructions`/`config` on
# `thread/start` and `thread/resume`; Qwen 0.25.3 -- its bundle reads
# `QWEN_SYSTEM_IDENTITY_MD`). They are NOT live-canary proof (Gate G6): they are
# the lowest version the host has locally inspected, to be raised or confirmed
# by the G4/G6 canary before the provider flag is enabled.
_NATIVE_MINIMUM_CLI_VERSION: dict[str, tuple[int, int, int]] = {
    CLAUDE_NATIVE_SESSION_PROVIDER: (2, 1, 289),
    CODEX_NATIVE_SESSION_PROVIDER: (0, 164, 0),
    QWEN_NATIVE_SESSION_PROVIDER: (0, 25, 3),
}

_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_cli_version(text: str | None) -> tuple[int, int, int] | None:
    if not text:
        return None
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def is_native_delivery_qualified(provider: str, cli_version: tuple[int, int, int] | None) -> bool:
    minimum = _NATIVE_MINIMUM_CLI_VERSION.get(provider)
    if cli_version is None or minimum is None:
        return False
    return cli_version >= minimum


def native_sis_flag_enabled(provider: str, environ: Mapping[str, str] | None = None) -> bool:
    flag = _NATIVE_SIS_FLAG_ENV.get(provider)
    if flag is None:
        return False
    source = environ if environ is not None else os.environ
    return source.get(flag, "").strip().lower() in {"1", "true", "yes", "on"}


def native_delivery_exists_on_path(provider: str, execution_path: str | None) -> bool:
    """ADR SS19.2 item 1: whether the provider has a native SIS channel on the
    (already decided) execution path. Claude is not path-gated."""
    if provider not in _NATIVE_PATHS:
        return False
    paths = _NATIVE_PATHS[provider]
    return paths is None or execution_path in paths


def resolve_new_run_delivery_mode(
    provider: str,
    cli_version: tuple[int, int, int] | None,
    environ: Mapping[str, str] | None = None,
    execution_path: str | None = None,
) -> str:
    """ADR SS5.9/SS14/SS19.2: the mode of a NEW Run -- `native_system` only when
    the provider's flag is on AND its CLI version is qualified AND (Codex/Qwen)
    the already-decided execution path has a native channel; otherwise
    `conversation_legacy`. Never consulted for an established Run.
    """
    if (
        native_sis_flag_enabled(provider, environ)
        and native_delivery_exists_on_path(provider, execution_path)
        and is_native_delivery_qualified(provider, cli_version)
    ):
        return DELIVERY_MODE_NATIVE_SYSTEM
    return DELIVERY_MODE_CONVERSATION_LEGACY


_cli_version_cache: dict[tuple[str, int, int], tuple[int, int, int] | None] = {}


def detect_cli_version(executable: str) -> tuple[int, int, int] | None:
    """`<executable> --version`, parsed. Cached per (resolved path, mtime,
    size) so a CLI upgrade is noticed without a backend restart. Blocking:
    call through `asyncio.to_thread` from async code.
    """
    import shutil

    path = shutil.which(executable)
    if path is None:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key in _cli_version_cache:
        return _cli_version_cache[key]
    try:
        completed = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=15, check=False
        )
        version = parse_cli_version(completed.stdout) if completed.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        version = None
    _cli_version_cache[key] = version
    return version


def format_cli_version(version: tuple[int, int, int] | None) -> str | None:
    return None if version is None else ".".join(str(part) for part in version)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_EXECUTION_CONTRACT_OPEN = "[CraftCore Execution Contract]"
_EXECUTION_CONTRACT_CLOSE = "[/CraftCore Execution Contract]"


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ADR SS19.2 item 2: the one renderer is parameterized by the provider variant;
# the variants differ ONLY in the static Producer rules (the artifact channel of
# that provider path). `claude` is the Slice 1 rendering and stays byte-for-byte
# unchanged.
CONTRACT_VARIANT_CLAUDE = "claude"
CONTRACT_VARIANT_CODEX = "codex"
CONTRACT_VARIANT_QWEN_NATIVE = "qwen_native"
CONTRACT_VARIANT_QWEN_HEADLESS = "qwen_headless"


def contract_variant_for(provider: str, execution_path: str | None) -> str:
    """The Execution Contract variant of a native session provider on an
    execution path. Unknown providers have no native SIS (ADR SS5.9)."""
    if provider == CLAUDE_NATIVE_SESSION_PROVIDER:
        return CONTRACT_VARIANT_CLAUDE
    if provider == CODEX_NATIVE_SESSION_PROVIDER:
        return CONTRACT_VARIANT_CODEX
    if provider == QWEN_NATIVE_SESSION_PROVIDER:
        return CONTRACT_VARIANT_QWEN_NATIVE if execution_path == "native_console" else CONTRACT_VARIANT_QWEN_HEADLESS
    raise ValueError(f"no stable instruction set variant for provider {provider!r}")


def _static_producer_rules(variant: str) -> str:
    if variant == CONTRACT_VARIANT_CLAUDE:
        return claude_artifact_producer.static_instruction_text()
    if variant == CONTRACT_VARIANT_CODEX:
        return codex_artifact_producer.static_instruction_text()
    if variant == CONTRACT_VARIANT_QWEN_NATIVE:
        return qwen_native_artifact_staging.static_instruction_text()
    if variant == CONTRACT_VARIANT_QWEN_HEADLESS:
        return qwen_artifact_producer.static_instruction_text()
    raise ValueError(f"unknown Execution Contract variant {variant!r}")


def render_execution_contract(variant: str = CONTRACT_VARIANT_CLAUDE) -> str:
    """ADR SS5.2: Tool Invocation contract + Tool catalog + static Artifact
    usage rules + static Producer rules + Outcome contract. Code-owned,
    deterministic, identical for every role. The dynamic Artifact LIST and
    the per-invocation staging path are NOT here (they are dynamic input).
    `variant` selects only the provider's static Producer rules (ADR SS19.2).
    The Qwen headless structured-output rule keeps its legacy position as the
    LAST instruction (it also governs where other fenced blocks go).
    """
    producer = _static_producer_rules(variant)
    sections = [
        tool_invocation_declaration.instruction_text(tool_result_continuation=True),
        tool_invocation_catalog.instruction_text(),
        workspace_artifact_catalog.static_instruction_text(),
        workspace_memory_catalog.static_instruction_text(),
    ]
    outcome = codex_outcome_declaration.instruction_text()
    if variant == CONTRACT_VARIANT_QWEN_HEADLESS:
        sections.extend([outcome, producer])
    else:
        sections.extend([producer, outcome])
    body = "\n\n".join(section for section in sections if section)
    return f"{_EXECUTION_CONTRACT_OPEN}\n{body}\n{_EXECUTION_CONTRACT_CLOSE}"


@dataclass(frozen=True)
class SisIdentity:
    """ADR SS5.4: the SIS identity -- the existing governance identity, plus
    `execution_contract_hash`, `instruction_renderer_version`,
    `instruction_delivery_mode` and the integrity fingerprint
    `stable_instruction_set_hash`. Hashes/metadata only; never SIS text.
    """

    governance_provenance_version: int | None
    effective_role: str | None
    effective_role_contract_hash: str | None
    effective_agents_md_hash: str | None
    managed_machine_policy_hash: str | None
    managed_machine_destination_kind: str | None
    managed_machine_destination_id: str | None
    execution_contract_hash: str | None
    instruction_renderer_version: int | None
    instruction_delivery_mode: str
    stable_instruction_set_hash: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "governance_provenance_version": self.governance_provenance_version,
            "effective_role": self.effective_role,
            "effective_role_contract_hash": self.effective_role_contract_hash,
            "effective_agents_md_hash": self.effective_agents_md_hash,
            "managed_machine_policy_hash": self.managed_machine_policy_hash,
            "managed_machine_destination_kind": self.managed_machine_destination_kind,
            "managed_machine_destination_id": self.managed_machine_destination_id,
            "execution_contract_hash": self.execution_contract_hash,
            "instruction_renderer_version": self.instruction_renderer_version,
            "instruction_delivery_mode": self.instruction_delivery_mode,
            "stable_instruction_set_hash": self.stable_instruction_set_hash,
        }


_GOVERNANCE_COMPONENTS = (
    "governance_provenance_version",
    "effective_role",
    "effective_role_contract_hash",
    "effective_agents_md_hash",
    "managed_machine_policy_hash",
    "managed_machine_destination_kind",
    "managed_machine_destination_id",
)
_NON_GOVERNANCE_COMPONENTS = (
    "execution_contract_hash",
    "instruction_renderer_version",
    "instruction_delivery_mode",
    "stable_instruction_set_hash",
)


@dataclass(frozen=True)
class StableInstructionSet:
    """The rendered SIS and its identity. `data` is the exact UTF-8 byte
    sequence delivered (and hashed) -- `stable_instruction_set_hash` is
    SHA-256 of `data`.
    """

    text: str
    data: bytes
    identity: SisIdentity


def render_stable_instruction_set(
    governance: GovernanceSnapshot | None, variant: str = CONTRACT_VARIANT_CLAUDE
) -> StableInstructionSet:
    """ADR SS5.2/SS5.3/SS19.2: the one renderer. Governance bytes come from the
    Run's snapshot (read once per Run, hashed exactly as delivered); the
    Execution Contract from the current code, in the provider `variant`. A
    non-governed Run (no role, no managed-machine policy) yields the Execution
    Contract alone.
    """
    governance_blocks = render_governance_blocks(governance)
    execution_contract = render_execution_contract(variant)
    text = f"{governance_blocks}\n\n{execution_contract}" if governance_blocks else execution_contract
    data = text.encode("utf-8")
    identity = SisIdentity(
        governance_provenance_version=(
            governance.governance_provenance_version if governance is not None else None
        ),
        effective_role=governance.effective_role if governance is not None else None,
        effective_role_contract_hash=(
            governance.effective_role_contract_hash if governance is not None else None
        ),
        effective_agents_md_hash=governance.effective_agents_md_hash if governance is not None else None,
        managed_machine_policy_hash=(
            governance.managed_machine_policy_hash if governance is not None else None
        ),
        managed_machine_destination_kind=(
            governance.managed_machine_destination_kind if governance is not None else None
        ),
        managed_machine_destination_id=(
            governance.managed_machine_destination_id if governance is not None else None
        ),
        execution_contract_hash=_sha256_hex(execution_contract.encode("utf-8")),
        instruction_renderer_version=INSTRUCTION_RENDERER_VERSION,
        instruction_delivery_mode=DELIVERY_MODE_NATIVE_SYSTEM,
        stable_instruction_set_hash=_sha256_hex(data),
    )
    return StableInstructionSet(text=text, data=data, identity=identity)


def legacy_identity(governance: GovernanceSnapshot | None) -> SisIdentity:
    """The identity of a `conversation_legacy` Run (ADR SS5.4: the new
    components do not participate; only the delivery mode is recorded).
    """
    return SisIdentity(
        governance_provenance_version=(
            governance.governance_provenance_version if governance is not None else None
        ),
        effective_role=governance.effective_role if governance is not None else None,
        effective_role_contract_hash=(
            governance.effective_role_contract_hash if governance is not None else None
        ),
        effective_agents_md_hash=governance.effective_agents_md_hash if governance is not None else None,
        managed_machine_policy_hash=(
            governance.managed_machine_policy_hash if governance is not None else None
        ),
        managed_machine_destination_kind=(
            governance.managed_machine_destination_kind if governance is not None else None
        ),
        managed_machine_destination_id=(
            governance.managed_machine_destination_id if governance is not None else None
        ),
        execution_contract_hash=None,
        instruction_renderer_version=None,
        instruction_delivery_mode=DELIVERY_MODE_CONVERSATION_LEGACY,
        stable_instruction_set_hash=None,
    )


def verify_render_completeness(sis: StableInstructionSet, governance: GovernanceSnapshot | None) -> str | None:
    """ADR SS5.8 step 2 / I2: the rendered SIS must contain the complete
    governance bytes the identity hashes cover (no truncation). Returns a
    problem description or None.
    """
    if governance is None:
        return None
    for label, text, expected_hash in (
        ("AGENTS.md", governance.agents_md_text, governance.effective_agents_md_hash),
        ("role contract", governance.role_contract_text, governance.effective_role_contract_hash),
        ("managed-machine policy", governance.managed_machine_policy_text, governance.managed_machine_policy_hash),
    ):
        if expected_hash is None:
            continue
        if text is None or text not in sis.text:
            return f"the rendered instruction set does not contain the complete {label}"
    return None


def changed_identity_components(
    established: SisIdentity | Mapping[str, object] | None,
    current: SisIdentity,
) -> list[str]:
    """ADR SS5.4: every identity component that differs. `established` may
    be a SisIdentity or a mapping of persisted column values.
    """
    if established is None:
        return ["instruction_delivery_mode"]
    expected = established.as_dict() if isinstance(established, SisIdentity) else dict(established)
    actual = current.as_dict()
    return [
        name
        for name in (*_GOVERNANCE_COMPONENTS, *_NON_GOVERNANCE_COMPONENTS)
        if expected.get(name) != actual.get(name)
    ]


def classify_identity_change(changed: list[str]) -> str | None:
    """ADR SS5.4/SS5.8 precedence: any governance component -> the existing
    `governance_context_changed`; otherwise any other identity component ->
    `stable_instruction_identity_changed`; nothing changed -> None.
    """
    if not changed:
        return None
    if any(name in _GOVERNANCE_COMPONENTS for name in changed):
        return FAILURE_REASON_GOVERNANCE_CONTEXT_CHANGED
    return FAILURE_REASON_STABLE_INSTRUCTION_IDENTITY_CHANGED


def describe_failure_for_operator(reason: str, changed: list[str]) -> str:
    """Human-readable failure text (ADR SS5.4: not raw hashes)."""
    if reason == FAILURE_REASON_GOVERNANCE_CONTEXT_CHANGED:
        return (
            "the governance context (AGENTS.md, role contract, managed-machine policy or "
            "destination) changed since this run started"
        )
    if reason == FAILURE_REASON_STABLE_INSTRUCTION_IDENTITY_CHANGED:
        parts = []
        if "execution_contract_hash" in changed:
            parts.append("the execution contract (tool catalog / declaration protocol)")
        if "instruction_renderer_version" in changed:
            parts.append("the instruction renderer version")
        if "instruction_delivery_mode" in changed:
            parts.append("the instruction delivery mode")
        if not parts:
            parts.append("the stable instruction set")
        return (
            f"{' and '.join(parts)} changed since this run started, so it cannot continue "
            "under its established instructions"
        )
    return "the stable instructions could not be delivered through the native instruction channel"


# ---------------------------------------------------------------------------
# Ephemeral content-addressed instruction file (ADR SS5.3)
# ---------------------------------------------------------------------------


class InstructionDeliveryUnavailable(Exception):
    """ADR SS5.8: the SIS cannot be delivered for this launch (materialization
    or hash verification failed, path not readable inside the confinement,
    transport unsuitable). Maps to `instruction_delivery_unavailable`.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def instruction_file_dir() -> Path:
    raw = os.environ.get(INSTRUCTION_FILE_DIR_ENV)
    return Path(raw) if raw else DEFAULT_INSTRUCTION_FILE_DIR


@dataclass(frozen=True)
class MaterializedInstructionFile:
    path: Path
    sha256: str


def materialize_instruction_file(sis: StableInstructionSet) -> MaterializedInstructionFile:
    """Writes the SIS bytes to a private, content-addressed, per-launch file
    (a unique suffix avoids any collision between concurrent Runs that share
    a hash) outside every Workspace, mode 0600 in a 0700 directory, then
    re-reads and re-verifies its hash (ADR SS5.3/SS5.8 step 4). The caller
    removes it after the launch (`remove_instruction_file`).
    """
    directory = instruction_file_dir()
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, raw_path = tempfile.mkstemp(
            prefix=f"sis-{sis.identity.stable_instruction_set_hash}-", suffix=".md", dir=directory
        )
    except OSError as exc:
        raise InstructionDeliveryUnavailable(f"the instruction file could not be created: {exc}") from exc
    path = Path(raw_path)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(sis.data)
        os.chmod(path, 0o600)
        written = path.read_bytes()
    except OSError as exc:
        _remove_quietly(path)
        raise InstructionDeliveryUnavailable(f"the instruction file could not be written: {exc}") from exc
    digest = _sha256_hex(written)
    if digest != sis.identity.stable_instruction_set_hash or written != sis.data:
        _remove_quietly(path)
        raise InstructionDeliveryUnavailable("the instruction file failed hash verification after writing")
    return MaterializedInstructionFile(path=path, sha256=digest)


def reverify_instruction_file(materialized: MaterializedInstructionFile, expected_hash: str | None) -> None:
    """ADR SS5.8 step 4: re-check immediately before launch."""
    try:
        digest = _sha256_hex(materialized.path.read_bytes())
    except OSError as exc:
        raise InstructionDeliveryUnavailable(f"the instruction file is not readable: {exc}") from exc
    if digest != expected_hash:
        raise InstructionDeliveryUnavailable("the instruction file hash no longer matches the established identity")


def remove_instruction_file(materialized: MaterializedInstructionFile | None) -> None:
    if materialized is not None:
        _remove_quietly(materialized.path)


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
