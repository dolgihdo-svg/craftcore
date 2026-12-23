"""Live System panel metrics (docs/decisions/runtime-sessions-concurrency-
and-live-system-panel-foundation-phase1-adr.md SS11-SS12).

Phase A only: a stateless, read-only, current-value-only computation over
stdlib + `/proc` + cgroup v2 reads. No `psutil` (matches the prior,
already-accepted rejection in runtime-resource-safety-phase1-adr.md), no
history, no persistence -- every figure is computed at request time and
discarded, exactly as the ADR requires.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from datetime import UTC, datetime

from .models import (
    LiveSystemCpuMetrics,
    LiveSystemDiskMetrics,
    LiveSystemMetricsResponse,
    LiveSystemRamMetrics,
)

# ADR SS12: CraftCore usage is defined as exactly these four components --
# an architectural decision, not an Implementation choice. Excludes the
# Terminal Runtime PTY child processes, which already run as children
# inside ai-platform-backend.service's own cgroup and are therefore already
# included in that unit's aggregate figures (not double-counted).
CRAFTCORE_SYSTEMD_UNITS: tuple[str, ...] = (
    "ai-platform-backend.service",
    "ai-platform-frontend.service",
    "ai-platform-mcp-remote.service",
)
CRAFTCORE_POSTGRES_CONTAINER = "ai-platform-postgres"

CGROUP_SYSTEM_SLICE = "/sys/fs/cgroup/system.slice"
DEFAULT_CPU_SAMPLE_INTERVAL_SECONDS = 0.2
DOCKER_INSPECT_TIMEOUT_SECONDS = 2.0
DISK_PATH = "/"


def _unit_cgroup_path(unit: str) -> str:
    return f"{CGROUP_SYSTEM_SLICE}/{unit}"


def read_cgroup_memory_current(cgroup_path: str) -> int:
    with open(f"{cgroup_path}/memory.current", "r", encoding="utf-8") as handle:
        return int(handle.read().strip())


def parse_cpu_stat_usage_usec(text: str) -> int:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "usage_usec":
            return int(parts[1])
    raise ValueError("usage_usec not present in cpu.stat")


def read_cgroup_cpu_usage_usec(cgroup_path: str) -> int:
    with open(f"{cgroup_path}/cpu.stat", "r", encoding="utf-8") as handle:
        return parse_cpu_stat_usage_usec(handle.read())


def parse_proc_meminfo(text: str) -> tuple[int, int]:
    """Returns (used_bytes, total_bytes). `used` follows the same
    MemTotal - MemAvailable approximation common monitoring tools use --
    MemAvailable already accounts for reclaimable caches/buffers."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        key = parts[0].rstrip(":")
        if key in ("MemTotal", "MemAvailable"):
            values[key] = int(parts[1]) * 1024
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", 0)
    return max(0, total - available), total


def read_host_memory() -> tuple[int, int]:
    with open("/proc/meminfo", "r", encoding="utf-8") as handle:
        return parse_proc_meminfo(handle.read())


def parse_proc_stat_cpu_line(text: str) -> tuple[int, int]:
    """Returns (idle_ticks, total_ticks) from the aggregate 'cpu ' line."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            fields = [int(value) for value in line.split()[1:]]
            if len(fields) < 4:
                raise ValueError("cpu line malformed in /proc/stat")
            idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
            return idle, sum(fields)
    raise ValueError("cpu line not present in /proc/stat")


def read_host_cpu_ticks() -> tuple[int, int]:
    with open("/proc/stat", "r", encoding="utf-8") as handle:
        return parse_proc_stat_cpu_line(handle.read())


def read_host_disk() -> tuple[int, int]:
    usage = shutil.disk_usage(DISK_PATH)
    return usage.used, usage.total


async def resolve_docker_container_cgroup_path(container_name: str) -> str | None:
    """Stdlib-only mechanism (ADR SS12, SS17): shells out to `docker
    inspect` -- the same established pattern already used by
    docker_tool_execution.py -- to resolve the container's id, then reads
    its cgroup v2 directory directly. Returns None on any failure so the
    caller can degrade this one component safely.

    Implementation Review Must Fix 1: on timeout, the child process is not
    simply abandoned. This reuses docker_tool_execution.py's own established
    timeout-cleanup path -- kill() followed by a second, unbounded
    communicate() to reap the process and drain its pipes -- rather than
    inventing a new escalation mechanism.

    Implementation Review (closure) Must Fix 1: kill() itself can lose a
    race against the child exiting on its own right after the timeout --
    process.kill() then raises ProcessLookupError. That race is not a new
    failure mode requiring escalation; the child is already gone, which is
    exactly the outcome kill() was trying to produce, so it is caught and
    treated the same as a successful kill -- reap via communicate() still
    runs either way, and the component still degrades to unavailable.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "inspect",
            "--format",
            "{{.Id}}",
            container_name,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return None

    try:
        stdout_bytes, _stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=DOCKER_INSPECT_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.communicate()
        return None

    if process.returncode != 0:
        return None
    container_id = stdout_bytes.decode("utf-8", errors="replace").strip()
    if not container_id:
        return None
    path = f"{CGROUP_SYSTEM_SLICE}/docker-{container_id}.scope"
    if not os.path.isdir(path):
        return None
    return path


async def _craftcore_component_cgroup_paths() -> dict[str, str | None]:
    paths: dict[str, str | None] = {unit: _unit_cgroup_path(unit) for unit in CRAFTCORE_SYSTEMD_UNITS}
    paths[CRAFTCORE_POSTGRES_CONTAINER] = await resolve_docker_container_cgroup_path(
        CRAFTCORE_POSTGRES_CONTAINER
    )
    return paths


async def collect_live_system_metrics(
    *, cpu_sample_interval_seconds: float = DEFAULT_CPU_SAMPLE_INTERVAL_SECONDS
) -> LiveSystemMetricsResponse:
    """Computes the Live System panel's current-value metrics.

    Any CraftCore component whose cgroup figures cannot be read (unit not
    running, container not found, race during measurement) is dropped from
    the CraftCore RAM/CPU sums and reported in
    `craftcore_components_unavailable`, rather than failing the whole
    request -- required by the ADR's per-component degradation contract.
    """
    component_paths = await _craftcore_component_cgroup_paths()

    unavailable: list[str] = []
    usable_components: dict[str, str] = {}
    craftcore_ram_bytes = 0
    craftcore_cpu_t0: dict[str, int] = {}

    for name, path in component_paths.items():
        if path is None:
            unavailable.append(name)
            continue
        try:
            ram_bytes = read_cgroup_memory_current(path)
            cpu_usec = read_cgroup_cpu_usage_usec(path)
        except (OSError, ValueError):
            unavailable.append(name)
            continue
        usable_components[name] = path
        craftcore_ram_bytes += ram_bytes
        craftcore_cpu_t0[name] = cpu_usec

    host_idle_t0, host_total_t0 = read_host_cpu_ticks()
    monotonic_t0 = time.monotonic()
    await asyncio.sleep(cpu_sample_interval_seconds)
    host_idle_t1, host_total_t1 = read_host_cpu_ticks()
    monotonic_t1 = time.monotonic()

    craftcore_cpu_delta_usec = 0
    for name, path in usable_components.items():
        try:
            usage_t1 = read_cgroup_cpu_usage_usec(path)
        except (OSError, ValueError):
            unavailable.append(name)
            continue
        craftcore_cpu_delta_usec += max(0, usage_t1 - craftcore_cpu_t0[name])

    wall_delta_usec = max(1.0, (monotonic_t1 - monotonic_t0) * 1_000_000)
    cpu_count = max(1, os.cpu_count() or 1)
    craftcore_cpu_percent = min(100.0, (craftcore_cpu_delta_usec / wall_delta_usec / cpu_count) * 100)

    host_total_delta = host_total_t1 - host_total_t0
    host_idle_delta = host_idle_t1 - host_idle_t0
    host_cpu_percent = 0.0
    if host_total_delta > 0:
        host_cpu_percent = max(0.0, min(100.0, (1 - host_idle_delta / host_total_delta) * 100))

    host_ram_used, host_ram_total = read_host_memory()
    host_disk_used, host_disk_total = read_host_disk()

    return LiveSystemMetricsResponse(
        generated_at=datetime.now(UTC).isoformat(),
        ram=LiveSystemRamMetrics(
            craftcore_used_bytes=craftcore_ram_bytes,
            host_used_bytes=host_ram_used,
            host_total_bytes=host_ram_total,
        ),
        cpu=LiveSystemCpuMetrics(
            craftcore_usage_percent=round(craftcore_cpu_percent, 1),
            host_usage_percent=round(host_cpu_percent, 1),
        ),
        disk=LiveSystemDiskMetrics(
            host_used_bytes=host_disk_used,
            host_total_bytes=host_disk_total,
        ),
        craftcore_components_unavailable=sorted(set(unavailable)),
    )
