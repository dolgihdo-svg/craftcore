import asyncio
import re
import shutil
from dataclasses import dataclass

MIMO_AUTH_CHECK_TIMEOUT_SECONDS = 5
MIMO_EXECUTABLE = "mimo"

_CREDENTIAL_COUNT_PATTERN = re.compile(r"(\d+)\s+credentials?", re.IGNORECASE)
_ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


@dataclass(frozen=True)
class MimoProvidersListResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class MimoAuthenticationResult:
    authenticated: bool
    credential_count: int | None
    status: str
    message: str
    error: str | None = None


async def check_mimo_authentication(
    timeout_seconds: float = MIMO_AUTH_CHECK_TIMEOUT_SECONDS,
) -> MimoAuthenticationResult:
    """Safely checks Mimo credential configuration via `mimo providers list`.

    Read-only: never launches an agent task and never spends quota. Never
    raises outward: a missing binary, a timeout, a non-zero exit, or output
    that cannot be parsed all produce a structured "not authenticated"
    result instead of an exception.
    """
    executable_path = shutil.which(MIMO_EXECUTABLE)
    if executable_path is None:
        return MimoAuthenticationResult(
            authenticated=False,
            credential_count=None,
            status="not_installed",
            message=f"Executable not found: {MIMO_EXECUTABLE}",
        )

    try:
        result = await _run_providers_list(executable_path, timeout_seconds)
    except TimeoutError as exc:
        return MimoAuthenticationResult(
            authenticated=False,
            credential_count=None,
            status="timeout",
            message=f"mimo providers list timed out after {timeout_seconds} seconds.",
            error=str(exc),
        )
    except OSError as exc:
        return MimoAuthenticationResult(
            authenticated=False,
            credential_count=None,
            status="error",
            message=f"Failed to run {MIMO_EXECUTABLE} providers list.",
            error=str(exc),
        )

    if result.returncode != 0:
        return MimoAuthenticationResult(
            authenticated=False,
            credential_count=None,
            status="error",
            message=f"mimo providers list exited with {result.returncode}.",
            error=result.stderr or result.stdout or None,
        )

    credential_count = _parse_credential_count(result.stdout)
    if credential_count is None:
        credential_count = _parse_credential_count(result.stderr)

    if credential_count is None:
        return MimoAuthenticationResult(
            authenticated=False,
            credential_count=None,
            status="unknown",
            message="Could not determine credential count from mimo output.",
        )

    return MimoAuthenticationResult(
        authenticated=credential_count > 0,
        credential_count=credential_count,
        status="checked",
        message=(
            f"{credential_count} credential(s) configured." if credential_count else "No credentials configured."
        ),
    )


async def _run_providers_list(executable_path: str, timeout_seconds: float) -> MimoProvidersListResult:
    process = await asyncio.create_subprocess_exec(
        executable_path,
        "providers",
        "list",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.wait()
        raise TimeoutError(f"mimo providers list timed out after {timeout_seconds} seconds.") from exc

    return MimoProvidersListResult(
        returncode=process.returncode or 0,
        stdout=stdout_bytes.decode(errors="replace").strip(),
        stderr=stderr_bytes.decode(errors="replace").strip(),
    )


def _parse_credential_count(text: str) -> int | None:
    match = _CREDENTIAL_COUNT_PATTERN.search(_strip_ansi(text))
    if match is None:
        return None
    return int(match.group(1))


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_PATTERN.sub("", text)
