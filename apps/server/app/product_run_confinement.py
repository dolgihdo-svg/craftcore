"""Common Product Run launch boundary and process-level filesystem confinement.

Generated Product Root & CraftCore Platform Self-Protection ADR
(`docs/decisions/generated-product-root-and-craftcore-platform-self-protection-adr.md`),
Stage 0 -- currently Accepted **Revision 4**.

Every CraftCore-managed native provider process bound to a product Workspace
-- the six chat runners, the interactive PTY, the Codex ACP session/bridge,
and the WebSocket/streaming Codex path -- goes through
`confine_provider_launch()` here, or it fails closed. There is deliberately
no unrestricted fallback (ADR SS12.5 / SS20 / SS21).

What this module provides:

* `configured_product_root()` / `ensure_product_root()` / `default_workspace_root_for()`
  -- the canonical external product root (`CRAFTCORE_PRODUCT_ROOT`,
  default from installation layout, with the legacy root when unconfigured),
  plus the deprecated safe-only
  `ADC_WORKSPACE_ROOT` alias handling (ADR SS9).
* `configured_agent_state_root()` / `validate_agent_state_root()` /
  `agent_state_subtree_for()` -- the private, persistent, runtime-owned
  agent state root (`CRAFTCORE_AGENT_STATE_ROOT`, installation-owned default)
  and the strictly-validated per-run
  `<state-root>/<workspace-id>/<provider>` subtree (ADR Revision 4 SS31.4,
  SS15.5).
* `validate_workspace_root()` -- canonical-root safety and uniqueness rules
  (ADR SS14 P1-P7, SS15.1, SS15.5.1); applied both at creation/registration
  time (via `project_store`) and as the runtime Product Run pre-flight (I2).
* `ProductRunConfinement` -- the per-run authority object handed to the
  launch boundary; Revision 4: exactly two persistent writable roots
  (ADR SS11).
* `build_confined_argv()` -- the accepted `bwrap` primary mechanism with
  the S1-S10 invariants (ADR SS12.2/SS12.3, SS31.1/SS31.2); host `/run` and
  `/var/run` are private, host `/root` is masked and a private HOME
  overlaid, CraftCore-owned systemd metadata is masked (SS31.3), and the
  Codex sandbox axis (`-s danger-full-access`, never the combined bypass
  flag) is emitted here only after confinement construction (SS31.6).
* `build_sanitized_environment()` -- the explicit allowlist / default-deny
  environment constructor (ADR SS13.5); never `os.environ.copy()`; Revision
  4 redirects `HOME` / `XDG_*` / `CODEX_HOME` / cache vars into the private
  agent-state subtree (SS31.4).
* `confine_provider_launch()` -- the single entry point the launch paths call.

The security boundary is the process confinement, not a denylist (ADR SS14).
"""

from __future__ import annotations

import hashlib
import os
import stat
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .codex_app_server_protocol import CAPABILITY_TOKEN_ENV as CODEX_NATIVE_CAPABILITY_TOKEN_ENV
from .installation_config import InstallationConfigurationError, InstallationLayout, installation_layout, retained_mtproto_roots
from .path_safety import is_path_inside_directory


class ProductRunConfinementError(RuntimeError):
    """A Product Run launch path could not establish the accepted
    confinement boundary, or the Workspace / agent-state root failed a
    safety/uniqueness rule. The caller turns this into a structural run
    failure, reusing the existing failure classification -- never a silent
    unrestricted launch (ADR SS20).
    """


# ---------------------------------------------------------------------------
# Test-only launch seam.
#
# There is deliberately NO environment variable and NO configuration key for
# this. It is a plain module global with no production code path that ever
# assigns it. Runner *unit* tests that exercise command construction without
# a real sandbox (and without `bubblewrap` installed) set it to a callable
# via `tests/_confinement_test_support.py`; production always leaves it None,
# so `confine_provider_launch()` always goes through the real boundary.
# ---------------------------------------------------------------------------
_LAUNCH_OVERRIDE: Callable[..., "ConfinedLaunch"] | None = None


CRAFTCORE_PRODUCT_ROOT_ENV = "CRAFTCORE_PRODUCT_ROOT"
DEPRECATED_WORKSPACE_ROOT_ENV = "ADC_WORKSPACE_ROOT"
DEFAULT_PRODUCT_ROOT = Path("/opt/craftcore-products")
DEFAULT_WORKSPACE_SLUG = "_default"

# Revision 4 (ADR SS31.4): private, persistent, runtime-owned agent state.
CRAFTCORE_AGENT_STATE_ROOT_ENV = "CRAFTCORE_AGENT_STATE_ROOT"
DEFAULT_AGENT_STATE_ROOT = Path("/opt/craftcore-agent-state")

# Closed set of provider keys (ADR SS21). `<provider>` in the agent-state
# subtree path comes from this set only -- never an arbitrary string
# (ADR SS15.5.3).
ALLOWED_PROVIDERS: frozenset[str] = frozenset(
    {"claude", "codex", "gemini", "qwen", "mimo", "aider", "pty"}
)

# `bwrap` is the accepted primary mechanism (ADR SS12.3). An equivalent
# `unshare`-based helper is permitted ONLY at observable S1-S10 parity;
# Stage 0 ships the `bwrap` path and fails closed when it is absent.
BWRAP_COMMAND_ENV = "CRAFTCORE_BWRAP_COMMAND"
DEFAULT_BWRAP_COMMAND = "bwrap"

# Shared scientific environment policy -- `SharedScientificBinds`:
# a platform-defined, fixed exception to "only Workspace, agent-state and
# `/tmp` are writable". It is NOT a third `writable_root`: the shared
# scientific environment (`science-*`, `methodology/`, `env-history/`, ...) is
# bound writable, and `packages/` inside it (the canonical, version-controlled
# package installation) is re-bound read-only on top. Both are constants of this
# module -- no Run, role, provider, prompt or tool can add, change or replace
# them (Generated Product Root ADR SS11). The bind does not depend on role.
SHARED_SCIENTIFIC_ROOT = Path("/opt/craftcore-python")
SHARED_SCIENTIFIC_READ_ONLY_SUBTREES: tuple[str, ...] = ("packages",)

# Revision 4 (ADR SS31.1): the only non-socket runtime files re-published
# read-only after `/run` / `/var/run` are made private -- DNS resolution
# material. `--ro-bind-try` so a host without systemd-resolved simply keeps
# the `/etc/resolv.conf` it already has via `--ro-bind / /`.
_DNS_RUNTIME_FILES: tuple[str, ...] = (
    "/run/systemd/resolve/stub-resolv.conf",
    "/run/systemd/resolve/resolv.conf",
)

# Revision 4 (ADR S9 p.3 / SS31.1): host-management control sockets that,
# by distribution convention, live OUTSIDE `/run` / `/var/run`. On the
# current host none of these exist (F17: Docker/containerd/systemd/D-Bus/
# snapd/tailscale are all under `/run`). When one is present it is masked
# structurally; the launch boundary never ships it read-through.
_KNOWN_NON_RUN_MANAGEMENT_SOCKET_PATHS: tuple[str, ...] = (
    "/var/lib/lxd/unix.socket",
    "/var/lib/lxd/unix.socket.user",
    "/var/snap/lxd/common/lxd/unix.socket",
    "/var/snap/microk8s/common/run/containerd.sock",
)

# Revision 4 (ADR SS31.5 / SS31.3): generic install/toolchain material that
# physically lives under the operator host HOME and must stay readable even
# though host `/root` is masked. No secrets live here -- only executables
# and libraries (`~/.local/bin`, `~/.nvm`, ...). Codex needs an additional,
# provider-specific install subtree -- see `_codex_installation_ro_binds`
# (re-review M1).
_HOST_HOME_INSTALL_RO: tuple[str, ...] = (
    ".local",
    ".nvm",
)

# Re-review M1 (ADR SS31.5): the Codex standalone/package installation
# layout. `~/.local/bin/codex` is a symlink whose target resolves under
# `~/.codex/packages/standalone/...`; masking host `/root` and re-exposing
# only `~/.local` would leave the executable target hidden. The *smallest
# stable install root* for this layout is `~/.codex/packages` (its
# `standalone/current` symlink repoints on version bumps but stays inside
# `packages`). NEVER the whole `~/.codex` (auth.json, history, sessions,
# sqlite state live there).
_CODEX_PACKAGES_REL = ".codex/packages"

# Re-review M3 (ADR SS31.5): NARROW, explicit, file-level per-provider
# authentication / configuration allowlist re-published read-only *inside
# the private HOME* after host `/root` is masked. Each entry is a
# HOME-relative path (used as both source under the host HOME and
# destination under the private agent-state HOME). Directory-level exposure
# is deliberately gone -- session histories, logs, caches, unrelated
# accounts and operator-only state under these provider directories stay
# hidden; a `--ro-bind-try` skips a missing file (the provider then falls
# back to env-var auth, category B). If an existing source file resolves
# outside the provider's own config area (symlink escape), that provider's
# Product Run fails closed (SS31.5 p7) rather than exposing it.
#
# Priority providers (SS31.14 D/E): Claude, Codex, Qwen. Gemini stays
# structurally supported. MiMo / Aider are not blocking providers.
_PROVIDER_AUTH_FILES: dict[str, tuple[str, ...]] = {
    "codex": (
        # `config.toml` is deliberately NOT in this read-only allowlist
        # (Discovery, 2026-09-12): CODEX_HOME's `config.toml` is Codex's
        # own writable runtime state -- it persists interactive trust
        # decisions via `config/batchWrite` -- not credential material.
        # Overlaying the operator's host config.toml read-only there
        # made every Codex trust-persist attempt inside a Product Run
        # fail closed, contradicting ADR SS31.5's own requirement that
        # CODEX_HOME stay writable for Codex's runtime state. Only
        # `auth.json` (genuine credential material) is re-published
        # read-only; `config.toml` is ordinary private agent-state,
        # exactly like every other file under the writable subtree.
        ".codex/auth.json",
    ),
    "claude": (
        ".claude.json",
        ".claude/.credentials.json",
        ".claude/settings.json",
        ".claude/settings.local.json",
    ),
    "qwen": (
        ".qwen/settings.json",
        ".qwen/oauth_creds.json",
        ".qwen/.env",
    ),
    "gemini": (
        ".gemini/settings.json",
        ".gemini/oauth_creds.json",
        ".gemini/google_accounts.json",
        ".gemini/gemini-credentials.json",
        ".gemini/.env",
    ),
    "aider": (
        ".aider.conf.yml",
        ".aider.model.settings.yml",
    ),
    "mimo": (),
    "pty": (),
}

# CraftCore-owned systemd unit metadata scope (re-review M2). Kept narrow:
# only installation-owned units (legacy `ai-platform-*`) + drop-ins, never a
# general host systemd parser. Overridable in tests.
_SYSTEMD_SYSTEM_DIR = Path("/etc/systemd/system")


def _installation_layout() -> InstallationLayout:
    try:
        return installation_layout()
    except InstallationConfigurationError as exc:
        raise ProductRunConfinementError(str(exc)) from None


def _installation_protected_trees() -> list[Path]:
    layout = _installation_layout()
    try:
        retained = retained_mtproto_roots(layout)
    except InstallationConfigurationError as exc:
        raise ProductRunConfinementError(str(exc)) from None
    return [craftcore_repo_root(), *(_resolve_optional(p) for p in (*layout.secret_paths, *retained))]


_STATE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def craftcore_repo_root() -> Path:
    """The actual CraftCore repository / runtime root (R1) -- derived
    structurally from this module's location, never configurable
    (ADR SS14 P2). `apps/server/app/<this>.py` -> parents[3].
    """
    return Path(__file__).resolve().parents[3]


def _systemd_credentials_dir() -> Path | None:
    raw = os.environ.get("CREDENTIALS_DIRECTORY")
    if not raw:
        return None
    try:
        return Path(raw).resolve()
    except OSError:
        return None


def protected_craftcore_trees() -> list[Path]:
    """CraftCore-owned trees a product root may never be equal to, contain,
    or (with the one legacy exception in `validate_workspace_root`) live
    inside: the repository/runtime root, `/etc/craftcore`, the systemd
    credentials directory (ADR SS13, SS14 P2, F14), and -- Revision 4
    (ADR SS14 P2 R4, SS31.4) -- `CRAFTCORE_AGENT_STATE_ROOT` itself (the
    parent of every private agent-state subtree, not a product).

    This is used both for canonical-root validation and for the `bwrap`
    masks. It resolves the agent-state root best-effort and never raises
    for it here -- overlap of the *configured* state root against protected
    roots / product root / registered Workspaces is a separate fail-closed
    check (`validate_agent_state_root`).

    S-9 also includes the installation's MCP and platform-state directories,
    install-state file and backups. The common state parent is deliberately not protected.
    """
    trees = _installation_protected_trees()
    creds = _systemd_credentials_dir()
    if creds is not None:
        trees.append(creds)
    trees.append(_resolve_optional(_raw_agent_state_root()))
    return trees


def _legacy_workspace_area() -> Path:
    """`<repo_root>/workspaces` -- where the two registered legacy
    Workspaces physically live (F5/F8). A registered Workspace strictly
    inside this directory is the only descendant of the repo root that may
    run, and only via a narrow writable bind (ADR SS17.2).
    """
    return craftcore_repo_root() / "workspaces"


def _resolve_optional(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except OSError:
        return path.expanduser().absolute()


def configured_product_root() -> Path:
    """The parent of every new auto-generated Workspace's canonical root.

    Resolution order (ADR SS9 table):

    1. `CRAFTCORE_PRODUCT_ROOT` when set -- authoritative.
    2. else `ADC_WORKSPACE_ROOT` when set -- deprecated alias, honored
       ONLY if it resolves to a safe location outside every protected
       CraftCore tree; an unsafe value fails closed (no silent fallback).
    3. else the installation product root, or the legacy product root when no
       installation-state location is configured.

    This performs no filesystem mutation and does not require the directory
    to exist -- it only computes and safety-checks the configured path.
    `ensure_product_root()` is the create/writable gate.
    """
    explicit = os.environ.get(CRAFTCORE_PRODUCT_ROOT_ENV)
    if explicit and explicit.strip():
        root = _resolve_optional(Path(explicit.strip()))
        _reject_product_root_inside_protected(root, source=CRAFTCORE_PRODUCT_ROOT_ENV)
        return root

    alias = os.environ.get(DEPRECATED_WORKSPACE_ROOT_ENV)
    if alias and alias.strip():
        root = _resolve_optional(Path(alias.strip()))
        _reject_product_root_inside_protected(root, source=DEPRECATED_WORKSPACE_ROOT_ENV)
        return root

    layout = _installation_layout()
    if layout.state_file is None:
        return DEFAULT_PRODUCT_ROOT
    root = _resolve_optional(layout.product_root)
    _reject_product_root_inside_protected(root, source="installation product root")
    return root


def _reject_product_root_inside_protected(root: Path, *, source: str) -> None:
    # The agent-state root is intentionally excluded here: its own overlap
    # check runs the other way (`validate_agent_state_root` rejects a state
    # root that overlaps the product root). Comparing product-root against
    # the *default* state root would otherwise be a false positive on a bare
    # install.
    for tree in _installation_protected_trees():
        if is_path_inside_directory(root, tree) or is_path_inside_directory(tree, root):
            raise ProductRunConfinementError(
                f"{source} ('{root}') resolves inside, equal to, or containing the "
                f"protected CraftCore tree '{tree}'. New Workspaces cannot be created "
                f"and Product Runs cannot start until this configuration is corrected "
                f"(ADR SS9); there is no silent fallback to the old workspaces/ path."
            )
    creds = _systemd_credentials_dir()
    if creds is not None and (
        is_path_inside_directory(root, creds) or is_path_inside_directory(creds, root)
    ):
        raise ProductRunConfinementError(
            f"{source} ('{root}') overlaps the systemd credentials directory "
            f"'{creds}' (ADR SS9)."
        )


def ensure_product_root() -> Path:
    """Return the configured product root, creating it if needed and
    confirming it is a writable directory. Fails closed otherwise -- never
    falls back to a CraftCore-owned path (ADR SS10 I3, SS20).
    """
    root = configured_product_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ProductRunConfinementError(
            f"Product root '{root}' could not be created: {exc} (ADR SS10 I3)."
        ) from exc
    if not root.is_dir() or not os.access(root, os.W_OK):
        raise ProductRunConfinementError(
            f"Product root '{root}' is not a writable directory (ADR SS10 I3)."
        )
    return root


def default_workspace_root_for(*, create: bool = False) -> Path:
    """`<product_root>/_default` -- the safe external root for the
    synthesized `default` Project's Workspace (ADR SS10 I1, SS16). Never
    the repository root and never `ADC_DEFAULT_PROJECT_ROOT`.
    """
    if create:
        base = ensure_product_root()
        target = base / DEFAULT_WORKSPACE_SLUG
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ProductRunConfinementError(
                f"Default Workspace root '{target}' could not be created: {exc} "
                f"(ADR SS10 I3)."
            ) from exc
        return target
    return configured_product_root() / DEFAULT_WORKSPACE_SLUG


def auto_workspace_root_for(workspace_id: str) -> Path:
    """`<product_root>/<workspace-id>` -- the canonical root for a new
    auto-generated Workspace (ADR SS9). Creates it; fails closed if the
    product root cannot be established.
    """
    base = ensure_product_root()
    target = base / workspace_id
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ProductRunConfinementError(
            f"Workspace root '{target}' could not be created: {exc}."
        ) from exc
    return target


# ---------------------------------------------------------------------------
# Private agent state root (ADR Revision 4 SS31.4, SS15.5)
# ---------------------------------------------------------------------------


def _raw_agent_state_root() -> Path:
    raw = os.environ.get(CRAFTCORE_AGENT_STATE_ROOT_ENV)
    if raw and raw.strip():
        return Path(raw.strip())
    layout = _installation_layout()
    return layout.agent_state_root if layout.state_file else DEFAULT_AGENT_STATE_ROOT


def configured_agent_state_root() -> Path:
    """The canonical `CRAFTCORE_AGENT_STATE_ROOT` from the installation layout.
    Computed and canonicalized only -- no
    filesystem mutation, no overlap validation (that is
    `validate_agent_state_root`).
    """
    return _resolve_optional(_raw_agent_state_root())


def validate_agent_state_root(
    *, registered_roots: Sequence[str | os.PathLike[str]] | None = None
) -> Path:
    """Canonical, fail-closed startup / pre-flight validation of the
    configured `CRAFTCORE_AGENT_STATE_ROOT` (ADR SS15.5.2, SS20 Revision 4).

    Rejects a state root that (canonically) is equal to, nested inside, or
    contains: any protected CraftCore tree (repo root, `/etc/craftcore`,
    systemd credentials dir), `CRAFTCORE_PRODUCT_ROOT`, or any registered
    `Workspace.path`. Also rejects one that cannot be resolved / created /
    written. Any failure -> Product Run fails closed; there is no silent
    fallback.
    """
    root = configured_agent_state_root()

    protected = [
        ("the CraftCore repository root" if tree == craftcore_repo_root() else str(tree), tree)
        for tree in _installation_protected_trees()
    ]
    creds = _systemd_credentials_dir()
    if creds is not None:
        protected.append(("the systemd credentials directory", creds))
    try:
        protected.append(("CRAFTCORE_PRODUCT_ROOT", configured_product_root()))
    except ProductRunConfinementError:
        # A misconfigured product root is reported by its own check; do not
        # mask it as a state-root failure here.
        pass

    for label, tree in protected:
        if is_path_inside_directory(root, tree) or is_path_inside_directory(tree, root):
            raise ProductRunConfinementError(
                f"{CRAFTCORE_AGENT_STATE_ROOT_ENV} ('{root}') is equal to, nested "
                f"inside, or contains {label} ('{tree}'); Product Run fails closed "
                f"(ADR SS15.5.2)."
            )

    others = registered_roots if registered_roots is not None else _registered_workspace_roots()
    for other in others:
        try:
            other_canonical = Path(other).expanduser().resolve()
        except OSError:
            continue
        if is_path_inside_directory(root, other_canonical) or is_path_inside_directory(
            other_canonical, root
        ):
            raise ProductRunConfinementError(
                f"{CRAFTCORE_AGENT_STATE_ROOT_ENV} ('{root}') overlaps a registered "
                f"Workspace root '{other_canonical}' (equal / ancestor / descendant); "
                f"Product Run fails closed (ADR SS15.5.2)."
            )

    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ProductRunConfinementError(
            f"{CRAFTCORE_AGENT_STATE_ROOT_ENV} ('{root}') could not be created: {exc} "
            f"(ADR SS15.5.2)."
        ) from exc
    if not root.is_dir() or not os.access(root, os.W_OK):
        raise ProductRunConfinementError(
            f"{CRAFTCORE_AGENT_STATE_ROOT_ENV} ('{root}') is not a writable directory "
            f"(ADR SS15.5.2)."
        )
    return root


def _validate_state_component(value: str, *, kind: str) -> str:
    """Structural validation of a `<workspace-id>` / `<provider>` path
    component *before* any directory creation or bind-mount (ADR SS15.5.3):
    no separators, no `..`, no empty / absolute / leading-dot values, no
    path injection.
    """
    if not value or not isinstance(value, str):
        raise ProductRunConfinementError(
            f"agent-state {kind} component is empty (ADR SS15.5.3)."
        )
    if value in (".", "..") or "/" in value or "\\" in value or "\x00" in value:
        raise ProductRunConfinementError(
            f"agent-state {kind} component '{value}' contains a separator or traversal "
            f"(ADR SS15.5.3)."
        )
    if not _STATE_COMPONENT_RE.match(value):
        raise ProductRunConfinementError(
            f"agent-state {kind} component '{value}' is not a plain structural name "
            f"(ADR SS15.5.3)."
        )
    return value


def agent_state_subtree_for(
    workspace_id: str,
    provider: str,
    *,
    create: bool = False,
    registered_roots: Sequence[str | os.PathLike[str]] | None = None,
) -> Path:
    """`<CRAFTCORE_AGENT_STATE_ROOT>/<workspace-id>/<provider>` -- the single
    private, persistent, writable state subtree a Product Run is granted
    (ADR SS31.4, SS15.5.3/SS15.5.4).

    Validates the configured state root (fail-closed), then the two path
    components structurally, then confirms the canonical result stays
    *strictly* under the state root. `create=True` makes the subtree on the
    host (outside the sandbox), exactly as an auto-path makes the Workspace
    directory at creation.
    """
    root = validate_agent_state_root(registered_roots=registered_roots)
    ws_component = _validate_state_component(str(workspace_id), kind="workspace-id")
    if provider not in ALLOWED_PROVIDERS:
        raise ProductRunConfinementError(
            f"agent-state provider component '{provider}' is not in the closed "
            f"provider set {sorted(ALLOWED_PROVIDERS)} (ADR SS15.5.3)."
        )
    provider_component = _validate_state_component(provider, kind="provider")

    subtree = (root / ws_component / provider_component)
    try:
        canonical = subtree.resolve()
    except OSError as exc:  # pragma: no cover - defensive
        raise ProductRunConfinementError(
            f"agent-state subtree '{subtree}' could not be canonicalized: {exc}."
        ) from exc
    if not is_path_inside_directory(canonical, root) or canonical == root:
        raise ProductRunConfinementError(
            f"agent-state subtree '{canonical}' escapes '{root}' (ADR SS15.5.3); "
            f"Product Run fails closed."
        )

    if create:
        try:
            canonical.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ProductRunConfinementError(
                f"agent-state subtree '{canonical}' could not be created: {exc} "
                f"(ADR SS20)."
            ) from exc
        if not os.access(canonical, os.W_OK):
            raise ProductRunConfinementError(
                f"agent-state subtree '{canonical}' is not writable (ADR SS20)."
            )
    return canonical


# ---------------------------------------------------------------------------
# Canonical-root validation (ADR SS14, SS15.1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkspaceRootClassification:
    canonical: Path
    # True when the root is a registered legacy Workspace strictly inside
    # `<repo_root>/workspaces` -- it may run only via a narrow writable
    # bind that keeps the rest of the repo tree read-only/absent
    # (ADR SS17.2).
    legacy_repo_subtree: bool


def _overlaps(a: Path, b: Path) -> bool:
    """True when `a` and `b` are equal, or one contains the other."""
    return is_path_inside_directory(a, b) or is_path_inside_directory(b, a)


def validate_workspace_root(
    workspace_path: str | os.PathLike[str],
    *,
    other_workspace_roots: Sequence[str | os.PathLike[str]] = (),
    require_exists: bool = True,
    treat_equal_root_as_self: bool = False,
) -> WorkspaceRootClassification:
    """Canonicalize and validate a Workspace root against the ADR rules.

    Rejects (ADR SS14 P2, SS15.1, SS15.5.1, SS17.3):

    * a root equal to, or an ancestor of, any protected CraftCore tree
      (repo root, `/etc/craftcore`, systemd credentials dir, and -- Revision
      4 -- `CRAFTCORE_AGENT_STATE_ROOT`) -- always fail closed, never
      grandfathered;
    * a root inside the CraftCore repository tree, except a registered
      legacy Workspace strictly under `<repo_root>/workspaces` (allowed
      only via the narrow writable bind);
    * a root inside `/etc/craftcore`, the systemd credentials tree, or
      `CRAFTCORE_AGENT_STATE_ROOT`;
    * a root equal to, or an ancestor of, `CRAFTCORE_PRODUCT_ROOT` itself
      (a descendant is the normal case and is allowed);
    * exact / ancestor / descendant overlap with another registered
      Workspace root.

    `require_exists=True` (the runtime pre-flight, I2) additionally requires
    the canonical root to be an existing directory (P6). Creation-time
    callers pass `require_exists=False`.

    `treat_equal_root_as_self` distinguishes the two callers of the
    exact-equality overlap check (ADR SS15.1, SS15.2):

    * Creation / registration (default, `False`): the candidate is not yet
      persisted, so *any* registered root that resolves to the identical
      canonical path is a distinct Workspace colliding on the exact same
      root -- always rejected.
    * Runtime Product Run pre-flight (`True`, I2): the running Workspace's
      own persisted root is present in `other_workspace_roots`. Identity
      is "the single registered entry at this canonical root", not bare
      path equality: the *first* exact match is consumed as that entry and
      allowed; a *second* entry resolving to the same canonical root means
      two different registered Workspaces share one root and fails closed.

    Symlinks are resolved once here (P1); after confinement is established
    the namespace is the durable boundary (P3/P7).
    """
    raw = Path(workspace_path).expanduser()
    try:
        canonical = raw.resolve()
    except OSError as exc:
        raise ProductRunConfinementError(
            f"Workspace root '{workspace_path}' could not be canonicalized: {exc}."
        ) from exc

    if require_exists and not canonical.is_dir():
        raise ProductRunConfinementError(
            f"Workspace root '{canonical}' does not exist as a directory; "
            f"Product Run fails closed (ADR SS14 P6)."
        )

    repo_root = craftcore_repo_root()
    legacy_area = _legacy_workspace_area()
    legacy_repo_subtree = False

    for tree in protected_craftcore_trees():
        # canonical == tree, or canonical is an ancestor of tree: always unsafe.
        if is_path_inside_directory(tree, canonical):
            raise ProductRunConfinementError(
                f"Workspace root '{canonical}' is equal to or contains the protected "
                f"CraftCore tree '{tree}'; Product Run always fails closed "
                f"(ADR SS14 P2, SS15.5.1, SS17.3)."
            )
        # canonical is inside tree (a descendant).
        if is_path_inside_directory(canonical, tree):
            if tree == repo_root and is_path_inside_directory(canonical, legacy_area) and canonical != legacy_area:
                legacy_repo_subtree = True
                continue
            raise ProductRunConfinementError(
                f"Workspace root '{canonical}' lives inside the protected CraftCore "
                f"tree '{tree}'; Product Run fails closed (ADR SS14 P2, SS15.5.1, "
                f"SS17.3)."
            )

    product_root = configured_product_root()
    if is_path_inside_directory(product_root, canonical):
        # canonical == product_root, or canonical is an ancestor of it.
        raise ProductRunConfinementError(
            f"Workspace root '{canonical}' is equal to or contains "
            f"CRAFTCORE_PRODUCT_ROOT ('{product_root}'); it is the parent of all "
            f"product roots, not a product itself (ADR SS14 P2)."
        )

    self_root_seen = False
    for other in other_workspace_roots:
        other_canonical = Path(other).expanduser()
        try:
            other_canonical = other_canonical.resolve()
        except OSError:
            continue
        if other_canonical == canonical:
            if treat_equal_root_as_self and not self_root_seen:
                self_root_seen = True
                continue
            detail = (
                "is registered by more than one Workspace"
                if treat_equal_root_as_self
                else "already belongs to another registered Workspace"
            )
            raise ProductRunConfinementError(
                f"Workspace root '{canonical}' {detail} (exact canonical duplicate); "
                f"Product Run fails closed (ADR SS15.1)."
            )
        if _overlaps(canonical, other_canonical):
            raise ProductRunConfinementError(
                f"Workspace root '{canonical}' overlaps another registered Workspace "
                f"root '{other_canonical}' (exact / ancestor / descendant); "
                f"Product Run fails closed (ADR SS15.1)."
            )

    return WorkspaceRootClassification(canonical=canonical, legacy_repo_subtree=legacy_repo_subtree)


def _registered_workspaces() -> list[tuple[str, str]]:
    """`(Workspace.id, Workspace.path)` for every persisted Workspace, read
    fresh (never cached). Lazily imported to avoid a module import cycle.
    """
    try:
        from .project_store import ProjectStore
    except Exception:  # pragma: no cover - defensive
        return []
    try:
        store = ProjectStore()
        return [
            (ws.id, ws.path)
            for project in store.list_projects()
            for ws in project.workspaces
        ]
    except Exception:  # pragma: no cover - defensive
        return []


def _registered_workspace_roots() -> list[str]:
    return [path for _id, path in _registered_workspaces()]


def _workspace_id_for_root(canonical_root: Path) -> str:
    """The `Workspace.id` of the registered Workspace whose canonical path
    is `canonical_root`, for the agent-state subtree
    (`<state-root>/<workspace-id>/<provider>`, ADR SS31.4). When the root is
    not a registered Workspace (the synthesized `default`, tests, an
    external manual path used ad hoc) a deterministic structural id is
    derived from the canonical path -- still a single valid path component
    (ADR SS15.5.3).
    """
    for ws_id, ws_path in _registered_workspaces():
        try:
            if Path(ws_path).expanduser().resolve() == canonical_root:
                if _STATE_COMPONENT_RE.match(str(ws_id)) and "/" not in str(ws_id):
                    return str(ws_id)
        except OSError:  # pragma: no cover - defensive
            continue
    digest = hashlib.sha256(str(canonical_root).encode("utf-8")).hexdigest()[:32]
    return f"ws-{digest}"


# ---------------------------------------------------------------------------
# Product Run confinement authority (ADR SS11)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProductRunConfinement:
    """Per-run authority handed to the launch boundary. Constructed from a
    validated Workspace root only -- never derived from role, provider,
    hostname, or cwd, and never widened by the run itself (ADR SS11).

    Revision 4 (ADR SS11, SS31.4): `writable_roots` is exactly two
    persistent writable bind roots -- `[0]` the canonical product root,
    `[1]` the private `<state-root>/<workspace-id>/<provider>` subtree
    (also the sandbox `HOME`). The private per-run `/tmp` is a separate
    ephemeral tmpfs and is NOT in this tuple.
    """

    profile: str  # Stage 0: always "product". "maintenance" is reserved, not implemented (ADR SS19).
    writable_roots: tuple[Path, ...]
    provider: str
    workspace_id: str
    agent_state_subtree: Path
    legacy_repo_subtree: bool = False

    @property
    def primary_root(self) -> Path:
        return self.writable_roots[0]


def build_confinement_for_workspace(
    workspace_path: str | os.PathLike[str],
    *,
    provider: str,
    registered_roots: Sequence[str | os.PathLike[str]] | None = None,
) -> ProductRunConfinement:
    """Runtime Product Run pre-flight (ADR SS10 I2, SS15.5): independently
    resolve and validate the Workspace root and the private agent-state
    subtree, then build the confinement authority.
    """
    if provider not in ALLOWED_PROVIDERS:
        raise ProductRunConfinementError(
            f"provider '{provider}' is not in the closed provider set "
            f"{sorted(ALLOWED_PROVIDERS)} (ADR SS21)."
        )
    others = list(registered_roots) if registered_roots is not None else _registered_workspace_roots()
    classification = validate_workspace_root(
        workspace_path,
        other_workspace_roots=others,
        require_exists=True,
        treat_equal_root_as_self=True,
    )
    workspace_id = _workspace_id_for_root(classification.canonical)
    state_subtree = agent_state_subtree_for(
        workspace_id, provider, create=True, registered_roots=others
    )
    return ProductRunConfinement(
        profile="product",
        writable_roots=(classification.canonical, state_subtree),
        provider=provider,
        workspace_id=workspace_id,
        agent_state_subtree=state_subtree,
        legacy_repo_subtree=classification.legacy_repo_subtree,
    )


def _host_home(base_env: Mapping[str, str] | None = None) -> Path:
    source: Mapping[str, str] = base_env if base_env is not None else os.environ
    raw = source.get("HOME") or "/root"
    return _resolve_optional(Path(raw))


def path_is_readable_in_confinement(
    path: str | os.PathLike[str],
    confinement: ProductRunConfinement,
    *,
    host_home: Path | None = None,
) -> bool:
    """True when `path` on the host is still readable from *inside* the
    accepted confinement view (ADR SS13, Revision 4 SS31.3):

    * a path inside a writable root -> readable;
    * a path inside a masked protected CraftCore tree (`--tmpfs`, i.e.
      absent) -> not readable;
    * a path inside host `/root` (masked, SS31.3) -> not readable, unless it
      is inside a re-published install/toolchain subtree;
    * anything else -> readable via `--ro-bind / /`.

    Used to fail a launch closed *before* an unusable spawn when the
    command's own executable / entry point would be masked by the profile
    -- specifically the Codex ACP bridge, whose entry point and Node
    dependencies live inside the CraftCore repository tree (ADR SS12.5 /
    SS21 / SS24.3b, M2).
    """
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        return False
    for writable in confinement.writable_roots:
        if is_path_inside_directory(resolved, writable):
            return True
    for tree in protected_craftcore_trees():
        if is_path_inside_directory(resolved, tree):
            return False
    home = host_home or _host_home()
    if is_path_inside_directory(resolved, home):
        for rel in _HOST_HOME_INSTALL_RO:
            if is_path_inside_directory(resolved, home / rel):
                return True
        return False
    return True


# ---------------------------------------------------------------------------
# bwrap primary confinement mechanism (ADR SS12.2 S1-S10, SS12.3, SS31.1/2/3)
# ---------------------------------------------------------------------------


def locate_bwrap() -> str | None:
    configured = os.environ.get(BWRAP_COMMAND_ENV, DEFAULT_BWRAP_COMMAND)
    return shutil.which(configured)


def confinement_backend_available() -> bool:
    return locate_bwrap() is not None


def _tokenize_environment_file_value(value: str, *, origin: str, raw_line: str) -> list[str]:
    """Re-review M2: split ONE `EnvironmentFile=` right-hand side into zero
    or more path tokens, using the subset of systemd word-splitting the
    accepted ADR needs:

    * unquoted whitespace (space / tab) separates tokens;
    * a double- or single-quoted span keeps its interior whitespace and is
      one token (`"/tmp/a b.env"` -> `/tmp/a b.env`);
    * a quote MUST be balanced;
    * backslash escaping and glob metacharacters (`*`, `?`) are NOT
      supported -- we cannot prove which files they would cover, so they
      fail closed (M2 p7: do not silently approximate).

    The optional leading `-` (ignore-if-missing) is stripped PER TOKEN by
    the caller, not here.
    """
    tokens: list[str] = []
    buf: list[str] = []
    started = False
    i, n = 0, len(value)
    while i < n:
        ch = value[i]
        if ch == "\\":
            raise ProductRunConfinementError(
                f"CraftCore unit metadata '{origin}' EnvironmentFile declaration "
                f"({raw_line!r}) uses backslash escaping, which is not supported; "
                f"Product Run confinement fails closed (ADR SS31.3.1 M2 p7)."
            )
        if ch in " \t":
            if started:
                tokens.append("".join(buf))
                buf, started = [], False
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            j = i + 1
            while j < n and value[j] != quote:
                if value[j] == "\\":
                    raise ProductRunConfinementError(
                        f"CraftCore unit metadata '{origin}' EnvironmentFile declaration "
                        f"({raw_line!r}) uses backslash escaping inside a quoted path; "
                        f"Product Run confinement fails closed (ADR SS31.3.1 M2 p7)."
                    )
                buf.append(value[j])
                j += 1
            if j >= n:
                raise ProductRunConfinementError(
                    f"CraftCore unit metadata '{origin}' has an unbalanced quote in an "
                    f"EnvironmentFile declaration ({raw_line!r}); Product Run confinement "
                    f"fails closed (ADR SS31.3.1 M2 p7)."
                )
            started = True
            i = j + 1
            continue
        buf.append(ch)
        started = True
        i += 1
    if started:
        tokens.append("".join(buf))
    return tokens


def _parse_environment_file_targets(text: str, *, origin: str) -> list[str]:
    """Re-review M2: extract every `EnvironmentFile=` target path from one
    systemd unit / drop-in file body. A single directive yields ZERO OR
    MORE tokens (`EnvironmentFile=/a.env /b.env` -> two masks, not one
    bogus `"/a.env /b.env"`). MUST NOT silently skip a declaration merely
    because it is syntactically more complex.

    Supported per directive:
      * `EnvironmentFile=/tmp/a.env`
      * `EnvironmentFile=-/tmp/a.env`                 (optional per-token "-")
      * `EnvironmentFile="/tmp/a b.env"`              (quoted, spaces kept)
      * `EnvironmentFile=/tmp/a.env /tmp/b.env`       (two unquoted tokens)
      * `EnvironmentFile=-/tmp/a.env "/tmp/b c.env"`  (mixed)
      * repeated `EnvironmentFile=` directives (this / other drop-ins)
      * `EnvironmentFile=`                            (reset directive -> ignored)

    Each resulting token, after removing an optional leading `-`, must be an
    absolute path with no NUL, no `%`-specifier and no glob metacharacter,
    and must canonicalize (checked by the caller). Anything else raises --
    a credential-bearing target must never be missed (M2 p6/p7/p8: no
    best-effort fallback).
    """
    targets: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line[0] in "#;":
            continue
        key, sep, value = line.partition("=")
        if not sep or key.strip() != "EnvironmentFile":
            continue
        value = value.strip()
        if value == "":
            continue  # reset directive
        for token in _tokenize_environment_file_value(value, origin=origin, raw_line=line):
            path_tok = token[1:] if token.startswith("-") else token
            path_tok = path_tok.strip()
            if (
                not path_tok
                or "\x00" in path_tok
                or "%" in path_tok
                or "*" in path_tok
                or "?" in path_tok
                or not path_tok.startswith("/")
            ):
                raise ProductRunConfinementError(
                    f"CraftCore unit metadata '{origin}' has an unparseable / "
                    f"non-absolute / glob EnvironmentFile target ({token!r} in "
                    f"{line!r}) that could reference a credential file; Product Run "
                    f"confinement fails closed (ADR SS31.3.1 M2 p7/p8)."
                )
            targets.append(path_tok)
    return targets


def _craftcore_systemd_metadata_mask_args(system_dir: Path = _SYSTEMD_SYSTEM_DIR) -> list[str]:
    """Re-review M2 (ADR SS31.3.1 p.2): structurally mask CraftCore-owned
    systemd service metadata that carries platform secrets in
    generally-host-readable text.

    Effective-scope inspection (read-only) BEFORE constructing masks:

    1. Collect every installation-owned unit-prefix entry: `*.service` files and
       `*.service.d/` drop-in directories.
    2. Parse `EnvironmentFile=` from BOTH the main unit files AND every
       `*.conf` inside every `.service.d/` directory -- the drop-in
       contents are inspected *before* the directory is masked.
    3. Canonicalize every discovered EnvironmentFile target. A target
       already under an existing protected tree (repo root, `/etc/craftcore`,
       systemd credentials, `CRAFTCORE_AGENT_STATE_ROOT`) is already
       covered -- no extra mask, but it was still parsed, not skipped.
       Any other target is masked (`--ro-bind /dev/null`).
    4. Construct masks: `--ro-bind /dev/null` for each `*.service` file,
       `--tmpfs` for each `*.service.d/` directory, `--ro-bind /dev/null`
       for each discovered external EnvironmentFile target.

    No best-effort fallback (M2 p8): an unreadable CraftCore unit file, or
    an unparseable EnvironmentFile declaration, raises
    `ProductRunConfinementError`. Scoped strictly to the installation unit prefix
    (legacy `ai-platform-*`) -- not
    a general host systemd parser (M2 p9).
    """
    if not system_dir.is_dir():
        return []

    protected = protected_craftcore_trees()
    try:
        entries = sorted(system_dir.glob(_installation_layout().unit_prefix + "*"))
    except OSError as exc:  # pragma: no cover - defensive
        raise ProductRunConfinementError(
            f"CraftCore systemd metadata under '{system_dir}' could not be enumerated: "
            f"{exc}; Product Run confinement fails closed (ADR SS31.3.1 M2)."
        ) from exc

    service_files: list[Path] = []
    dropin_dirs: list[Path] = []
    files_to_parse: list[Path] = []
    for entry in entries:
        if entry.is_dir() and entry.name.endswith(".service.d"):
            dropin_dirs.append(entry)
            try:
                files_to_parse.extend(sorted(entry.glob("*.conf")))
            except OSError as exc:  # pragma: no cover - defensive
                raise ProductRunConfinementError(
                    f"CraftCore drop-in dir '{entry}' could not be listed: {exc}; "
                    f"Product Run confinement fails closed (ADR SS31.3.1 M2)."
                ) from exc
        elif entry.is_file() and entry.name.endswith(".service"):
            service_files.append(entry)
            files_to_parse.append(entry)

    external_targets: list[str] = []
    for unit_file in files_to_parse:
        try:
            body = unit_file.read_text(encoding="utf-8", errors="strict")
        except (OSError, UnicodeDecodeError) as exc:
            raise ProductRunConfinementError(
                f"CraftCore unit metadata '{unit_file}' could not be read: {exc}; "
                f"Product Run confinement fails closed (ADR SS31.3.1 M2 p8)."
            ) from exc
        for raw_target in _parse_environment_file_targets(body, origin=str(unit_file)):
            try:
                canonical = Path(raw_target).resolve()
            except (OSError, RuntimeError) as exc:
                raise ProductRunConfinementError(
                    f"EnvironmentFile target '{raw_target}' in '{unit_file}' could not "
                    f"be canonicalized: {exc}; Product Run confinement fails closed "
                    f"(ADR SS31.3.1 M2 p5)."
                ) from exc
            if any(is_path_inside_directory(canonical, tree) for tree in protected):
                continue  # already covered by that structural mask
            external_targets.append(str(canonical))

    args: list[str] = []
    for svc in service_files:
        args += ["--ro-bind", "/dev/null", str(svc)]
    for dropin in dropin_dirs:
        args += ["--tmpfs", str(dropin)]
    seen: set[str] = set()
    for target in external_targets:
        if target in seen:
            continue
        seen.add(target)
        args += ["--ro-bind", "/dev/null", target]
    return args


def _var_run_is_run_alias(var_run: Path = Path("/var/run")) -> bool:
    """True on hosts (Ubuntu 24.04 and every modern systemd distro) where
    `/var/run` is a symlink whose canonical target is `/run` itself or a
    path under it.

    On such a host, once `/run` is replaced by a private `tmpfs`, the
    inherited `/var/run` symlink already resolves ONLY to that private
    tree -- there is no host `/run` left for it to alias (S10). Emitting an
    independent `--tmpfs /var/run` there is not only unnecessary, it makes
    `bwrap` abort before the provider spawn:

        bwrap: Can't mount tmpfs on /newroot/var/run: No such file or directory

    because the mount target is a symlink into the (already-replaced)
    `/run`. This is the exact live Deployment defect this helper fixes.
    """
    try:
        if not var_run.is_symlink():
            return False
        target = var_run.resolve()
    except (OSError, RuntimeError):
        return False
    run = Path("/run")
    return target == run or is_path_inside_directory(target, run)


def _host_ipc_isolation_args() -> list[str]:
    """Revision 4 (ADR SS31.1/SS31.2, S9/S10): make host `/run` and
    `/var/run` structurally private, then re-publish read-only ONLY the
    non-socket DNS runtime files. Known host-management control sockets that
    live outside `/run` (S9 p.3) are masked structurally when present.

    `/run` is always a fresh private `tmpfs` -- host `/run` (Docker,
    containerd, system D-Bus, systemd private/control, Tailscale, snapd,
    every other socket under it) is simply not mounted, so a socket that
    appears there after sandbox start is never inherited.

    `/var/run` (S10 -- must not be an alternate path to host `/run`):

    * Ubuntu / modern systemd layout -- `/var/run` is a symlink to `/run`:
      the inherited symlink now resolves to the private `/run` `tmpfs`.
      NOTHING extra is emitted; an independent `--tmpfs /var/run` there
      aborts `bwrap` (mount through a symlink target).
    * `/var/run` is a real directory (or a symlink NOT aliasing `/run`):
      it gets its own private `--tmpfs /var/run`.

    Either way host control IPC is unreachable through both paths, and no
    writable host runtime directory is bind-mounted.
    """
    args: list[str] = ["--tmpfs", "/run"]
    if not _var_run_is_run_alias():
        # Real directory, or a symlink that does not alias host /run:
        # give /var/run its own private tmpfs so it cannot reach host /run.
        args += ["--tmpfs", "/var/run"]
    # DNS runtime files, re-published read-only AFTER `--tmpfs /run` so
    # `bwrap` creates the `/run/systemd/resolve/` mount points on the
    # private tmpfs, not against the host tree. `--ro-bind-try` -> a host
    # without systemd-resolved simply keeps the `/etc/resolv.conf` it
    # already has via `--ro-bind / /`; an absent file never re-exposes any
    # part of host `/run`.
    for dns_file in _DNS_RUNTIME_FILES:
        args += ["--ro-bind-try", dns_file, dns_file]
    for sock in _KNOWN_NON_RUN_MANAGEMENT_SOCKET_PATHS:
        if Path(sock).exists():
            args += ["--ro-bind", "/dev/null", sock]
    return args


def _private_home_overlay_args(host_home: Path) -> list[str]:
    """Revision 4 (ADR SS12.3 c, SS31.3): mask host `/root` entirely -- so
    SSH material, shell history, backups,
    unrelated accounts and every other operator secret are simply absent
    (structural default-deny, not a growing denylist). Install/toolchain
    material and the narrow per-provider auth allowlist are re-published
    separately by `_provider_installation_ro_binds` /
    `_provider_auth_overlay_binds`.
    """
    return ["--tmpfs", str(host_home)]


def _codex_installation_ro_binds(host_home: Path) -> list[str]:
    """Re-review M1 (ADR SS31.5 p7): re-expose read-only ONLY the exact
    Codex installation subtree the executable symlink target needs, after
    host `/root` is masked. Fails closed if the target cannot be resolved
    to a safe location.

    * `~/.local` / `/usr/...` install -> already covered by the generic
      `.local` re-expose / the broad `--ro-bind / /`; nothing extra.
    * `~/.codex/packages/...` standalone layout -> re-expose the smallest
      stable root `~/.codex/packages` (NOT the whole `~/.codex`).
    * anything else under host HOME, or an unresolvable target, or a
      symlink escaping `~/.codex` -> **fail closed** (Codex Product Run
      does not start) rather than widening exposure.
    """
    hint = os.environ.get("CODEX_PATH") or shutil.which("codex")
    if not hint:
        hint = str(host_home / ".local" / "bin" / "codex")
    try:
        canonical = Path(hint).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ProductRunConfinementError(
            f"Codex executable ('{hint}') could not be resolved; Codex Product Run "
            f"fails closed (ADR SS31.5 M1, SS20): {exc}"
        ) from exc
    if not canonical.is_file():
        raise ProductRunConfinementError(
            f"Codex executable ('{hint}') resolves to '{canonical}', which is not a "
            f"regular file; Codex Product Run fails closed (ADR SS31.5 M1, SS20)."
        )

    home_real = _resolve_optional(host_home)
    if not is_path_inside_directory(canonical, home_real):
        return []  # system-wide install, visible via --ro-bind / /

    if is_path_inside_directory(canonical, _resolve_optional(host_home / ".local")):
        return []  # covered by the generic .local re-expose

    codex_home_real = _resolve_optional(host_home / ".codex")
    packages_nominal = host_home / _CODEX_PACKAGES_REL
    try:
        packages_real = packages_nominal.resolve(strict=True)
    except (OSError, RuntimeError):
        packages_real = None

    if (
        packages_real is not None
        and is_path_inside_directory(packages_real, codex_home_real)
        and is_path_inside_directory(canonical, packages_real)
    ):
        # Bind the real install dir at its nominal `~/.codex/packages` path
        # so the symlink chain (`~/.local/bin/codex` ->
        # `~/.codex/packages/standalone/current/bin/codex`) resolves inside
        # the sandbox. `--ro-bind` (not -try): we verified it exists.
        return ["--ro-bind", str(packages_real), str(packages_nominal)]

    raise ProductRunConfinementError(
        f"Codex executable resolves to '{canonical}', an unsupported location under "
        f"host HOME outside the '{_CODEX_PACKAGES_REL}' install subtree (or a symlink "
        f"escaping '~/.codex'); Codex Product Run fails closed rather than exposing a "
        f"broader host tree (ADR SS31.5 M1 p6/p7, SS20)."
    )


def _provider_installation_ro_binds(provider: str, host_home: Path) -> list[str]:
    """Generic toolchain re-expose (`~/.local`, `~/.nvm`) for every
    provider, plus the provider-specific installation subtree (Codex, M1).
    """
    args: list[str] = []
    for rel in _HOST_HOME_INSTALL_RO:
        src = host_home / rel
        args += ["--ro-bind-try", str(src), str(src)]
    if provider == "codex":
        args += _codex_installation_ro_binds(host_home)
    return args


# Direct Artifact reading: canonical Artifact files live in
# `<workspace>/.artifacts/`, inside the writable Workspace bind. They are made
# read-only for the confined agent so it can read them directly (no copy) but
# can neither modify nor delete the authoritative bytes or `.manifest.json`.
# Only the two backend-created scratch areas an agent legitimately writes to
# (the producer staging root `.pending`, and the per-Run input copies root
# `.inputs`, whose copies Artifact Inputs deliberately keep modifiable) are
# re-bound writable on top. Every canonical write (register_artifact, manifest
# rewrite, delete) happens in the backend process, outside this sandbox.
#
# FAIL CLOSED: if the read-only protection cannot be established (the
# directory, or either scratch root, is a symlink, a non-directory, resolves
# outside the expected tree, or cannot be created), the launch is refused with
# an explicit `ProductRunConfinementError` -- the Product Run never proceeds
# with a writable canonical `.artifacts/`.
#
# Remaining limitation (TOCTOU): the checks below and the later `bwrap` mount
# are separate steps and `bwrap` resolves the bind sources by path. A process
# that can already write inside the Workspace (e.g. a concurrent Run in the
# same Workspace) could in principle swap a validated path between the check
# and the mount. The checks use `lstat` (no symlink following) so a pre-existing
# unsafe state is always caught; the swap window is narrowed, not eliminated.
_ARTIFACTS_DIR_NAME = ".artifacts"
_ARTIFACT_WRITABLE_SCRATCH_DIRS: tuple[str, ...] = (".pending", ".inputs")


def _require_real_directory(path: Path, *, what: str, create: bool) -> None:
    """`path` must be a real directory (not a symlink, not any other object).
    A missing path is created when `create` is set. Raises
    `ProductRunConfinementError` otherwise."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if not create:
            raise ProductRunConfinementError(
                f"{what} is missing; Product Run fails closed (Artifact read-only protection)."
            ) from None
        try:
            os.mkdir(path)
            info = os.lstat(path)
        except OSError as exc:
            raise ProductRunConfinementError(
                f"{what} could not be created ({type(exc).__name__}); Product Run fails closed "
                "(Artifact read-only protection)."
            ) from exc
    except OSError as exc:
        raise ProductRunConfinementError(
            f"{what} could not be inspected ({type(exc).__name__}); Product Run fails closed "
            "(Artifact read-only protection)."
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise ProductRunConfinementError(
            f"{what} is a symlink; Product Run fails closed instead of running with writable "
            "canonical Artifacts."
        )
    if not stat.S_ISDIR(info.st_mode):
        raise ProductRunConfinementError(
            f"{what} is not a directory; Product Run fails closed (Artifact read-only protection)."
        )


def shared_scientific_binds() -> list[str]:
    """`SharedScientificBinds` (shared scientific environment policy):
    writable `--bind` of the shared scientific root plus a read-only overlay of
    its canonical `packages/` subtree. Emitted after the `writable_roots`
    binds and, like the provider-auth overlays, with the read-only child bind
    AFTER the writable parent so it wins the overlay ordering.

    A host without the root (not yet provisioned) is skipped silently: the Run
    does not fail and the scientific capability is simply unavailable
    (Shared Scientific Environment ADR SS4.2 p.8). When the root exists, each
    read-only subtree (`packages/`) must be a real directory; a missing,
    symlinked or non-directory one fails closed -- the read-only overlay is
    never skipped. A root that is a symlink, or that overlaps a protected
    CraftCore tree, also fails closed -- the exception
    must never become a path into the masked repository / secrets.
    """
    root = SHARED_SCIENTIFIC_ROOT
    if not root.is_dir():
        return []
    if root.is_symlink():
        raise ProductRunConfinementError(
            f"Shared scientific root {root} is a symlink; Product Run fails closed."
        )
    for tree in protected_craftcore_trees():
        if _overlaps(root.resolve(), tree):
            raise ProductRunConfinementError(
                f"Shared scientific root {root} overlaps protected CraftCore tree {tree}; "
                "Product Run fails closed."
            )
    # The writable parent bind below would leave a missing / symlinked / non-
    # directory read-only subtree writable (or let a Run create it), so every
    # read-only subtree must be a real directory BEFORE any bind is built.
    for name in SHARED_SCIENTIFIC_READ_ONLY_SUBTREES:
        sub = root / name
        if sub.is_symlink() or not sub.is_dir():
            raise ProductRunConfinementError(
                f"Shared scientific read-only subtree {sub} is missing, a symlink or not a "
                "real directory; Product Run fails closed."
            )
    args = ["--bind", str(root), str(root)]
    for name in SHARED_SCIENTIFIC_READ_ONLY_SUBTREES:
        sub = root / name
        args += ["--ro-bind", str(sub), str(sub)]
    return args


def _artifact_read_only_binds(confinement: "ProductRunConfinement") -> list[str]:
    root = confinement.primary_root
    try:
        real_root = Path(os.path.realpath(root))
    except OSError as exc:
        raise ProductRunConfinementError(
            f"Workspace root could not be resolved ({type(exc).__name__}); Product Run fails closed."
        ) from exc
    artifacts_dir = root / _ARTIFACTS_DIR_NAME
    _require_real_directory(artifacts_dir, what="Workspace .artifacts", create=True)
    if Path(os.path.realpath(artifacts_dir)) != real_root / _ARTIFACTS_DIR_NAME:
        raise ProductRunConfinementError(
            "Workspace .artifacts resolves outside the Workspace; Product Run fails closed."
        )
    # Create/validate the scratch roots up front so the writable re-binds below
    # exist for every launch, including a long-lived session whose later turns
    # stage new subdirectories under them.
    for name in _ARTIFACT_WRITABLE_SCRATCH_DIRS:
        scratch = artifacts_dir / name
        _require_real_directory(scratch, what=f"Workspace .artifacts/{name}", create=True)
        if Path(os.path.realpath(scratch)) != real_root / _ARTIFACTS_DIR_NAME / name:
            raise ProductRunConfinementError(
                f"Workspace .artifacts/{name} resolves outside the Artifact scratch area; "
                "Product Run fails closed."
            )
    args = ["--ro-bind", str(artifacts_dir), str(artifacts_dir)]
    for name in _ARTIFACT_WRITABLE_SCRATCH_DIRS:
        scratch = artifacts_dir / name
        args += ["--bind", str(scratch), str(scratch)]
    return args


def _provider_auth_overlay_binds(
    provider: str, host_home: Path, agent_state_subtree: Path
) -> list[str]:
    """Re-review M3 (ADR SS31.5): re-publish read-only ONLY the narrow,
    explicit per-provider auth/config file allowlist
    (`_PROVIDER_AUTH_FILES`) *inside* the private HOME (the writable
    agent-state subtree). Emitted by the caller AFTER the writable
    agent-state bind so the read-only child bind wins the overlay ordering
    and cannot be replaced from inside.

    * A missing source file is skipped (`--ro-bind-try` semantics) -- the
      provider falls back to env-var auth (category B).
    * An existing source file is canonicalized; if it escapes the
      provider's own config area under the host HOME (symlink to unrelated
      material, `..`), that provider's Product Run **fails closed**
      (SS31.5 p7) rather than exposing it.
    * Only files are overlaid -- never a whole directory.
    """
    args: list[str] = []
    home_real = _resolve_optional(host_home)
    for rel in _PROVIDER_AUTH_FILES.get(provider, ()):
        src = host_home / rel
        if not src.exists() and not src.is_symlink():
            continue  # optional; provider may authenticate via env vars
        try:
            src_real = src.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ProductRunConfinementError(
                f"{provider} auth overlay source '{src}' could not be resolved: {exc}; "
                f"Product Run fails closed (ADR SS31.5 M3 p7)."
            ) from exc
        if not src_real.is_file():
            raise ProductRunConfinementError(
                f"{provider} auth overlay source '{src}' resolves to '{src_real}', not "
                f"a regular file; Product Run fails closed (ADR SS31.5 M3 p7)."
            )
        # The allowed area is the top-level config dir/file named in the
        # allowlist entry, taken LEXICALLY under the host HOME (e.g.
        # `<home>/.claude` for `.claude/settings.json`, `<home>/.claude.json`
        # for itself) -- never itself resolved, so a symlinked `.claude`
        # dir or `.claude.json` file cannot redefine the area. The resolved
        # source must stay inside that area AND inside the host HOME: no
        # symlink escape to `.ssh`, another account, `..`, etc.
        area = home_real / Path(rel).parts[0]
        if not (src_real == area or is_path_inside_directory(src_real, area)) or not (
            is_path_inside_directory(src_real, home_real)
        ):
            raise ProductRunConfinementError(
                f"{provider} auth overlay source '{src}' resolves outside its config "
                f"area ('{src_real}'); Product Run fails closed rather than exposing it "
                f"(ADR SS31.5 M3 p7)."
            )
        args += ["--ro-bind", str(src_real), str(agent_state_subtree / rel)]
    return args


# Codex exec options that consume a following value token (re-review M5).
_CODEX_EXEC_VALUE_OPTS: frozenset[str] = frozenset(
    {"--cd", "-C", "--sandbox", "-s", "--model", "-m", "--config", "-c",
     "--image", "-i", "--color", "--output-last-message", "--profile"}
)
_CODEX_SANDBOX_OPTS: frozenset[str] = frozenset({"-s", "--sandbox"})
_CODEX_BYPASS_FLAG = "--dangerously-bypass-approvals-and-sandbox"
_CODEX_ACCEPTED_SANDBOX = "danger-full-access"


def _apply_codex_sandbox_axis(command: Sequence[str], provider: str) -> list[str]:
    """Re-review M5 (ADR SS31.6): for a CraftCore-managed Codex `exec`
    family launch (ordinary / `resume` / streaming), enforce EXACTLY one
    sandbox axis option -- `-s danger-full-access` / `--sandbox
    danger-full-access` -- which disables ONLY Codex's nested OS sandbox
    (incompatible with the outer unprivileged user namespace; its
    `workspace-write` preset also disables network -- F20/F21).

    The exec option region is identified **structurally**, not by scanning
    arbitrary content: our runners always build
    `[<codex>, "exec", <exec-opts...>, <prompt>]` or
    `[<codex>, "exec", <exec-opts...>, "resume", <session-id>, <prompt>]`.
    Re-review M5: the runners now place EVERY exec option -- including each
    `--image <path>` -- before the positional portion, so this grammar
    holds for the ordinary, resume and streaming paths. Only the tokens
    strictly inside `<exec-opts...>` are inspected -- the prompt (always the
    last token) and the resume `<session-id>` are never parsed, so a prompt
    equal to / containing `danger-full-access`, `-s`, `--sandbox` or
    `--image` cannot affect the decision.

    Cases (M5 p5/p8):
      * no sandbox option           -> inject exactly one `-s danger-full-access`
      * one `... danger-full-access` -> accept unchanged
      * one other sandbox value      -> fail closed (conflict)
      * duplicate sandbox options    -> fail closed
      * `-s` / `--sandbox` with no value in the option region -> fail closed
      * ANY value option (e.g. `--image`, `--model`, `--cd`) truncated
        without its value inside the option region -> fail closed
      * `--dangerously-bypass-approvals-and-sandbox` in the option region -> fail closed
      * command shape not a supported Codex exec form -> fail closed

    The approval axis is left at Codex's own `exec` default (non-interactive
    by construction -- F21; the CraftCore-owned PEO/governance boundary is
    enforced by the backend outside this process, SS31.6.2). Emitted only
    here, only after confinement construction (SS31.6.5); never written to
    `~/.codex/config.toml`, never to an operator shell, never to external
    console Codex. The ACP path (`cmd[1] != "exec"`) is untouched -- it
    stays fail-closed under Stage 0 (SS31.6.4).
    """
    cmd = list(command)
    if provider != "codex":
        return cmd
    # The combined bypass flag is prohibited on any CraftCore Codex path
    # (M5 p5, SS31.6.1). Checked as an exact-token match over the whole
    # command -- a real prompt is a single free-text token and is never
    # exactly this flag; failing closed is the safe direction regardless.
    if _CODEX_BYPASS_FLAG in cmd:
        raise ProductRunConfinementError(
            f"Codex '{_CODEX_BYPASS_FLAG}' is prohibited for a CraftCore-managed "
            f"Product Run (ADR SS31.6.1 M5 p5)."
        )
    # ACP / non-exec Codex launch paths: the exec subcommand is always at
    # index 1 for the runners this function governs. Anything else is not
    # an exec-family command and is handled (fail-closed) elsewhere.
    if len(cmd) < 2 or cmd[1] != "exec":
        return cmd
    if len(cmd) < 3:
        raise ProductRunConfinementError(
            "Codex exec command has no prompt/positional argument; unsupported shape, "
            "Product Run fails closed (ADR SS31.6 M5 p9)."
        )

    # Structural option region: everything between "exec" and the trailing
    # positional(s). `resume` shape = last three tokens are
    # (resume, session-id, prompt); otherwise the last token is the prompt.
    if len(cmd) >= 5 and cmd[-3] == "resume":
        option_region = cmd[2:-3]
    else:
        option_region = cmd[2:-1]

    sandbox_values: list[str] = []
    i = 0
    while i < len(option_region):
        tok = option_region[i]
        if tok in _CODEX_SANDBOX_OPTS:
            if i + 1 >= len(option_region):
                raise ProductRunConfinementError(
                    "Codex sandbox option has no value; malformed exec command, "
                    "Product Run fails closed (ADR SS31.6 M5 p5)."
                )
            sandbox_values.append(option_region[i + 1])
            i += 2
            continue
        if tok.startswith("--sandbox=") or tok.startswith("-s="):
            sandbox_values.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok in _CODEX_EXEC_VALUE_OPTS:
            if i + 1 >= len(option_region):
                raise ProductRunConfinementError(
                    f"Codex exec option '{tok}' has no value inside the option region; "
                    f"malformed exec command, Product Run fails closed "
                    f"(ADR SS31.6 M5 p8)."
                )
            i += 2
            continue
        if tok.startswith("--") and "=" in tok:
            i += 1  # `--key=value` inline form
            continue
        i += 1

    if len(sandbox_values) > 1:
        raise ProductRunConfinementError(
            "Codex exec has duplicate -s/--sandbox options; Product Run fails closed "
            "(ADR SS31.6 M5 p5)."
        )
    if len(sandbox_values) == 1:
        if sandbox_values[0] == _CODEX_ACCEPTED_SANDBOX:
            return cmd
        raise ProductRunConfinementError(
            f"Codex exec sandbox axis is '{sandbox_values[0]}', but a CraftCore-managed "
            f"Product Run requires exactly '{_CODEX_ACCEPTED_SANDBOX}'; Product Run "
            f"fails closed (ADR SS31.6 M5 p5)."
        )
    return cmd[:2] + ["-s", _CODEX_ACCEPTED_SANDBOX] + cmd[2:]


# Managed Coding-Agent Development Environment ADR (CP-1..CP-5): a
# CraftCore-managed Claude Code print-mode (`claude -p`) Run has no terminal
# and no channel to answer Claude's own per-command permission prompt, so
# `acceptEdits` blocks ordinary development commands (`go`, `gofmt`,
# `python3 script.py`, compound commands) with "This command requires
# approval". Inside the built confinement -- the actual execution boundary
# (ADR D2) -- the axis is therefore `bypassPermissions`. Claude refuses that
# mode for uid 0 unless it is told it runs in a sandbox (`IS_SANDBOX=1`); the
# confined process is uid 0 only inside an unprivileged user namespace with
# an empty capability set, so the marker is truthful, and it is set only on
# the confined print-mode launch environment (never host-global).
_CLAUDE_PERMISSION_OPT = "--permission-mode"
_CLAUDE_MANAGED_PERMISSION_MODE = "bypassPermissions"
_CLAUDE_SANDBOX_ENV = "IS_SANDBOX"
_CLAUDE_PRINT_FLAGS: frozenset[str] = frozenset({"-p", "--print"})


def _is_claude_print_launch(command: Sequence[str], provider: str) -> bool:
    """True only for a non-interactive Claude print-mode launch. The
    interactive Runtime `claude` PTY has a terminal and its own approval UI,
    so it is left untouched. Our runners deliver the prompt over stdin, never
    argv, so `-p` here is always the CLI flag."""
    return provider == "claude" and any(tok in _CLAUDE_PRINT_FLAGS for tok in command)


def _apply_claude_permission_axis(command: Sequence[str], provider: str) -> list[str]:
    """Emit exactly one `--permission-mode bypassPermissions` for a
    CraftCore-managed Claude print-mode launch (see the block comment
    above). Emitted only here, after confinement construction (ADR
    SS31.6.5 pattern); never written to a Claude settings file, never
    applied to interactive or external-console Claude. Duplicate or
    value-less `--permission-mode` options fail closed (CP-4)."""
    cmd = list(command)
    if not _is_claude_print_launch(cmd, provider):
        return cmd
    positions = [
        i for i, tok in enumerate(cmd)
        if tok == _CLAUDE_PERMISSION_OPT or tok.startswith(_CLAUDE_PERMISSION_OPT + "=")
    ]
    if len(positions) > 1:
        raise ProductRunConfinementError(
            "Claude print-mode command has duplicate --permission-mode options; "
            "Product Run fails closed (Managed Coding-Agent Development Environment ADR CP-4)."
        )
    if not positions:
        idx = next(i for i, tok in enumerate(cmd) if tok in _CLAUDE_PRINT_FLAGS)
        return cmd[: idx + 1] + [_CLAUDE_PERMISSION_OPT, _CLAUDE_MANAGED_PERMISSION_MODE] + cmd[idx + 1 :]
    i = positions[0]
    if cmd[i] != _CLAUDE_PERMISSION_OPT:  # `--permission-mode=<value>` inline form
        cmd[i] = f"{_CLAUDE_PERMISSION_OPT}={_CLAUDE_MANAGED_PERMISSION_MODE}"
        return cmd
    if i + 1 >= len(cmd) or cmd[i + 1].startswith("-"):
        raise ProductRunConfinementError(
            "Claude --permission-mode has no value; malformed command, Product Run "
            "fails closed (Managed Coding-Agent Development Environment ADR CP-4)."
        )
    cmd[i + 1] = _CLAUDE_MANAGED_PERMISSION_MODE
    return cmd


# Agent Capability Parity (Managed Coding-Agent Development Environment ADR,
# Revision 3, Appendix D.3; Qwen inline-content ADR Revision 2 SS19.2): a
# CraftCore-managed headless Qwen Code Run has no terminal and no channel to
# answer Qwen's own approval prompt. Static analysis of the installed CLI
# (0.25.1) shows that in non-interactive mode with `--approval-mode default`
# it deny-lists `run_shell_command`, `monitor`, `edit` and `write_file`
# before the tool registry is built, unless each is explicitly allowed
# (`--allowed-tools` merges into the permission allow rules and lifts
# exactly that deny). That is why the model reported its shell as
# unavailable. Inside the built confinement -- the actual execution boundary
# (ADR D2) -- the axis is therefore D.3 step 2: allow those four tools as
# WHOLE tools (no command parsing, no per-command or per-package allowlist),
# so ordinary commands, Python, venv and pip work. `--approval-mode` stays
# `default`; nothing broader (`yolo`) is selected.
_QWEN_ALLOWED_TOOLS_OPT = "--allowed-tools"
_QWEN_MANAGED_ALLOWED_TOOLS: tuple[str, ...] = ("run_shell_command", "monitor", "edit", "write_file")
_HEADLESS_OUTPUT_FORMAT_FLAG = "--output-format"


def _is_qwen_headless_chat_launch(command: Sequence[str], provider: str) -> bool:
    """True only for a non-interactive Qwen chat launch (`--output-format
    json`, prompt on stdin). The interactive Runtime `qwen` PTY has a terminal
    and its own approval UI, so it is left untouched."""
    return provider == "qwen" and _HEADLESS_OUTPUT_FORMAT_FLAG in command


def _apply_qwen_permission_axis(command: Sequence[str], provider: str) -> list[str]:
    """Emit the whole-tool allow rules for a CraftCore-managed headless Qwen
    launch, immediately after the executable (so each `=`-bound option is
    never adjacent to a positional token that yargs' array parsing could
    swallow). Emitted only here, after confinement construction; never written
    to a Qwen settings file. A pre-existing `--allowed-tools` fails closed
    (CP-4): the launch boundary is the single owner of this axis."""
    cmd = list(command)
    if not _is_qwen_headless_chat_launch(cmd, provider):
        return cmd
    if any(tok == _QWEN_ALLOWED_TOOLS_OPT or tok.startswith(_QWEN_ALLOWED_TOOLS_OPT + "=") for tok in cmd):
        raise ProductRunConfinementError(
            "Qwen headless command already has --allowed-tools; Product Run fails closed "
            "(Managed Coding-Agent Development Environment ADR CP-4)."
        )
    axis = [f"{_QWEN_ALLOWED_TOOLS_OPT}={name}" for name in _QWEN_MANAGED_ALLOWED_TOOLS]
    return cmd[:1] + axis + cmd[1:]


# Chat Console ADR Revision 5.0 (R5 SS5.3, SS5.9): the interactive Qwen Code
# `native_console` launch form. It is CLOSED and validated fail-closed here, at
# the confinement boundary, as a separate explicit parameter -- the headless
# Qwen form above (`_is_qwen_headless_chat_launch`, `_apply_qwen_permission_axis`)
# is not touched. The permission axis is the same whole-tool allow set as
# headless, emitted ONLY here (a pre-existing `--allowed-tools` is refused by the
# exact grammar); everything not allowed gets a static `deny` from the relay's
# PermissionRequest hook, and the confinement -- not the hook -- is the boundary
# (R5 SS5.9 p. 3: allow rules take precedence over the deny hook).
QWEN_NATIVE_SANDBOX_JSON_FILE = "/tmp/craftcore-qwen-events.jsonl"
QWEN_NATIVE_SETTINGS_PATH_ENV = "QWEN_CODE_SYSTEM_SETTINGS_PATH"
_QWEN_NATIVE_INPUT_FILE_NAME = "input.jsonl"
_QWEN_NATIVE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_QWEN_NATIVE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")


def _validate_qwen_native_command(command: Sequence[str], confinement: ProductRunConfinement) -> None:
    """The exact permitted grammar of the interactive Qwen launch (any other
    token, flag or order fails closed):

    qwen --auth-type openai -m <model> --approval-mode default --chat-recording
         (--session-id <id> | -r <id>) --json-file <sandbox /tmp file>
         --input-file <absolute backend input file>

    In particular: no `-p`/positional prompt/`-i`, no `--yolo` or other
    `--approval-mode`, no `--openai-api-key`, no `--json-schema`/`--json-fd`, no
    `--allowed-tools` (the launch boundary is the single owner of that axis)."""
    if confinement.provider != "qwen":
        raise ProductRunConfinementError(
            "the Qwen native_console launch form is only valid for provider 'qwen'; Product Run fails closed."
        )
    cmd = list(command)
    ok = (
        len(cmd) == 14
        and os.path.basename(cmd[0]) == "qwen"
        and cmd[1:3] == ["--auth-type", "openai"]
        and cmd[3] == "-m"
        and _QWEN_NATIVE_MODEL_RE.match(cmd[4]) is not None
        and cmd[5:8] == ["--approval-mode", "default", "--chat-recording"]
        and cmd[8] in ("--session-id", "-r")
        and _QWEN_NATIVE_SESSION_ID_RE.match(cmd[9]) is not None
        and cmd[10] == "--json-file"
        and cmd[11] == QWEN_NATIVE_SANDBOX_JSON_FILE
        and cmd[12] == "--input-file"
        and os.path.isabs(cmd[13])
        and os.path.normpath(cmd[13]) == cmd[13]
        and os.path.basename(cmd[13]) == _QWEN_NATIVE_INPUT_FILE_NAME
    )
    if not ok:
        raise ProductRunConfinementError(
            "the Qwen native_console launch form does not match its exact permitted command grammar; "
            "Product Run fails closed."
        )


def _apply_qwen_native_permission_axis(command: Sequence[str]) -> list[str]:
    """Whole-tool allow rules for the (already validated) interactive Qwen
    launch, immediately after the executable like the headless axis."""
    cmd = list(command)
    axis = [f"{_QWEN_ALLOWED_TOOLS_OPT}={name}" for name in _QWEN_MANAGED_ALLOWED_TOOLS]
    return cmd[:1] + axis + cmd[1:]


def _validated_qwen_native_settings_path(settings_path: Path | None) -> str:
    """The backend-written system settings file (hooks + auxiliary-request
    switches): must be a plain, canonical, symlink-free regular file."""
    if settings_path is None:
        raise ProductRunConfinementError(
            "the Qwen native_console launch form needs the backend-prepared system settings file; "
            "Product Run fails closed."
        )
    try:
        real = Path(os.path.realpath(settings_path))
        if real != Path(settings_path) or Path(settings_path).is_symlink() or not real.is_file():
            raise ProductRunConfinementError(
                "the Qwen system settings file is not a plain, symlink-free regular file; Product Run fails closed."
            )
    except OSError as exc:
        raise ProductRunConfinementError(
            f"the Qwen system settings file is not usable: {exc}; Product Run fails closed."
        ) from exc
    return str(real)


# Agent Capability Parity, Appendix D.3/D.7 -- Gemini CLI. Source-supported
# (NOT run-verified; Gemini is deliberately never executed in this stage):
# in the installed 0.56.0 the non-interactive default decision is DENY and
# `--approval-mode auto_edit` auto-approves edit tools only, so
# `run_shell_command` is declined. `--allowed-tools` is deprecated in favour
# of the Policy Engine, whose documented launch-scoped surface is
# `--policy <toml file or dir>` (loaded in the user tier, outranking the
# built-in default rules). The axis writes one fixed, code-owned policy
# file into the private per-Workspace agent-state subtree (already a
# writable root at the same path inside the sandbox) and points `--policy`
# at it: the shell tool is allowed as a WHOLE tool (D.3 step 2; no command
# prefixes, no package allowlist) with redirection allowed so ordinary
# `python3 x.py > out.txt` / `pip install ... 2>&1` commands are not
# downgraded. Nothing is written to host-global Gemini configuration.
_GEMINI_POLICY_OPT = "--policy"
_GEMINI_POLICY_DIRNAME = ".craftcore-policy"
_GEMINI_POLICY_FILENAME = "local-execution.toml"
_GEMINI_POLICY_TOML = """# Written by CraftCore at every confined headless Gemini launch.
# Agent Capability Parity (Managed Coding-Agent Development Environment ADR,
# Revision 3, Appendix D.3): allow the local command tool as a whole inside
# the CraftCore confinement. Do not edit; it is rewritten on each launch.
[[rule]]
toolName = "run_shell_command"
decision = "allow"
priority = 900
allowRedirection = true
"""


def _is_gemini_headless_chat_launch(command: Sequence[str], provider: str) -> bool:
    return provider == "gemini" and _HEADLESS_OUTPUT_FORMAT_FLAG in command


def _apply_gemini_permission_axis(
    command: Sequence[str], provider: str, confinement: "ProductRunConfinement"
) -> list[str]:
    """Write the fixed Gemini policy file and add `--policy=<path>` to a
    CraftCore-managed headless Gemini launch. Any failure to materialize the
    file, a pre-existing `--policy`, or a path the CLI's comma-separated
    option could not carry fails closed (CP-4) instead of silently falling
    back to the blocking behaviour."""
    cmd = list(command)
    if not _is_gemini_headless_chat_launch(cmd, provider):
        return cmd
    if any(tok == _GEMINI_POLICY_OPT or tok.startswith(_GEMINI_POLICY_OPT + "=") for tok in cmd):
        raise ProductRunConfinementError(
            "Gemini headless command already has --policy; Product Run fails closed "
            "(Managed Coding-Agent Development Environment ADR CP-4)."
        )
    policy_dir = confinement.agent_state_subtree / _GEMINI_POLICY_DIRNAME
    policy_path = policy_dir / _GEMINI_POLICY_FILENAME
    if "," in str(policy_path):
        raise ProductRunConfinementError(
            "Gemini policy path contains a comma and cannot be passed to --policy; "
            "Product Run fails closed (Managed Coding-Agent Development Environment ADR CP-4)."
        )
    try:
        policy_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = policy_dir / (_GEMINI_POLICY_FILENAME + ".tmp")
        tmp_path.write_text(_GEMINI_POLICY_TOML, encoding="utf-8")
        os.replace(tmp_path, policy_path)
    except OSError as exc:
        raise ProductRunConfinementError(
            f"Could not materialize the Gemini policy file ({type(exc).__name__}); Product Run "
            "fails closed (Managed Coding-Agent Development Environment ADR CP-4)."
        ) from exc
    return cmd[:1] + [f"{_GEMINI_POLICY_OPT}={policy_path}"] + cmd[1:]


# Chat Console ADR SS12 / SS23.1: the interactive Claude `native_console`
# launch form. The confinement boundary stays the authority: this is the only
# provider-specific computed state it accepts (the exact, host-prepared
# `<agent-state>/.claude/.claude.json`, re-published read-only, plus
# `CLAUDE_CONFIG_DIR` pointing at `<agent-state>/.claude`), and the launch
# form is validated fail-closed -- never a generic environment/bind escape.
_CLAUDE_NATIVE_CONFIG_SUBDIR = ".claude"
_CLAUDE_NATIVE_STATE_FILE = ".claude.json"
_CLAUDE_NATIVE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
# Operator-approved ADR correction (Chat Console ADR Revision 2.2, SS12.10):
# native_console runs under the SAME confined `bypassPermissions` axis as the
# existing headless print-mode launch (`_CLAUDE_MANAGED_PERMISSION_MODE`); the
# confinement -- not Claude's own prompt -- is the security boundary.
_CLAUDE_NATIVE_PERMISSION_MODE = _CLAUDE_MANAGED_PERMISSION_MODE
_CLAUDE_NATIVE_FORBIDDEN_FLAGS: frozenset[str] = frozenset(
    {"-p", "--print", "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"}
)


def _validate_claude_native_command(command: Sequence[str], confinement: ProductRunConfinement) -> None:
    if confinement.provider != "claude":
        raise ProductRunConfinementError(
            "the Claude native_console launch form is only valid for provider 'claude'; "
            "Product Run fails closed."
        )
    cmd = list(command)
    if "--" in cmd:
        # Everything after the terminator is the positional prompt, not flags.
        cmd = cmd[: cmd.index("--")]
    for token in cmd:
        flag = token.split("=", 1)[0] if token.startswith("--") else token
        if flag in _CLAUDE_NATIVE_FORBIDDEN_FLAGS:
            raise ProductRunConfinementError(
                f"the Claude native_console launch form must not carry '{flag}'; Product Run fails closed."
            )
    modes = [
        i for i, tok in enumerate(cmd) if tok == _CLAUDE_PERMISSION_OPT or tok.startswith(_CLAUDE_PERMISSION_OPT + "=")
    ]
    if len(modes) != 1:
        raise ProductRunConfinementError(
            "the Claude native_console launch form must carry exactly one --permission-mode; "
            "Product Run fails closed."
        )
    i = modes[0]
    if cmd[i] == _CLAUDE_PERMISSION_OPT:
        value = cmd[i + 1] if i + 1 < len(cmd) else ""
    else:
        value = cmd[i].split("=", 1)[1]
    if value != _CLAUDE_NATIVE_PERMISSION_MODE:
        raise ProductRunConfinementError(
            f"the Claude native_console launch form only permits --permission-mode "
            f"{_CLAUDE_NATIVE_PERMISSION_MODE}; Product Run fails closed."
        )


# The in-sandbox Claude config directory for `native_console`. It lives in the
# sandbox's PRIVATE `/run` tmpfs -- a path no agent-writable tree can influence
# -- and is assembled entirely from sources the BACKEND controls (see
# `_claude_native_config_args`). Nothing the agent can rewrite is resolved by
# `bwrap` for it: no bind source and no bind destination passes through the
# agent-state tree (launch-time TOCTOU, Implementation Review 2).
CLAUDE_NATIVE_SANDBOX_CONFIG_DIR = "/run/craftcore-claude-config"
# Persisted state shared with the headless path (session store). It is exposed
# only as a SYMLINK inside the private config dir: `bwrap --symlink` writes the
# target string verbatim and never resolves it at launch; the target is
# resolved later, inside the sandbox, within the agent's own writable state.
_CLAUDE_NATIVE_PERSISTED_SUBDIRS: tuple[str, ...] = ("projects",)


def _claude_native_config_args(
    confinement: ProductRunConfinement, host_home: Path, trust_file: Path | None
) -> list[str]:
    """Assemble the private `CLAUDE_CONFIG_DIR` (U1/U2 behaviour, no
    agent-controlled path involved):

    * `.claude.json` (exact-Workspace trust, read-only) <- a backend-written
      file inside the per-invocation CraftCore directory -- a regular file in a
      0700 directory the agent can neither see for writing nor replace; checked
      to be a real, non-symlink path;
    * credentials/settings <- the SAME validated host overlay sources the
      headless path publishes (`_provider_auth_overlay_binds`), re-targeted to
      this private directory; the host-global `.claude.json` is not used;
    * `projects` -> symlink to the agent-state `.claude/projects` (shared
      session store).
    """
    if trust_file is None:
        raise ProductRunConfinementError(
            "the Claude native_console launch form needs the backend-prepared trust state file; "
            "Product Run fails closed."
        )
    try:
        trust_real = Path(os.path.realpath(trust_file))
        if trust_real != Path(trust_file) or trust_file.is_symlink() or not trust_file.is_file():
            raise ProductRunConfinementError(
                "the Claude Workspace trust state is not a plain, symlink-free regular file; "
                "Product Run fails closed."
            )
    except OSError as exc:
        raise ProductRunConfinementError(
            f"the Claude Workspace trust state is not usable: {exc}; Product Run fails closed."
        ) from exc
    config = CLAUDE_NATIVE_SANDBOX_CONFIG_DIR
    args: list[str] = ["--dir", config, "--ro-bind", str(trust_real), f"{config}/{_CLAUDE_NATIVE_STATE_FILE}"]
    subtree = confinement.agent_state_subtree
    overlays = _provider_auth_overlay_binds("claude", host_home, subtree)
    for index in range(0, len(overlays), 3):
        flag, source, dest = overlays[index : index + 3]
        try:
            relative = Path(dest).relative_to(subtree)
        except ValueError:
            continue
        if relative.parts[:1] == (_CLAUDE_NATIVE_CONFIG_SUBDIR,) and len(relative.parts) == 2:
            args += [flag, source, f"{config}/{relative.parts[1]}"]
    for name in _CLAUDE_NATIVE_PERSISTED_SUBDIRS:
        args += ["--symlink", str(subtree / _CLAUDE_NATIVE_CONFIG_SUBDIR / name), f"{config}/{name}"]
    return args


# Chat Console ADR SS13 / SS16: the Codex `native_console` launch forms. Two
# exact command grammars exist and NOTHING else is accepted for them (fail
# closed): the per-Run direct `app-server` on a loopback WebSocket with a
# capability token (only its SHA-256 on argv), and the passive remote TUI that
# attaches to that server with the token supplied through an environment
# variable. No `-c` overrides, no sandbox/approval flags, no bypass flags, no
# `--no-daemon`, no host daemon / unix control socket, no non-loopback host.
CODEX_NATIVE_FORM_APP_SERVER = "app_server"
CODEX_NATIVE_FORM_REMOTE_TUI = "remote_tui"
_CODEX_NATIVE_FORMS = frozenset({CODEX_NATIVE_FORM_APP_SERVER, CODEX_NATIVE_FORM_REMOTE_TUI})
_CODEX_NATIVE_WS_RE = re.compile(r"^ws://127\.0\.0\.1:([0-9]{4,5})$")
_CODEX_NATIVE_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CODEX_NATIVE_THREAD_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _validate_codex_native_command(command: Sequence[str], form: str, provider: str) -> None:
    if provider != "codex":
        raise ProductRunConfinementError(
            "the Codex native_console launch forms are only valid for provider 'codex'; Product Run fails closed."
        )
    if form not in _CODEX_NATIVE_FORMS:
        raise ProductRunConfinementError(f"unknown Codex native_console launch form '{form}'; Product Run fails closed.")
    cmd = list(command)
    if not cmd or os.path.basename(cmd[0]) != "codex":
        raise ProductRunConfinementError(
            "the Codex native_console launch forms require the 'codex' executable; Product Run fails closed."
        )

    def ws_ok(token: str) -> bool:
        match = _CODEX_NATIVE_WS_RE.match(token)
        return match is not None and 1024 <= int(match.group(1)) <= 65535

    if form == CODEX_NATIVE_FORM_APP_SERVER:
        ok = (
            len(cmd) == 8
            and cmd[1] == "app-server"
            and cmd[2] == "--listen"
            and ws_ok(cmd[3])
            and cmd[4] == "--ws-auth"
            and cmd[5] == "capability-token"
            and cmd[6] == "--ws-token-sha256"
            and _CODEX_NATIVE_SHA256_RE.match(cmd[7]) is not None
        )
    else:
        ok = (
            len(cmd) == 7
            and cmd[1] == "--remote"
            and ws_ok(cmd[2])
            and cmd[3] == "--remote-auth-token-env"
            and cmd[4] == CODEX_NATIVE_CAPABILITY_TOKEN_ENV
            and cmd[5] == "resume"
            and _CODEX_NATIVE_THREAD_ID_RE.match(cmd[6]) is not None
        )
    if not ok:
        raise ProductRunConfinementError(
            f"the Codex native_console '{form}' launch form does not match its exact permitted command grammar; "
            "Product Run fails closed."
        )


def build_confined_argv(
    command: Sequence[str],
    confinement: ProductRunConfinement,
    *,
    host_home: Path | None = None,
    claude_native_console: bool = False,
    claude_native_trust_file: Path | None = None,
    codex_native_form: str | None = None,
    qwen_native_console: bool = False,
) -> list[str]:
    """Wrap `command` in the accepted `bwrap` profile.

    Invariants (ADR SS12.2 S1-S10), all established by `bwrap` here:

    * S1/S2 -- `--cap-drop ALL` gives the confined process and every
      descendant an empty capability set (effective/permitted/ambient/
      bounding); `bwrap` also sets `no_new_privs` by construction.
    * S3 -- `bwrap` creates its mount namespace and makes propagation
      private by default; there is no `--unshare-mount` flag and none is
      needed.
    * S4/S5 -- `--unshare-user` puts the process in an unprivileged user
      namespace: an in-sandbox uid 0 is not host root and cannot re-bind
      the real tree or create an access-restoring namespace.
    * S6 -- `--unshare-pid/-ipc/-cgroup/-uts` plus the empty bounding set
      are inherited by all descendants (shell, scripts, child processes).
    * S7 -- callers treat a non-zero `bwrap` exit / spawn failure as
      fail-closed.
    * S9/S10 (Revision 4) -- host `/run` is a fresh private empty `tmpfs`
      and `/var/run` resolves only into that private tree (its own `tmpfs`
      on a real-directory host, or the inherited `/var/run -> /run` symlink
      pointing at the private `/run` on Ubuntu / modern systemd); only the
      non-socket DNS files are re-published read-only.

    The CraftCore repository tree, secrets, `CRAFTCORE_AGENT_STATE_ROOT`
    parent, and host `/root` are masked with `--tmpfs` (absent, not merely
    read-only); the whole filesystem is otherwise read-only
    (`--ro-bind / /`); only `writable_roots` (product root + private
    agent-state subtree), the platform-defined `SharedScientificBinds`
    (the fixed shared root, with its package subtree read-only)
    and a private per-run `/tmp` are writable (ADR SS13, SS31.4).
    """
    bwrap = locate_bwrap()
    if bwrap is None:
        raise ProductRunConfinementError(
            "bubblewrap ('bwrap') is not installed; Product Run cannot establish the "
            "accepted confinement boundary and fails closed (ADR SS12.3, SS20). "
            "Installing the 'bubblewrap' package is a one-time operator-approved "
            "precondition."
        )

    if codex_native_form is not None:
        # Chat Console ADR SS13: exact-grammar validation BEFORE anything is built.
        _validate_codex_native_command(command, codex_native_form, confinement.provider)
    if qwen_native_console:
        # Chat Console ADR Revision 5.0 SS5.3: exact-grammar validation BEFORE
        # anything is built, then the whole-tool permission axis (SS5.9).
        _validate_qwen_native_command(command, confinement)
        command = _apply_qwen_native_permission_axis(command)

    home = host_home or _host_home()

    argv: list[str] = [
        bwrap,
        "--unshare-user",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-cgroup",
        "--unshare-uts",
        "--cap-drop",
        "ALL",
        "--new-session",
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
    ]

    # Mask CraftCore-owned trees: source/runtime, secrets, config, and the
    # agent-state root *parent* (its assigned subtree is re-bound writable
    # below -- ADR SS15.5.4). `--tmpfs` over the repo root also hides
    # storage/ and .venv/ inside it.
    layout = _installation_layout()
    state_file = _resolve_optional(layout.state_file) if layout.state_file else None
    for tree in protected_craftcore_trees():
        if tree == state_file:
            argv += ["--ro-bind", "/dev/null", str(tree)]
        else:
            argv += ["--tmpfs", str(tree)]

    # Revision 4: host runtime control IPC (`/run`, `/var/run`) private;
    # CraftCore-owned systemd metadata masked (M2); host `/root` masked;
    # provider install subtree re-exposed read-only (M1).
    argv += _host_ipc_isolation_args()
    argv += _craftcore_systemd_metadata_mask_args()
    argv += _private_home_overlay_args(home)
    argv += _provider_installation_ro_binds(confinement.provider, home)

    # Re-expose exactly the writable roots on top of the masks: [0] the
    # product root, [1] the private agent-state subtree (ADR SS11, SS31.4).
    # For a legacy Workspace under <repo_root>/workspaces this cuts out that
    # single subdirectory as writable while the rest of the repo tree stays
    # masked by the --tmpfs above (ADR SS17.2).
    for writable in confinement.writable_roots:
        argv += ["--bind", str(writable), str(writable)]

    # SharedScientificBinds: the shared scientific
    # environment is writable for every Product Run, independent of role and
    # provider; its canonical `packages/` subtree is read-only. Not a
    # `writable_root`.
    argv += shared_scientific_binds()

    # Canonical Artifacts: readable, not modifiable (see the helper above).
    argv += _artifact_read_only_binds(confinement)

    # Narrow per-provider auth/config allowlist, re-applied read-only AFTER
    # the writable agent-state bind so the read-only child bind wins the
    # overlay ordering and cannot be replaced from inside (M3, ADR SS31.5).
    if not claude_native_console:
        argv += _provider_auth_overlay_binds(
            confinement.provider, home, confinement.agent_state_subtree
        )

    if claude_native_console:
        # Chat Console ADR SS12.5/SS23.1 (U1): validate the launch form
        # fail-closed, then publish the private, backend-assembled config
        # directory (no agent-controlled bind source or destination). The
        # per-provider overlays are NOT emitted at their agent-state
        # destinations for this form: they are re-targeted into that private
        # directory instead (`_claude_native_config_args`), so `bwrap` resolves
        # no pathname inside the agent-writable tree except the canonical
        # subtree bind itself.
        _validate_claude_native_command(command, confinement)
        argv += _claude_native_config_args(confinement, home, claude_native_trust_file)

    argv += ["--chdir", str(confinement.primary_root), "--"]
    argv += _apply_gemini_permission_axis(
        _apply_qwen_permission_axis(
            _apply_claude_permission_axis(
                _apply_codex_sandbox_axis(command, confinement.provider), confinement.provider
            ),
            confinement.provider,
        ),
        confinement.provider,
        confinement,
    )
    return argv


# ---------------------------------------------------------------------------
# Sanitized environment (ADR SS13.5, M3; Revision 4 SS31.4 private HOME/XDG)
# ---------------------------------------------------------------------------


# A -- safe generic process variables (copied through when present).
_SAFE_GENERIC_ENV: tuple[str, ...] = (
    "PATH",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "LC_CTYPE",
    "LC_COLLATE",
    "LC_MESSAGES",
    "LC_NUMERIC",
    "LC_TIME",
    "TERM",
    "TZ",
    "COLORTERM",
)

# B -- explicit per-provider authentication / configuration allowlist.
# Only the variables a given provider CLI genuinely needs; never a prefix
# wildcard. Provider auth remains an acknowledged residual read-exposure
# where technically required (ADR SS13.5 B).
_PROVIDER_AUTH_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "claude": (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CHAT_TIMEOUT_SECONDS",
    ),
    "codex": (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "CODEX_PATH",
        "CODEX_COMMAND",
        "CODEX_ACP_NODE_COMMAND",
        "CODEX_TIMEOUT_SECONDS",
        "INITIAL_AGENT_MODE",
        "NO_BROWSER",
    ),
    "gemini": (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GEMINI_CHAT_TIMEOUT_SECONDS",
    ),
    "qwen": (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "QWEN_CHAT_TIMEOUT_SECONDS",
    ),
    "mimo": (
        "MIMO_API_KEY",
        "MIMO_CHAT_TIMEOUT_SECONDS",
    ),
    "aider": (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
        "GEMINI_API_KEY",
        "AIDER_CHAT_TIMEOUT_SECONDS",
    ),
    # The interactive Runtime shell is a product-owned shell, not a
    # credentialed provider call: nothing beyond category A.
    "pty": (),
}

# Extra generic runtime values some CLIs need at build time.
_EXTRA_RUNTIME_ENV: tuple[str, ...] = (
    "PNPM_HOME",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "GIT_SSL_CAINFO",
)


def _sanitized_path(value: str) -> str:
    """Drop any PATH entry inside the CraftCore runtime tree, including its
    virtual environment, so the confined process never resolves a
    CraftCore-private executable (ADR SS13.5 A).
    """
    repo_root = craftcore_repo_root()
    kept: list[str] = []
    for entry in value.split(os.pathsep):
        if not entry:
            continue
        try:
            resolved = Path(entry).expanduser().resolve()
        except OSError:
            kept.append(entry)
            continue
        if is_path_inside_directory(resolved, repo_root):
            continue
        kept.append(entry)
    return os.pathsep.join(kept) or "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def build_sanitized_environment(
    provider: str,
    *,
    base_env: Mapping[str, str] | None = None,
    state_subtree: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Explicit, default-deny environment for a Product Run (ADR SS13.5).

    Never inherits the backend service environment wholesale. Platform /
    runtime credentials (DATABASE_URL, Telegram, master-key path,
    `$CREDENTIALS_DIRECTORY`, signing/encryption secrets, other providers'
    credentials, infrastructure secrets) are dropped by construction --
    they are simply never copied in, not blacklisted by name.

    Revision 4 (ADR SS31.4): when `state_subtree` is given, `HOME`,
    `XDG_CACHE_HOME` / `XDG_CONFIG_HOME` / `XDG_DATA_HOME` /
    `XDG_STATE_HOME`, `CODEX_HOME` (codex only) and the common package
    caches are redirected into that private, writable agent-state subtree
    -- never host `/root`, never the Product Workspace. Ordinary tools
    (git, npm, npx, venv, pip, compilers) then work without per-prompt
    cache flags.
    """
    source: Mapping[str, str] = base_env if base_env is not None else os.environ
    allowlist = set(_SAFE_GENERIC_ENV) | set(_EXTRA_RUNTIME_ENV)
    allowlist |= set(_PROVIDER_AUTH_ALLOWLIST.get(provider, ()))

    result: dict[str, str] = {}
    for key in allowlist:
        if key in source and source[key] != "":
            result[key] = source[key]

    if "PATH" in result:
        result["PATH"] = _sanitized_path(result["PATH"])
    else:
        result["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

    # Private per-run temporary directory (ADR SS13): inside the sandbox
    # /tmp is a fresh tmpfs.
    result["TMPDIR"] = "/tmp"

    if state_subtree is not None:
        home = str(Path(state_subtree))
        result["HOME"] = home
        result["XDG_CACHE_HOME"] = f"{home}/.cache"
        result["XDG_CONFIG_HOME"] = f"{home}/.config"
        result["XDG_DATA_HOME"] = f"{home}/.local/share"
        result["XDG_STATE_HOME"] = f"{home}/.local/state"
        result["npm_config_cache"] = f"{home}/.npm"
        result["PIP_CACHE_DIR"] = f"{home}/.cache/pip"
        result["PNPM_HOME"] = f"{home}/.local/share/pnpm"
        if provider == "codex":
            result["CODEX_HOME"] = f"{home}/.codex"
    else:
        # No private subtree (unit tests / non-confined callers): keep the
        # historical passthrough HOME behaviour.
        result.setdefault("HOME", source.get("HOME", "/root"))

    return result


# ---------------------------------------------------------------------------
# The single launch entry point (ADR SS12.5)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConfinedLaunch:
    argv: list[str]
    env: dict[str, str]
    cwd: str
    confinement: ProductRunConfinement | None = None
    passthrough: bool = field(default=False)


# Interactive Runtime PTY: which `provider_id` values are credentialed
# native provider CLIs that must run confined (ADR SS4, SS12.5). The
# non-agent diagnostic PTY validator is deliberately absent -- it is not a
# provider process and not bound to a product Workspace.
_RUNTIME_PROVIDER_KEYS: dict[str, str] = {
    "codex-cli": "codex",
    "claude-cli": "claude",
    "gemini-cli": "gemini",
    "mimo-auto": "mimo",
    "aider-cli": "aider",
    "qwen-cli": "qwen",
}


def runtime_confinement_provider(agent_id: str, provider_id: str) -> str | None:
    """The sanitized-environment provider key for an interactive Runtime
    launch, or None when this launch is not a confined provider process
    (e.g. the diagnostic PTY validator).
    """
    return _RUNTIME_PROVIDER_KEYS.get(provider_id)


QWEN_SYSTEM_IDENTITY_ENV = "QWEN_SYSTEM_IDENTITY_MD"


def _validated_qwen_system_identity_path(provider: str, path: str | os.PathLike[str]) -> str:
    """Fail closed unless the identity-file variable is for a Qwen launch and
    names an absolute path (a relative value would be resolved against the
    confined cwd, i.e. the agent-writable Workspace)."""
    if provider != "qwen":
        raise ProductRunConfinementError(
            "the stable instruction identity file is only valid for provider 'qwen'; Product Run fails closed."
        )
    text = os.fspath(path)
    if not text or not os.path.isabs(text) or "\x00" in text:
        raise ProductRunConfinementError(
            "the stable instruction identity file must be an absolute path; Product Run fails closed."
        )
    return text


def confine_provider_launch(
    command: Sequence[str],
    *,
    workspace_path: str | os.PathLike[str],
    provider: str,
    base_env: Mapping[str, str] | None = None,
    registered_roots: Sequence[str | os.PathLike[str]] | None = None,
    claude_native_console: bool = False,
    claude_native_trust_file: str | os.PathLike[str] | None = None,
    codex_native_form: str | None = None,
    qwen_native_console: bool = False,
    qwen_native_settings_path: str | os.PathLike[str] | None = None,
    qwen_system_identity_file: str | os.PathLike[str] | None = None,
) -> ConfinedLaunch:
    """Route one native provider process launch through the common
    boundary. Returns the wrapped argv + sanitized env + canonical cwd, or
    raises `ProductRunConfinementError` (fail-closed -- ADR SS12.5, SS20).

    Every CraftCore-managed native provider launch bound to a product
    Workspace MUST call this. A path that cannot is fail-closed for
    Product Runs; there is no unrestricted temporary fallback.
    """
    if _LAUNCH_OVERRIDE is not None:
        # Test seam: the native_console flag is forwarded only when set, so
        # every pre-existing override keeps its exact signature.
        native_kwargs = (
            {"claude_native_console": True, "claude_native_trust_file": claude_native_trust_file}
            if claude_native_console
            else {}
        )
        if codex_native_form is not None:
            native_kwargs["codex_native_form"] = codex_native_form
        if qwen_native_console:
            native_kwargs["qwen_native_console"] = True
            native_kwargs["qwen_native_settings_path"] = qwen_native_settings_path
        if qwen_system_identity_file is not None:
            native_kwargs["qwen_system_identity_file"] = qwen_system_identity_file
        return _LAUNCH_OVERRIDE(
            command,
            workspace_path=workspace_path,
            provider=provider,
            base_env=base_env,
            **native_kwargs,
        )

    host_home = _host_home(base_env)
    confinement = build_confinement_for_workspace(
        workspace_path, provider=provider, registered_roots=registered_roots
    )
    argv = build_confined_argv(
        command,
        confinement,
        host_home=host_home,
        claude_native_console=claude_native_console,
        claude_native_trust_file=Path(claude_native_trust_file) if claude_native_trust_file is not None else None,
        codex_native_form=codex_native_form,
        qwen_native_console=qwen_native_console,
    )
    env = build_sanitized_environment(
        provider, base_env=base_env, state_subtree=confinement.agent_state_subtree
    )
    if _is_claude_print_launch(command, provider):
        env[_CLAUDE_SANDBOX_ENV] = "1"
    if claude_native_console:
        # The one CraftCore-computed provider variable this launch form adds
        # (ADR SS23.1): the existing private `<HOME>/.claude`.
        env[_CLAUDE_NATIVE_CONFIG_DIR_ENV] = CLAUDE_NATIVE_SANDBOX_CONFIG_DIR
        # Claude refuses `bypassPermissions` for uid 0 unless told it runs in a
        # sandbox; the confined process is uid 0 only inside an unprivileged
        # user namespace with an empty capability set (same truthful marker as
        # the headless launch), set only on this confined launch environment.
        env[_CLAUDE_SANDBOX_ENV] = "1"
    if qwen_native_console:
        # R5 SS5.3: the one CraftCore-computed provider variable this launch
        # form adds -- ONLY for this form (never in the generic allowlist, so
        # the headless Qwen environment is unchanged). `QWEN_CODE_UNATTENDED_RETRY`
        # is never issued (R5 SS5.10).
        env[QWEN_NATIVE_SETTINGS_PATH_ENV] = _validated_qwen_native_settings_path(
            Path(qwen_native_settings_path) if qwen_native_settings_path is not None else None
        )
    if qwen_system_identity_file is not None:
        # Session-Scoped Stable Instruction Delivery ADR SS19.4: the one
        # CraftCore-computed variable the native-SIS Qwen launch adds -- the
        # absolute path of the ephemeral Stable Instruction Set file (outside
        # every agent-writable tree, readable through `--ro-bind / /`). Never in
        # the generic allowlist, so a legacy Qwen launch is unchanged.
        env[QWEN_SYSTEM_IDENTITY_ENV] = _validated_qwen_system_identity_path(provider, qwen_system_identity_file)
    return ConfinedLaunch(
        argv=argv,
        env=env,
        cwd=str(confinement.primary_root),
        confinement=confinement,
    )


# ---------------------------------------------------------------------------
# Codex --output-last-message file (re-review M4)
# ---------------------------------------------------------------------------

_CODEX_RUN_OUTPUT_DIRNAME = ".craftcore-run-output"


def codex_run_output_path(
    workspace_path: str | os.PathLike[str],
    *,
    registered_roots: Sequence[str | os.PathLike[str]] | None = None,
) -> Path:
    """Re-review M4: a `--output-last-message` file path for a confined
    Codex run that is visible *identically* to both the backend process
    and the confined Codex process.

    The private per-run `/tmp` is a sandbox-local tmpfs, so a host-`/tmp`
    path would have Codex write one file and the backend read a different,
    empty one. This returns a path under the run's **assigned private Codex
    agent-state subtree** (`writable_roots[1]`, `--bind`-mounted writable at
    the same absolute path inside the sandbox) -- never host `/tmp`, never
    the Product Workspace.

    The filename is collision-safe (`uuid4`), fully launcher-controlled (no
    user input, no traversal), the file is pre-created `0600` under a
    `0700` directory, and the caller unlinks it after reading (its existing
    cleanup on every exit path is unchanged).
    """
    confinement = build_confinement_for_workspace(
        workspace_path, provider="codex", registered_roots=registered_roots
    )
    out_dir = confinement.agent_state_subtree / _CODEX_RUN_OUTPUT_DIRNAME
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(out_dir, 0o700)
    except OSError as exc:
        raise ProductRunConfinementError(
            f"Codex run-output directory '{out_dir}' could not be prepared: {exc} "
            f"(ADR SS31.4 M4, SS20)."
        ) from exc
    path = out_dir / f"last-message-{uuid.uuid4().hex}.txt"
    try:
        path.touch(mode=0o600, exist_ok=False)
    except OSError as exc:  # pragma: no cover - uuid collision is not realistic
        raise ProductRunConfinementError(
            f"Codex run-output file '{path}' could not be created: {exc} "
            f"(ADR SS31.4 M4, SS20)."
        ) from exc
    return path
