"""Role Execution Foundation (docs/decisions/role-execution-foundation-adr.md):
the backend-owned Canonical Execution Role Inventory, per-Run role
resolution, and the deterministic, provider-neutral governance snapshot/
injection mechanism for real Chat execution.

This is entirely separate from platform_role_store.py's `platform_roles`
table (Role-Aware Prompt Builder Phases 1-3), which remains the Prompt
Builder's own role library and is never read here (ADR SS3.4/SS3.5/SS5.1).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Literal, Protocol

from .path_safety import is_path_inside_directory

# ADR SS3.7: bumped only if a future revision changes what the governance-
# identity tuple (effective_role/effective_role_contract_hash/
# effective_agents_md_hash) means -- this ADR fixes only version 1's
# meaning. Differing versions are never treated as compatible (SS3.12).
GOVERNANCE_PROVENANCE_VERSION = 1

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ROLES_DIR = _REPO_ROOT / "roles"
_AGENTS_MD_PATH = _REPO_ROOT / "AGENTS.md"

# ADR SS3.4: an explicit, backend-owned mapping entry per canonical role --
# never computed by concatenating a client-supplied or normalized-selector
# string onto a directory prefix. The shared (Public Core) inventory is the
# nine roles below, in AGENTS.md's declared order. Kept in sync with
# AGENTS.md/roles/*.md by Role Maintenance, not by this module reading either
# at runtime.
_PUBLIC_ROLE_DEFINITIONS: tuple[tuple[str, str], ...] = (
    ("Discovery", "roles/discovery.md"),
    ("ADR", "roles/adr.md"),
    ("ADR Review", "roles/adr-review.md"),
    ("Commit", "roles/commit.md"),
    ("Implementation", "roles/implementation.md"),
    ("Implementation Review", "roles/implementation-review.md"),
    ("Browser Verification", "roles/browser-verification.md"),
    ("Documentation", "roles/documentation.md"),
    ("Prompt", "roles/prompt.md"),
)

# Public Distribution ADR §5.7.1 seam S-5 / §6.5: the roles of the excluded
# subsystems are defined by two optional private leaf modules, each loaded by
# an explicit, name-checked `except ModuleNotFoundError` (a missing dependency
# of ANY OTHER module is re-raised, never taken for absence). Where a module
# is absent its roles are simply not in the inventory: an explicit selection
# fails closed (state A -> CanonicalRoleResolutionError) and a first-line match
# is "no role" (state C). No filesystem probing selects the edition.
try:
    _managed_machine_governance = import_module(f"{__package__}.managed_machine_governance")
except ModuleNotFoundError as _managed_machine_governance_error:
    if _managed_machine_governance_error.name != f"{__package__}.managed_machine_governance":
        raise
    _managed_machine_governance = None

try:
    _PRIVATE_ROLE_DEFINITIONS = import_module(f"{__package__}.private_role_definitions").PRIVATE_ROLE_DEFINITIONS
except ModuleNotFoundError as _private_role_definitions_error:
    if _private_role_definitions_error.name != f"{__package__}.private_role_definitions":
        raise
    _PRIVATE_ROLE_DEFINITIONS = ()

# The full canonical inventory: public roles, then (private edition) the
# managed-machine working roles, then the remaining private roles -- the
# original 13-role order of the private edition, unchanged.
_CANONICAL_ROLE_DEFINITIONS: tuple[tuple[str, str], ...] = (
    _PUBLIC_ROLE_DEFINITIONS
    + (_managed_machine_governance.MANAGED_MACHINE_ROLE_DEFINITIONS if _managed_machine_governance is not None else ())
    + _PRIVATE_ROLE_DEFINITIONS
)


def _normalize_role_name(name: str) -> str:
    # Same normalized, case-insensitive, trimmed matching AGENTS.md's own
    # Role-Based Execution section already defines, and that
    # platform_role_store._normalize_role_name() already applies -- reused
    # here, not a third, independently invented rule (ADR SS3.4).
    return name.strip().casefold()


@dataclass(frozen=True)
class CanonicalExecutionRole:
    """One resolved entry from the Canonical Execution Role Inventory."""

    name: str
    normalized_selector: str
    relative_path: str


class CanonicalRoleInventoryError(Exception):
    """Implementation Review correction (Blocker 2): the static Canonical
    Execution Role Inventory itself is invalid -- two or more definitions
    normalize to the same selector name. ADR SS3.4's own required
    resolution step 4: "an inventory state that could ever produce more
    than one candidate for the same normalized name is itself invalid and
    fails closed rather than picking one arbitrarily." Raised eagerly, at
    inventory-build time, never deferred to first-resolution time -- an
    ambiguous inventory must never appear to work correctly for the
    entries that happen not to collide.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _build_canonical_role_inventory(
    definitions: tuple[tuple[str, str], ...],
) -> dict[str, CanonicalExecutionRole]:
    """Builds the normalized-selector -> CanonicalExecutionRole mapping
    with explicit duplicate detection (Implementation Review correction,
    Blocker 2) -- replaces a dict comprehension, which would silently let
    a later definition overwrite an earlier one sharing the same
    normalized selector. The first colliding definition encountered is
    never kept, the later one is never kept either, and neither is
    silently dropped in favor of the other: any collision raises
    CanonicalRoleInventoryError immediately, deterministically, and the
    whole inventory is treated as invalid -- not just the two colliding
    entries. Uses `_normalize_role_name` -- the exact same normalization
    already used for resolving a submitted role identifier (ADR SS3.4) --
    never a second, independently defined rule.
    """

    inventory: dict[str, CanonicalExecutionRole] = {}
    for name, relative_path in definitions:
        normalized = _normalize_role_name(name)
        if normalized in inventory:
            colliding_entry = inventory[normalized]
            raise CanonicalRoleInventoryError(
                "Canonical execution-role inventory is ambiguous: "
                f"{colliding_entry.name!r} and {name!r} both normalize to the "
                f"same selector {normalized!r}."
            )
        inventory[normalized] = CanonicalExecutionRole(
            name=name, normalized_selector=normalized, relative_path=relative_path
        )
    return inventory


_CANONICAL_ROLES_BY_NORMALIZED_NAME: dict[str, CanonicalExecutionRole] = _build_canonical_role_inventory(
    _CANONICAL_ROLE_DEFINITIONS
)


def list_canonical_execution_roles() -> list[CanonicalExecutionRole]:
    """The Canonical Execution Role API's own source (ADR SS3.5): every
    canonical role, in AGENTS.md's declared order. Never includes a
    `platform_roles`-only row (Product Strategist, by name) -- this list is
    derived entirely from the static inventory above, which
    `platform_roles` is never consulted to build.
    """

    return [_CANONICAL_ROLES_BY_NORMALIZED_NAME[_normalize_role_name(name)] for name, _ in _CANONICAL_ROLE_DEFINITIONS]


class CanonicalRoleResolutionError(Exception):
    """A submitted role identifier failed canonical resolution (ADR SS3.4).

    Raised for: no matching inventory entry; a resolved path escaping the
    canonical `roles/` directory; a missing, non-regular, or unreadable
    file. Every case fails closed -- the caller must never create a
    ChatRun or invoke a provider after catching this.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def resolve_canonical_role(identifier: str) -> CanonicalExecutionRole:
    """Resolves `identifier` against the Canonical Execution Role Inventory
    (ADR SS3.4), enforcing containment/no-symlink-escape and file-validity
    before returning. Raises CanonicalRoleResolutionError, fail-closed, for
    any step that does not succeed. Never accepts, and never derives, a
    filesystem path from `identifier` itself.
    """

    normalized = _normalize_role_name(identifier)
    entry = _CANONICAL_ROLES_BY_NORMALIZED_NAME.get(normalized)
    if entry is None:
        raise CanonicalRoleResolutionError(f"{identifier!r} is not a canonical execution role.")

    resolved_path = (_REPO_ROOT / entry.relative_path).resolve()
    roles_dir_resolved = _ROLES_DIR.resolve()
    if not is_path_inside_directory(resolved_path, roles_dir_resolved):
        raise CanonicalRoleResolutionError(
            f"Canonical role file for {entry.name!r} resolves outside the canonical roles directory."
        )
    if not resolved_path.is_file():
        raise CanonicalRoleResolutionError(f"Canonical role file for {entry.name!r} is missing or not a regular file.")
    try:
        resolved_path.read_bytes()
    except OSError as exc:
        raise CanonicalRoleResolutionError(f"Canonical role file for {entry.name!r} is not readable: {exc}") from exc

    return entry


def try_resolve_canonical_role(identifier: str) -> CanonicalExecutionRole | None:
    """The legacy first-line-fallback variant of resolve_canonical_role()
    (ADR SS3.3 state C): a name that does not match any inventory entry at
    all is simply "no role" for this caller -- not a fail-closed error.
    Any failure *past* the name-match step (containment, missing/unreadable
    file) still fails closed by raising CanonicalRoleResolutionError,
    exactly like the explicit-selection path -- a matched-but-broken
    canonical role must never be silently treated as "no role selected."
    """

    normalized = _normalize_role_name(identifier)
    if normalized not in _CANONICAL_ROLES_BY_NORMALIZED_NAME:
        return None
    return resolve_canonical_role(identifier)


RoleSelectionState = Literal["role", "no_role"]


@dataclass(frozen=True)
class RoleRequestResolution:
    """The outcome of resolving a request's three-state role selection
    (ADR SS3.3) against the Canonical Execution Role Inventory. `state`
    reflects the wire-contract state that was actually decisive: "role"
    for state A or a state-C first-line match; "no_role" for state B or an
    unresolved state C.
    """

    state: RoleSelectionState
    role: CanonicalExecutionRole | None

    @property
    def is_role_governed(self) -> bool:
        return self.state == "role"


def _first_non_empty_line(message: str) -> str:
    for line in message.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def resolve_role_request(
    *,
    message: str,
    role_selection_state: RoleSelectionState | None,
    role_selection_name: str | None,
) -> RoleRequestResolution:
    """ADR SS3.3: resolves the three-state role-selection wire contract.

    `role_selection_state` is None for state C (the value is absent
    entirely from the request) -- the caller is responsible for the
    discriminator/malformed-value validation that must already have
    happened at the request-model layer (models.RoleSelectionRequest)
    before this function is ever called; this function only implements
    the three *valid* states' own resolution semantics.
    """

    if role_selection_state == "role":
        # State A: explicit canonical role. The first non-empty line is
        # deliberately not parsed -- an explicit decision always wins.
        role = resolve_canonical_role(role_selection_name or "")
        return RoleRequestResolution(state="role", role=role)
    if role_selection_state == "no_role":
        # State B: explicit "No role" -- equally authoritative, and also
        # never parses the first non-empty line.
        return RoleRequestResolution(state="no_role", role=None)

    # State C: the role-selection value is absent entirely. Only here does
    # the existing first-line convention apply, unchanged from today's
    # direct-repository-workflow matching rule.
    first_line = _first_non_empty_line(message)
    if first_line:
        role = try_resolve_canonical_role(first_line)
        if role is not None:
            return RoleRequestResolution(state="role", role=role)
    return RoleRequestResolution(state="no_role", role=None)


class RunScopedDestination(Protocol):
    """A Run-scoped managed-machine destination, ALREADY resolved and
    validated server-side before ChatRun creation (Managed-Machine Governance
    and Device Connections ADR SS5.21b): structurally just `kind` and `id`.
    The concrete type (`managed_machine_governance.
    ResolvedManagedMachineDestination`) is private-edition; this shared
    Protocol only lets the Run flow carry one without importing it. Where the
    private module is absent no destination can exist and a supplied one
    fails closed (see `_require_managed_machine_governance`).
    """

    kind: str
    id: str


def _require_managed_machine_governance(reason: str):
    """The managed-machine governance module, or a fail-closed resolution
    error: a protected managed-machine governance state must never be
    silently ignored or downgraded to an ordinary Run."""

    if _managed_machine_governance is None:
        raise CanonicalRoleResolutionError(f"Managed-machine governance is not available in this edition: {reason}.")
    return _managed_machine_governance


@dataclass(frozen=True)
class GovernanceSnapshot:
    """ADR SS3.6: one atomic, immutable in-memory snapshot -- AGENTS.md and
    the active role contract's bytes, read once, hashed once, injected
    verbatim. Captured once per Run, immediately before the provider is
    invoked; never re-read for hashing or for delivery.
    """

    governance_provenance_version: int
    effective_role: str | None
    effective_role_contract_hash: str | None
    effective_agents_md_hash: str | None
    # Never persisted (ADR SS3.7: "this ADR does not require persisting a
    # full text snapshot") -- kept in memory only, for the one injection
    # that consumes it during this same Run.
    agents_md_text: str | None
    role_contract_text: str | None
    # Managed-Machine Governance and Device Connections ADR SS5.20: set once
    # per Run, only when the SS5.21a trigger fired (a managed-machine
    # working role, or an explicit Run-scoped managed-machine destination);
    # otherwise None. `managed_machine_policy_hash` is persisted on
    # `chat_runs` and is immutable for the Run's whole life, exactly like
    # `effective_role_contract_hash`; `managed_machine_policy_text` is kept
    # in memory only, for this same Run's one framing injection.
    # `managed_machine_destination_kind`/`_id` mirror the resolved SS5.21b
    # destination and are likewise immutable Run provenance.
    managed_machine_policy_hash: str | None = None
    managed_machine_policy_text: str | None = None
    managed_machine_destination_kind: str | None = None
    managed_machine_destination_id: str | None = None


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def capture_governance_snapshot(
    role: CanonicalExecutionRole | None,
    *,
    managed_machine_destination: RunScopedDestination | None = None,
) -> GovernanceSnapshot:
    """ADR SS3.6 steps 1-3: resolves the role file (already resolved by the
    caller via resolve_role_request(), re-resolved here defensively so the
    bytes hashed/injected are read at snapshot time, not carried from an
    earlier point in the request lifecycle), reads AGENTS.md and the role
    contract's bytes once each, and computes both hashes from those exact
    bytes. Called for every Run of a governance-delivery-capable provider,
    regardless of whether the outcome is role-governed or explicit "No
    role" (ADR SS3.7) -- `role=None` still produces a snapshot, with only
    `governance_provenance_version` set.

    Managed-Machine Governance and Device Connections ADR SS5.20/SS5.21a:
    `managed_machine_destination` is the already-resolved Run-scoped
    destination (or None). The managed-machine governance policy
    (roles/governed-execution.md) is hashed and captured into the snapshot
    when -- and only when -- the SS5.21a trigger fires:
      (A) `role` is a managed-machine working role (Storage Audit / Safe
          Cleanup / Deployment), OR
      (B) `managed_machine_destination` is not None.
    Device presence alone never reaches here as a destination: the caller
    passes a destination only when the current ChatRequest explicitly
    resolved one (SS5.21b.1). When neither trigger fires the four
    managed-machine fields stay None, exactly as for an ordinary Run.
    """

    managed_machine_policy_hash: str | None = None
    managed_machine_policy_text: str | None = None
    if _managed_machine_governance is None:
        # Public Core: there is no managed-machine context. A Run-scoped
        # destination can only have come from the private edition -- never
        # drop it and continue as an ordinary Run.
        if managed_machine_destination is not None:
            _require_managed_machine_governance("a Run-scoped managed-machine destination was supplied")
        managed_machine_active = False
    else:
        managed_machine_active = _managed_machine_governance.trigger_fires(role, managed_machine_destination)
        if managed_machine_active:
            try:
                managed_machine_policy_hash, managed_machine_policy_text = _managed_machine_governance.read_policy(
                    _REPO_ROOT
                )
            except OSError as exc:
                # A protected managed-machine Run never continues without its policy.
                raise CanonicalRoleResolutionError(
                    f"The managed-machine governance policy is missing or not readable: {exc}"
                ) from exc

    destination_kind = managed_machine_destination.kind if managed_machine_destination is not None else None
    destination_id = managed_machine_destination.id if managed_machine_destination is not None else None

    if role is None:
        agents_md_text: str | None = None
        if managed_machine_active:
            # ADR SS5.19: trigger (B) with no working role -- the
            # managed-machine policy still composes with AGENTS.md + no_role.
            # AGENTS.md text is needed for the framing injection; its hash
            # stays None so the SS3.12 "no role captured" marker semantics
            # (an unset effective_agents_md_hash == "this mechanism never
            # captured a role identity") are completely unchanged. The
            # managed-machine identity that separates this Run from an
            # ordinary no_role Run is carried by
            # `managed_machine_policy_hash` + destination, per SS5.20a.
            agents_md_text = _AGENTS_MD_PATH.resolve().read_bytes().decode("utf-8", errors="replace")
        return GovernanceSnapshot(
            governance_provenance_version=GOVERNANCE_PROVENANCE_VERSION,
            effective_role=None,
            effective_role_contract_hash=None,
            effective_agents_md_hash=None,
            agents_md_text=agents_md_text,
            role_contract_text=None,
            managed_machine_policy_hash=managed_machine_policy_hash,
            managed_machine_policy_text=managed_machine_policy_text,
            managed_machine_destination_kind=destination_kind,
            managed_machine_destination_id=destination_id,
        )

    resolved_role = resolve_canonical_role(role.name)
    role_contract_bytes = (_REPO_ROOT / resolved_role.relative_path).resolve().read_bytes()
    agents_md_bytes = _AGENTS_MD_PATH.resolve().read_bytes()
    return GovernanceSnapshot(
        governance_provenance_version=GOVERNANCE_PROVENANCE_VERSION,
        effective_role=resolved_role.name,
        effective_role_contract_hash=_sha256_hex(role_contract_bytes),
        effective_agents_md_hash=_sha256_hex(agents_md_bytes),
        agents_md_text=agents_md_bytes.decode("utf-8", errors="replace"),
        role_contract_text=role_contract_bytes.decode("utf-8", errors="replace"),
        managed_machine_policy_hash=managed_machine_policy_hash,
        managed_machine_policy_text=managed_machine_policy_text,
        managed_machine_destination_kind=destination_kind,
        managed_machine_destination_id=destination_id,
    )


def recapture_and_compare_governance(
    *,
    persisted_governance_provenance_version: int | None,
    persisted_effective_role: str | None,
    persisted_effective_role_contract_hash: str | None,
    persisted_effective_agents_md_hash: str | None,
    persisted_managed_machine_policy_hash: str | None = None,
    persisted_managed_machine_destination_kind: str | None = None,
    persisted_managed_machine_destination_id: str | None = None,
) -> tuple[GovernanceSnapshot | None, str | None]:
    """PEO Enforcement Foundation (docs/decisions/
    peo-enforcement-foundation-adr.md SS5.17/SS5.18): the paused-run
    governance rule. Re-capture a governance snapshot from disk and
    compare it to the values persisted on the logical Run before its first
    provider turn -- which are immutable for the Run's whole life. On any
    mismatch return `(None, <reason>)`: the caller MUST fail the Run
    closed (`failure_reason = 'governance_context_changed'`), MUST NOT
    resume under changed governance, and MUST NOT fall back to a fresh
    session. On a match return `(snapshot, None)`: the freshly-read
    (identical) text is what is injected, so nothing needs to persist the
    governance text (consistent with role-execution-foundation-adr.md
    SS3.7).

    A Run with no persisted `governance_provenance_version` (a
    non-governance-delivery provider) has no governance context to
    re-check -- `(None, None)` means "resume with no governance framing",
    not a mismatch.

    Managed-Machine Governance and Device Connections ADR SS9.9/SS5.20:
    when the paused Run carries a `managed_machine_policy_hash`, the
    managed-machine policy contract (roles/governed-execution.md) is re-read
    from disk and re-hashed in the same recapture (a managed-machine
    working role, or the persisted destination passed back in, makes
    `capture_governance_snapshot()` recompute it), and a change fails the
    resume closed exactly like a changed role contract does. The immutable
    Run-scoped destination `(kind, id)` is carried straight through and
    compared for defence-in-depth. This is the resume-revalidation seam
    only -- it never re-resolves the destination (SS5.20a: a paused Run
    keeps its own original managed-machine identity and is revalidated, not
    re-resolved).
    """
    if persisted_governance_provenance_version is None:
        return None, None
    persisted_destination: RunScopedDestination | None = None
    if persisted_managed_machine_destination_kind is not None:
        if _managed_machine_governance is None:
            # A persisted managed-machine identity can only belong to a Run of
            # the private edition. Without that module it cannot be revalidated,
            # so the resume fails closed -- it is never resumed as an ordinary Run.
            return None, "the managed-machine governance of this Run is not available in this edition"
        persisted_destination = _managed_machine_governance.ResolvedManagedMachineDestination(
            kind=persisted_managed_machine_destination_kind,
            id=persisted_managed_machine_destination_id or "",
        )
    try:
        if persisted_effective_role is None:
            snapshot = capture_governance_snapshot(
                None, managed_machine_destination=persisted_destination
            )
        else:
            role = resolve_canonical_role(persisted_effective_role)
            snapshot = capture_governance_snapshot(
                role, managed_machine_destination=persisted_destination
            )
    except CanonicalRoleResolutionError as exc:
        return None, f"governance role could not be re-resolved: {exc.reason}"
    if snapshot.governance_provenance_version != persisted_governance_provenance_version:
        return None, "governance_provenance_version changed during the approval pause"
    if snapshot.effective_role != persisted_effective_role:
        return None, "effective_role changed during the approval pause"
    if snapshot.effective_role_contract_hash != persisted_effective_role_contract_hash:
        return None, "the effective role contract changed during the approval pause"
    if snapshot.effective_agents_md_hash != persisted_effective_agents_md_hash:
        return None, "AGENTS.md changed during the approval pause"
    if snapshot.managed_machine_policy_hash != persisted_managed_machine_policy_hash:
        return None, "the managed-machine governance policy changed during the approval pause"
    if snapshot.managed_machine_destination_kind != persisted_managed_machine_destination_kind:
        return None, "the managed-machine destination kind changed during the approval pause"
    if snapshot.managed_machine_destination_id != persisted_managed_machine_destination_id:
        return None, "the managed-machine destination id changed during the approval pause"
    return snapshot, None


# The [CraftCore Governance] block for a role-governed Run -- byte-identical
# to the pre-Increment-2 template up through [/CraftCore Governance].
_GOVERNANCE_BLOCK_WITH_ROLE = """[CraftCore Governance]
AGENTS.md and any accepted ADR outrank the following role contract. Exactly \
one role contract governs this Run.

{agents_md_text}

{role_contract_text}
[/CraftCore Governance]"""

_USER_TASK_BLOCK = """

[User Task]
{user_task_text}
[/User Task]"""


def render_governance_blocks(snapshot: GovernanceSnapshot | None) -> str:
    """The governance wrapper, `AGENTS.md`, effective role contract,
    managed-machine policy and destination blocks, WITHOUT the [User Task]
    delimiter -- the single renderer of those bytes, shared by the legacy
    `apply_governance_framing()` below and by the Stable Instruction Set
    renderer (stable_instruction_set.py, Session-Scoped Stable Instruction
    Delivery ADR SS5.2). Returns "" when `snapshot` is None or carries
    neither a role nor a managed-machine policy.
    """

    if snapshot is None:
        return ""

    has_role = snapshot.effective_role is not None
    has_policy = snapshot.managed_machine_policy_text is not None
    has_destination = snapshot.managed_machine_destination_kind is not None
    if not has_role and not has_policy:
        return ""

    if has_role:
        governance_block = _GOVERNANCE_BLOCK_WITH_ROLE.format(
            agents_md_text=snapshot.agents_md_text or "",
            role_contract_text=snapshot.role_contract_text or "",
        )
    else:
        governance_block = _require_managed_machine_governance(
            "the snapshot carries a managed-machine policy"
        ).render_no_role_governance_block(snapshot.agents_md_text or "")

    managed_machine_blocks = ""
    if has_policy or has_destination:
        managed_machine_blocks = _require_managed_machine_governance(
            "the snapshot carries managed-machine policy or destination text"
        ).render_policy_and_destination_blocks(
            snapshot.managed_machine_policy_text,
            snapshot.managed_machine_destination_kind,
            snapshot.managed_machine_destination_id,
        )

    return f"{governance_block}{managed_machine_blocks}"


def frame_user_task(user_task_prompt: str, snapshot: GovernanceSnapshot | None) -> str:
    """The explicit [User Task] delimiter alone, for a governed Run whose
    governance bytes are delivered through the native instruction channel
    (Session-Scoped Stable Instruction Delivery ADR SS5.7: "the explicit
    user-task separator is preserved"). Returns `user_task_prompt`
    unchanged exactly when `apply_governance_framing()` would.
    """

    if not render_governance_blocks(snapshot):
        return user_task_prompt
    return _USER_TASK_BLOCK.format(user_task_text=user_task_prompt).lstrip("\n")


def apply_governance_framing(user_task_prompt: str, snapshot: GovernanceSnapshot | None) -> str:
    """ADR SS3.6: the one shared framing function called identically by
    Codex/Claude Code/Qwen Code, immediately after each runner's own
    existing augment_prompt_with_* chain (tool catalog/artifact catalog/
    outcome) and before provider-specific command construction -- so those
    chains continue to apply only to `user_task_prompt`'s own content,
    never to the governance section this function prepends.

    When `snapshot` is None, or carries neither a role (explicit "No role",
    or an unresolved state C) nor a managed-machine policy, no
    [CraftCore Governance] section is constructed at all and
    `user_task_prompt` is returned unchanged -- today's behavior, exactly.

    Managed-Machine Governance and Device Connections ADR SS5.19/SS5.20:
    when the snapshot carries `managed_machine_policy_text` (the SS5.21a
    trigger fired for this Run), the [CraftCore Managed-Machine Policy]
    block is emitted between the role contract block and [User Task],
    followed by the resolved destination block when one exists. The
    role-only, no-policy output is byte-identical to before this increment.
    """

    governance_blocks = render_governance_blocks(snapshot)
    if not governance_blocks:
        return user_task_prompt
    user_task_block = _USER_TASK_BLOCK.format(user_task_text=user_task_prompt)
    return f"{governance_blocks}{user_task_block}"
