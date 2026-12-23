import asyncio
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone

from .agent_registry import AgentMetadata
from .models import AgentDiscoveryResponse


DISCOVERY_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class VersionCommandResult:
    returncode: int
    stdout: str
    stderr: str


async def discover_agent_runtime(agent: AgentMetadata) -> AgentDiscoveryResponse:
    checked_at = datetime.now(timezone.utc).isoformat()
    if not agent.discovery_supported or not agent.executable:
        return AgentDiscoveryResponse(
            agent_id=agent.id,
            status="not_configured",
            installed=False,
            discovery_supported=False,
            checked_at=checked_at,
            message="Discovery command is not configured.",
        )

    executable_path = shutil.which(agent.executable)
    if executable_path is None:
        return AgentDiscoveryResponse(
            agent_id=agent.id,
            status="not_installed",
            installed=False,
            discovery_supported=True,
            checked_at=checked_at,
            message=f"Executable not found: {agent.executable}",
        )

    if not agent.version_args:
        return AgentDiscoveryResponse(
            agent_id=agent.id,
            status="installed",
            installed=True,
            discovery_supported=True,
            executable=executable_path,
            checked_at=checked_at,
            message="Executable found.",
        )

    try:
        version_result = await _run_version_command(executable_path, agent.version_args)
    except TimeoutError as exc:
        return AgentDiscoveryResponse(
            agent_id=agent.id,
            status="timeout",
            installed=True,
            discovery_supported=True,
            executable=executable_path,
            checked_at=checked_at,
            message="Version check timed out.",
            error=str(exc),
        )
    except OSError as exc:
        return AgentDiscoveryResponse(
            agent_id=agent.id,
            status="error",
            installed=True,
            discovery_supported=True,
            executable=executable_path,
            checked_at=checked_at,
            message="Version check failed.",
            error=str(exc),
        )

    version = _extract_version(version_result.stdout, version_result.stderr)
    if version_result.returncode != 0:
        return AgentDiscoveryResponse(
            agent_id=agent.id,
            status="error",
            installed=True,
            discovery_supported=True,
            executable=executable_path,
            version=version,
            checked_at=checked_at,
            message=f"Version check exited with {version_result.returncode}.",
            error=version_result.stderr or version_result.stdout or f"exit code {version_result.returncode}",
        )

    return AgentDiscoveryResponse(
        agent_id=agent.id,
        status="installed",
        installed=True,
        discovery_supported=True,
        executable=executable_path,
        version=version,
        checked_at=checked_at,
        message="Executable found.",
    )


async def _run_version_command(executable_path: str, version_args: tuple[str, ...]) -> VersionCommandResult:
    process = await asyncio.create_subprocess_exec(
        executable_path,
        *version_args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=DISCOVERY_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.wait()
        raise TimeoutError(f"Version check timed out after {DISCOVERY_TIMEOUT_SECONDS} seconds.") from exc

    return VersionCommandResult(
        returncode=process.returncode or 0,
        stdout=stdout_bytes.decode(errors="replace").strip(),
        stderr=stderr_bytes.decode(errors="replace").strip(),
    )


def _extract_version(stdout: str, stderr: str) -> str | None:
    output = stdout.strip() or stderr.strip()
    if not output:
        return None
    return output.splitlines()[0].strip()
