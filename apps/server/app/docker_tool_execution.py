import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from .models import ToolExecutionResult


DockerToolAction = Literal["containers", "images"]

DOCKER_TOOL_COMMANDS: dict[DockerToolAction, tuple[str, ...]] = {
    "containers": ("docker", "compose", "ps", "--format", "table"),
    "images": ("docker", "compose", "images", "--format", "table"),
}

DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_OUTPUT_LIMIT = 12_000
REPO_ROOT = Path(__file__).resolve().parents[3]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def run_docker_tool_action(
    *,
    action: DockerToolAction,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    output_limit: int = DEFAULT_OUTPUT_LIMIT,
    repo_root: Path = REPO_ROOT,
) -> ToolExecutionResult:
    argv = DOCKER_TOOL_COMMANDS[action]
    started_at = utc_now_iso()
    cwd = str(repo_root)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
        )
    except OSError as exc:
        stderr, stderr_truncated = _decode_and_truncate(
            f"Could not start docker {action}: platform compose context is not usable ({cwd}): {exc}".encode(),
            output_limit,
        )
        return _result(
            action=action,
            status="error",
            exit_code=None,
            stdout="",
            stderr=stderr,
            truncated=stderr_truncated,
            started_at=started_at,
        )

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        process.kill()
        stdout_bytes, stderr_bytes = await process.communicate()
        stdout, stdout_truncated = _decode_and_truncate(stdout_bytes, output_limit)
        stderr, stderr_truncated = _decode_and_truncate(stderr_bytes, output_limit)
        return _result(
            action=action,
            status="timeout",
            exit_code=None,
            stdout=stdout,
            stderr=stderr,
            truncated=stdout_truncated or stderr_truncated,
            started_at=started_at,
        )

    stdout, stdout_truncated = _decode_and_truncate(stdout_bytes, output_limit)
    stderr, stderr_truncated = _decode_and_truncate(stderr_bytes, output_limit)
    exit_code = process.returncode
    return _result(
        action=action,
        status="ok" if exit_code == 0 else "error",
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        truncated=stdout_truncated or stderr_truncated,
        started_at=started_at,
    )


def _result(
    *,
    action: DockerToolAction,
    status: Literal["ok", "error", "timeout"],
    exit_code: int | None,
    stdout: str,
    stderr: str,
    truncated: bool,
    started_at: str,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id="docker",
        action=action,
        project_id="",
        workspace_id="",
        status=status,
        exit_code=exit_code,
        stdout=stdout,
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
