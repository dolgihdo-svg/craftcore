"""Project Repository foundation (docs/decisions/project-build-source-foundation-adr.md).

A standard CraftCore Project's repository root is its `Workspace.path`
(ADR SS6.2): `.git/` lives directly under it, never in a nested directory.
This module is the one narrow, server-owned place that

* bootstraps that repository (`git init --initial-branch=main`, baseline
  `.gitignore`, no automatic commit -- the explicit task bootstrap rule, not
  a claimed foundation-ADR decision; see the Project-local ADR lifecycle ADR
  SS7);
* proves Repository Ownership/Containment (ADR SS6.19) using git itself,
  never `git status` or "`.git` exists";
* resolves a Project repository from trusted `project_id`/`workspace_id`
  state only -- no caller ever supplies a repository path.

Every git call runs with a server-built environment (`sanitized_git_env`):
`GIT_DIR`, `GIT_WORK_TREE`, `GIT_OBJECT_DIRECTORY`,
`GIT_ALTERNATE_OBJECT_DIRECTORIES` and every other inherited `GIT_*`
variable are never passed through (ADR SS6.19 point 4).
"""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .path_safety import is_path_inside_directory

BOOTSTRAP_BRANCH = "main"
GIT_PROBE_TIMEOUT_SECONDS = 15.0

# Platform-owned top-level directories that must never become tracked
# Project source (ADR SS6.3 "Пути, которые никогда не должны стать tracked
# source"). Deliberately minimal: no universal language/build ignore list.
PLATFORM_GITIGNORE_ENTRIES: tuple[str, ...] = (".artifacts/", ".memory/", ".mimocode/")
GITIGNORE_HEADER = "# CraftCore platform-owned entries (do not remove)"


class ProjectRepositoryError(Exception):
    """A Project repository could not be bootstrapped, adopted or proven
    contained. Always fail closed; `code` is a stable machine-readable
    discriminator."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ProjectRepositoryUnavailableError(ProjectRepositoryError):
    """The Workspace has no valid Project repository (historical non-Git
    Workspace, or one that failed the containment contract). Never
    silently initialized or migrated by a Git-dependent operation."""


@dataclass(frozen=True)
class RepositoryProbe:
    """Canonical result of a passed containment probe."""

    workspace_root: Path
    git_dir: Path
    common_dir: Path


def sanitized_git_env() -> dict[str, str]:
    """Server-built git environment: inherits nothing named `GIT_*`."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _run_git(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd is not None else None,
            env=sanitized_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProjectRepositoryError("git_unavailable", f"git could not be run: {type(exc).__name__}") from None


def _canonical(path: str | Path) -> Path:
    return Path(path).resolve(strict=True)


def probe_repository_containment(workspace_path: str | Path) -> RepositoryProbe:
    """ADR SS6.19 containment probe. All four conditions must hold at once:

    1. `--show-toplevel` equals the canonical `Workspace.path` (not a
       descendant, not an ancestor -- rejects a linked worktree / a
       Workspace that merely sits inside someone else's repository);
    2. `--git-dir` is inside the Workspace (rejects an external gitdir);
    3. `--git-common-dir` is inside the Workspace (rejects a linked
       worktree's external common-dir);
    4. no object-storage alternates (the file, when present, must be
       empty) and no `GIT_*` environment is ever inherited.

    Fresh on every call, never cached (ADR SS6.20). Raises
    `ProjectRepositoryUnavailableError` on any failure.
    """
    try:
        root = _canonical(workspace_path)
    except (OSError, RuntimeError):
        raise ProjectRepositoryUnavailableError(
            "workspace_unavailable", "The Workspace directory does not exist."
        ) from None
    if not root.is_dir():
        raise ProjectRepositoryUnavailableError("workspace_unavailable", "The Workspace path is not a directory.")

    def rev_parse(flag: str) -> Path:
        completed = _run_git(["rev-parse", "--path-format=absolute", flag], cwd=root)
        if completed.returncode != 0:
            raise ProjectRepositoryUnavailableError(
                "repository_not_found", "The Workspace is not a Project Git repository."
            )
        value = completed.stdout.decode("utf-8", errors="replace").strip()
        if not value:
            raise ProjectRepositoryUnavailableError("repository_not_found", "Git reported no repository location.")
        try:
            return _canonical(value)
        except (OSError, RuntimeError):
            raise ProjectRepositoryUnavailableError(
                "containment_violation", "Repository metadata does not resolve to an existing path."
            ) from None

    toplevel = rev_parse("--show-toplevel")
    if toplevel != root:
        raise ProjectRepositoryUnavailableError(
            "containment_violation", "The repository root is not exactly the Workspace path."
        )
    git_dir = rev_parse("--git-dir")
    if not is_path_inside_directory(git_dir, root):
        raise ProjectRepositoryUnavailableError(
            "containment_violation", "The repository git-dir is outside the Workspace."
        )
    common_dir = rev_parse("--git-common-dir")
    if not is_path_inside_directory(common_dir, root):
        raise ProjectRepositoryUnavailableError(
            "containment_violation", "The repository common-dir is outside the Workspace."
        )
    alternates = common_dir / "objects" / "info" / "alternates"
    try:
        if alternates.is_symlink() or (alternates.exists() and alternates.read_bytes().strip()):
            raise ProjectRepositoryUnavailableError(
                "containment_violation", "The repository object storage uses alternates."
            )
    except OSError:
        raise ProjectRepositoryUnavailableError(
            "containment_violation", "The repository alternates file could not be inspected."
        ) from None
    return RepositoryProbe(workspace_root=root, git_dir=git_dir, common_dir=common_dir)


def merge_baseline_gitignore(workspace_root: Path) -> None:
    """Deterministic, non-destructive merge: platform entries missing from an
    existing `.gitignore` are appended in a fixed order; every existing line
    is preserved byte for byte. Raises if the target is not a regular file."""
    target = workspace_root / ".gitignore"
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ProjectRepositoryError("gitignore_unsafe", "`.gitignore` is not a regular file.")
    existing = target.read_text(encoding="utf-8") if target.exists() else ""
    present = {line.strip() for line in existing.splitlines()}
    missing = [entry for entry in PLATFORM_GITIGNORE_ENTRIES if entry not in present]
    if not missing and target.exists():
        return
    prefix = existing
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    addition = ""
    if missing:
        if GITIGNORE_HEADER not in present:
            addition += f"{GITIGNORE_HEADER}\n"
        addition += "".join(f"{entry}\n" for entry in missing)
    target.write_text(prefix + addition, encoding="utf-8")


def ensure_platform_baseline(workspace_root: Path) -> None:
    """Platform-owned baseline invariant (ADR SS6.3, "platform-owned записи не
    удаляемы агентом"): merge the missing platform entries into `.gitignore`
    (never replacing or reordering anything else), then PROVE with git that
    every platform directory is actually ignored -- a later user line that
    negates an entry (e.g. `!.artifacts/`) leaves it unprotected, which fails
    closed instead of being rewritten. Call only for a repository that already
    passed the containment probe."""
    merge_baseline_gitignore(workspace_root)
    for entry in PLATFORM_GITIGNORE_ENTRIES:
        completed = _run_git(["check-ignore", "-q", "--no-index", entry], cwd=workspace_root)
        if completed.returncode != 0:
            raise ProjectRepositoryError(
                "baseline_not_effective", f"The platform-owned entry {entry!r} is not effectively ignored."
            )


def bootstrap_project_repository(workspace_path: str | Path) -> RepositoryProbe:
    """Make the EXISTING directory `workspace_path` a Project repository
    (ADR SS6.3). The directory is never created here: an auto Workspace is
    created by `auto_workspace_root_for()`, and a Custom workspace path must
    already exist (Isolation Hardening ADR Revision 3 SS5.4a).

    * no `.git`: `git init --initial-branch=main --template=` (no
      templates/hooks), then the baseline `.gitignore`;
    * an existing `.git`: never re-initialized, history untouched, adopted
      only after the containment probe passes -- and only THEN is the
      platform baseline merged (an untrusted repository is never mutated);
    * always finished by a fresh containment probe -- even for a brand-new
      directory (ADR SS6.3);
    * no commit is ever created.

    The caller has already run the existing path-safety checks. Raises
    `ProjectRepositoryError` (fail closed) on any failure.
    """
    try:
        canonical_root = _canonical(workspace_path)
    except (OSError, RuntimeError):
        raise ProjectRepositoryError("workspace_unavailable", "The Workspace directory does not exist.") from None
    if not canonical_root.is_dir():
        raise ProjectRepositoryError("workspace_unavailable", "The Workspace path is not a directory.")
    if (canonical_root / ".git").exists() or (canonical_root / ".git").is_symlink():
        probe = probe_repository_containment(canonical_root)
        ensure_platform_baseline(canonical_root)
        return probe
    completed = _run_git(
        ["init", f"--initial-branch={BOOTSTRAP_BRANCH}", "--template=", "--quiet", str(canonical_root)]
    )
    if completed.returncode != 0:
        raise ProjectRepositoryError("git_init_failed", "`git init` failed for the Workspace.")
    probe = probe_repository_containment(canonical_root)
    ensure_platform_baseline(canonical_root)
    return probe


def require_project_repository(workspace_path: str | Path) -> RepositoryProbe:
    """Containment proof for a Git-dependent operation on an existing
    Workspace. Never initializes or migrates anything."""
    return probe_repository_containment(workspace_path)
