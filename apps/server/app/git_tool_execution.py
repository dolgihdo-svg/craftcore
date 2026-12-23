import asyncio
from datetime import datetime, timezone
from pathlib import PurePosixPath, Path
from typing import Literal

from .models import ToolExecutionResult
from .project_repository import (
    PLATFORM_GITIGNORE_ENTRIES,
    ProjectRepositoryError,
    ensure_platform_baseline,
    probe_repository_containment,
    sanitized_git_env,
)


GitReadAction = Literal["status", "log"]
# Project Build Source Foundation ADR SS6.5: the closed, forward-only set.
# `add`/`commit` are the only mutating actions; no push/pull/fetch/remote,
# branch, tag, reset, checkout, rebase or force operation exists here.
GitToolAction = Literal["status", "log", "add", "commit"]
GIT_MUTATING_ACTIONS: frozenset[str] = frozenset({"add", "commit"})

GIT_TOOL_COMMANDS: dict[GitReadAction, tuple[str, ...]] = {
    "status": ("git", "status", "--short"),
    "log": ("git", "log", "--oneline", "-n", "5"),
}

MAX_SCOPE_PATHS = 200
MAX_SCOPE_PATH_CHARS = 512
MAX_COMMIT_MESSAGE_CHARS = 2000
_PLATFORM_DIRS = frozenset(entry.rstrip("/") for entry in PLATFORM_GITIGNORE_ENTRIES) | {".git"}
_COMMIT_IDENTITY_NAME = "CraftCore"
_COMMIT_IDENTITY_EMAIL = "craftcore@localhost"


class GitScopeError(ValueError):
    """The declared add/commit scope is not an explicit, safe, Workspace-
    relative file list. Fail closed -- nothing is run."""


def validate_scope_paths(paths: object) -> tuple[str, ...]:
    """Explicit-scope contract for `add`/`commit` (Commit task scope is
    fail-closed): a non-empty list of Workspace-relative paths. Rejects
    absolute paths, `..`, option-like names, pathspec magic / globs, NUL or
    control characters, `.`/`-A`-style catch-alls and any path inside a
    platform-owned directory (`.artifacts/`, `.memory/`, `.mimocode/`,
    `.git/`)."""
    if not isinstance(paths, (list, tuple)) or not paths:
        raise GitScopeError("An explicit, non-empty list of Workspace-relative paths is required.")
    if len(paths) > MAX_SCOPE_PATHS:
        raise GitScopeError(f"At most {MAX_SCOPE_PATHS} paths are allowed.")
    normalized: list[str] = []
    for raw in paths:
        if not isinstance(raw, str) or not raw or len(raw) > MAX_SCOPE_PATH_CHARS:
            raise GitScopeError("Every path must be a non-empty string within the length limit.")
        if any(ord(char) < 32 or ord(char) == 127 for char in raw) or "\\" in raw:
            raise GitScopeError("Paths must not contain control characters or backslashes.")
        if raw.startswith(("/", "-", ":", "~")) or any(char in raw for char in "*?[]!"):
            raise GitScopeError(f"Path {raw!r} is absolute, option-like, or uses pathspec magic.")
        parts = PurePosixPath(raw).parts
        if not parts or any(part in ("", ".", "..") for part in parts) or raw.endswith("/"):
            raise GitScopeError(f"Path {raw!r} must be a normalized Workspace-relative file path.")
        if parts[0] in _PLATFORM_DIRS or parts[0].lower() == ".git":
            raise GitScopeError(f"Path {raw!r} is inside a platform-owned directory.")
        normalized.append(str(PurePosixPath(*parts)))
    return tuple(dict.fromkeys(normalized))


def validate_commit_message(message: object) -> str:
    if not isinstance(message, str) or not message.strip():
        raise GitScopeError("A non-empty commit message is required.")
    if len(message) > MAX_COMMIT_MESSAGE_CHARS or "\x00" in message:
        raise GitScopeError("The commit message is too long or contains a NUL character.")
    return message


def _mutating_argv(action: str, paths: tuple[str, ...], message: str | None) -> tuple[str, ...]:
    # `--literal-pathspecs`: a path is a path, never a glob/magic pathspec.
    # `core.hooksPath=/dev/null` + `--no-verify`: repository-controlled hooks
    # (agent-writable under `.git/hooks`) are never executed.
    base = ("git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null")
    if action == "add":
        return (*base, "add", "--", *paths)
    assert message is not None
    return (
        *base,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--no-verify",
        "--only",
        "-m",
        message,
        "--",
        *paths,
    )

DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_OUTPUT_LIMIT = 12_000


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def run_git_tool_action(
    *,
    action: GitToolAction,
    project_id: str,
    workspace_id: str,
    workspace_path: str,
    paths: list[str] | tuple[str, ...] | None = None,
    message: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    output_limit: int = DEFAULT_OUTPUT_LIMIT,
) -> ToolExecutionResult:
    started_at = utc_now_iso()
    workspace_cwd = str(Path(workspace_path))
    env: dict[str, str] | None = None
    if action in GIT_MUTATING_ACTIONS:
        # Mutating actions: the repository is always the trusted Workspace's
        # own Project repository. Scope is validated and containment proven
        # (ADR SS6.19) BEFORE any git process starts; nothing is ever
        # initialized or migrated here.
        try:
            scope = validate_scope_paths(paths)
            commit_message = validate_commit_message(message) if action == "commit" else None
            probe = await asyncio.to_thread(probe_repository_containment, workspace_cwd)
            # Platform baseline invariant: a governed add/commit can never run
            # while `.artifacts/`, `.memory/`, `.mimocode/` are unprotected.
            await asyncio.to_thread(ensure_platform_baseline, probe.workspace_root)
        except (GitScopeError, ProjectRepositoryError) as exc:
            return _refusal_result(
                action=action,
                project_id=project_id,
                workspace_id=workspace_id,
                started_at=started_at,
                text=f"git {action} refused: {exc}",
                output_limit=output_limit,
            )
        argv = _mutating_argv(action, scope, commit_message)
        env = sanitized_git_env()
        env.update(
            GIT_AUTHOR_NAME=_COMMIT_IDENTITY_NAME,
            GIT_AUTHOR_EMAIL=_COMMIT_IDENTITY_EMAIL,
            GIT_COMMITTER_NAME=_COMMIT_IDENTITY_NAME,
            GIT_COMMITTER_EMAIL=_COMMIT_IDENTITY_EMAIL,
        )
    else:
        argv = GIT_TOOL_COMMANDS[action]  # type: ignore[index]
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workspace_cwd,
            env=env,
        )
    except OSError as exc:
        stderr, stderr_truncated = _decode_and_truncate(
            f"Could not start git {action}: workspace path is not usable ({workspace_cwd}): {exc}".encode(),
            output_limit,
        )
        return ToolExecutionResult(
            tool_id="git",
            action=action,
            project_id=project_id,
            workspace_id=workspace_id,
            status="error",
            exit_code=None,
            stdout="",
            stderr=stderr,
            truncated=stderr_truncated,
            started_at=started_at,
            finished_at=utc_now_iso(),
        )

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        process.kill()
        stdout_bytes, stderr_bytes = await process.communicate()
        stdout, stdout_truncated = _decode_and_truncate(stdout_bytes, output_limit)
        stderr, stderr_truncated = _decode_and_truncate(stderr_bytes, output_limit)
        return ToolExecutionResult(
            tool_id="git",
            action=action,
            project_id=project_id,
            workspace_id=workspace_id,
            status="timeout",
            exit_code=None,
            stdout=stdout,
            stderr=stderr,
            truncated=stdout_truncated or stderr_truncated,
            started_at=started_at,
            finished_at=utc_now_iso(),
        )

    stdout, stdout_truncated = _decode_and_truncate(stdout_bytes, output_limit)
    stderr, stderr_truncated = _decode_and_truncate(stderr_bytes, output_limit)
    exit_code = process.returncode
    return ToolExecutionResult(
        tool_id="git",
        action=action,
        project_id=project_id,
        workspace_id=workspace_id,
        status="ok" if exit_code == 0 else "error",
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        truncated=stdout_truncated or stderr_truncated,
        started_at=started_at,
        finished_at=utc_now_iso(),
    )


def _refusal_result(
    *, action: str, project_id: str, workspace_id: str, started_at: str, text: str, output_limit: int
) -> ToolExecutionResult:
    stderr, truncated = _decode_and_truncate(text.encode(), output_limit)
    return ToolExecutionResult(
        tool_id="git",
        action=action,
        project_id=project_id,
        workspace_id=workspace_id,
        status="error",
        exit_code=None,
        stdout="",
        stderr=stderr,
        truncated=truncated,
        started_at=started_at,
        finished_at=utc_now_iso(),
    )


def _decode_and_truncate(value: bytes, limit: int) -> tuple[str, bool]:
    text = value.decode("utf-8", errors="replace")
    if len(text) <= limit:
        return text, False
    return text[:limit], True
