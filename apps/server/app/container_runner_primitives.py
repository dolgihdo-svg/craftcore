"""Shared container-execution primitives of the isolated Build / Instrument Tool runners.

Public Distribution ADR §5.7.1 seam S-1(c): the general, agent-facing Instrument
Tools `msi` and `apk` (`isolated_tool_runner.py`, `msi_tool_execution.py`,
`apk_tool_execution.py`) used to import these from `build_executor_runner.py`,
which also carries the operator Build Job pipeline whose only target is the
private Device Agent. The primitives are moved here UNCHANGED, so the public
Tools no longer depend on the operator Build Job modules; `build_executor_runner`
imports every name back, so its own namespace (and every
`patch.object(runner, ...)` of it) is unchanged.

Nothing here knows a Build Job, a Device Agent or a managed machine: the pinned
Build Environment identity, the runner resource limits, the resource
preflight, the ONE shared isolated `docker run` argv assembly point
(`_isolated_docker_run_argv`) and the two Runner-owned container cleanup
helpers. The module name deliberately contains `runner`: the two helpers below
are the only process-creation sites, and
`tests/test_product_run_launch_boundary_regression.py` scans every
`*runner*.py` module and holds one reviewed ALLOWLIST entry per spawn site.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping, Sequence

from .installation_config import toolchain_image
from .system_metrics import read_host_disk, read_host_memory

# The platform source tree root (this file is `<root>/apps/server/app/...`).
REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# Build Environment identity (§6.4/§6.8) -- server-owned, pinned by digest.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BuildEnvironment:
    """One server-owned, pinned-by-digest Build Environment identity
    (§6.4). `image_reference` is a human-readable `repository[:tag]` used
    only for logging/`docker run`'s image argument shape -- the digest,
    never the tag, is what actually pins which image bytes run
    (`docker run <image_reference>@<environment_digest>`), so a mutable
    tag being repointed later cannot silently change what executes."""

    environment_id: str
    environment_digest: str
    image_reference: str
    # `"<uid>:<gid>"` of the unprivileged identity the image is designed to
    # run as (§6.10.4 lesson 2). When set, the Runner starts the container
    # with `--user` and chowns the step's output directory to it BEFORE
    # starting (never as a reactive fix after a permission failure). `None`
    # keeps the image's own default user (the Phase 3 `golang` Environment).
    container_user: str | None = None

    def __post_init__(self) -> None:
        if self.container_user is not None:
            uid, _, gid = self.container_user.partition(":")
            if not (uid.isdecimal() and gid.isdecimal()) or int(uid) < 1000 or int(gid) < 1000:
                raise ValueError("container_user must be '<uid>:<gid>' with both ids unprivileged (>= 1000).")


# Phase 4 (§6.4/§6.10.4, `craftcore_wine_wix`): the CraftCore-OWNED image built
# from `apps/server/build_environments/craftcore_wine_wix/Dockerfile` (Wine
# 11.0.0.0~trixie-1 + Windows .NET SDK 10.0.401 + WiX 4.0.6 on a
# digest-pinned Debian trixie-slim base), prepared on the host beforehand
# with `docker build` (Build Environment bootstrap, §6.18 -- the ONLY step
# that touches the network; every Job that runs it is `--network none`). It
# is NOT the Phase 0b third-party `jkroepke/wixtoolset` image. `image_reference`
# is a local tag; the digest (the image's content-addressed id on this host)
# is what `docker run <ref>@<digest>` actually resolves, so retagging cannot
# change what executes. A rebuild is not bit-identical, so it yields a new
# digest that must be deliberately re-pinned here (see the Dockerfile's
# README.md). The uid:gid must equal the Dockerfile's BUILDER_UID/BUILDER_GID.
CRAFTCORE_WINE_WIX_ENVIRONMENT = BuildEnvironment(
    environment_id="craftcore-build-wine-wix:4.0.6-r1",
    environment_digest="sha256:793e0227947923015ece6987285cc8feb0a502c7fa39cb4b77eec918f1136b2e",
    image_reference="craftcore-build-wine-wix:4.0.6-r1",
    container_user="10001:10001",
)


def installed_build_environment(environment: BuildEnvironment) -> BuildEnvironment:
    """S-8: Wine/WiX Build and MSI Tool share the installation identity.
    Other private Build environments and all isolation policy stay unchanged.
    """
    if environment.environment_id != CRAFTCORE_WINE_WIX_ENVIRONMENT.environment_id:
        return environment
    reference, digest = toolchain_image(
        "msi", fallback_reference=environment.image_reference,
        fallback_digest=environment.environment_digest,
    )
    return replace(environment, image_reference=reference, environment_digest=digest)


@dataclass(frozen=True)
class BuildExecutorRunnerConfig:
    cpu_limit: str = "1.0"
    memory_limit: str = "1g"
    pids_limit: int = 256
    step_timeout_seconds: float = 15 * 60.0
    output_dir_max_bytes: int = 512 * 1024 * 1024
    output_poll_interval_seconds: float = 2.0
    cancellation_poll_interval_seconds: float = 1.0
    log_capture_budget_bytes: int = 256 * 1024
    min_free_disk_bytes: int = 2 * 1024 * 1024 * 1024
    min_available_ram_bytes: int = 256 * 1024 * 1024
    docker_kill_timeout_seconds: float = 15.0
    docker_spawn_timeout_seconds: float = 10.0
    # §6.5 source snapshot materialization bounds (Phase 3): a wall-clock
    # limit and a hard cap on the archive streamed out of `git archive`.
    source_snapshot_timeout_seconds: float = 60.0
    source_snapshot_max_bytes: int = 64 * 1024 * 1024
    # Phase 4 (§6.10.5) input bounds: a prior step's output file re-verified
    # and copied into the next step's input, and a single file read out of the
    # source commit (`Product.wxs`, `buildinfo.go`).
    step_input_file_max_bytes: int = 64 * 1024 * 1024
    source_file_input_max_bytes: int = 1024 * 1024
    # Phase 5 (§6.12) static-validation bounds: one `msitools` invocation's
    # wall-clock limit and the most stdout the Runner will keep from it.
    static_validation_command_timeout_seconds: float = 30.0
    static_validation_output_max_bytes: int = 1024 * 1024


DEFAULT_RUNNER_CONFIG = BuildExecutorRunnerConfig()


# ---------------------------------------------------------------------------
# Resource preflight (§6.17: "preflight free-space/RAM check перед
# стартом каждого Build Job"). Reuses `system_metrics.py`'s existing
# stdlib-only (`shutil.disk_usage`/`/proc/meminfo`) primitives -- the same
# "no psutil" posture already accepted for this codebase -- rather than
# introducing a second resource-measurement mechanism.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResourcePreflightResult:
    ok: bool
    reason: str | None = None


def check_resource_preflight(config: BuildExecutorRunnerConfig) -> ResourcePreflightResult:
    used_disk, total_disk = read_host_disk()
    free_disk = total_disk - used_disk
    if free_disk < config.min_free_disk_bytes:
        return ResourcePreflightResult(
            ok=False,
            reason=f"free disk {free_disk} bytes below required minimum {config.min_free_disk_bytes} bytes",
        )
    used_ram, total_ram = read_host_memory()
    available_ram = total_ram - used_ram
    if available_ram < config.min_available_ram_bytes:
        return ResourcePreflightResult(
            ok=False,
            reason=(
                f"available RAM {available_ram} bytes below required minimum "
                f"{config.min_available_ram_bytes} bytes"
            ),
        )
    return ResourcePreflightResult(ok=True)


class NetworkModeNotEnabledError(ValueError):
    """The Tool Runtime Spec asked for a container network mode this
    assembler does not implement (Agent-Driven Project Build Execution ADR
    §6.7). Only `none` exists today; `egress` is blocked until its isolation
    mechanism and isolation review exist (§6.16)."""


def _isolated_docker_run_argv(
    *,
    container_name: str,
    image_ref: str,
    network_mode: str,
    cpu_limit: str,
    memory_limit: str,
    pids_limit: int,
    container_user: str | None,
    mounts: Sequence[str],
    workdir: str,
    container_env: Mapping[str, str],
    command: Sequence[str],
    memory_swap: str | None = None,
    read_only_rootfs: bool = False,
    tmpfs: Sequence[str] = (),
    remove_on_exit: bool = True,
) -> tuple[str, ...]:
    """The ONE shared assembly point of every isolated-container `docker run`
    argv -- Build Steps (`build_docker_run_argv()` below, always `none`) and
    the Instrument Tool runner (Agent-Driven Project Build Execution ADR §6.6:
    "функция запуска принимает сетевой режим как значение из Spec; Build Job
    вызывает её только с `none`"). Pure function; every forbidden capability
    (`--privileged`, the Docker socket, devices, capability grants) is
    structurally absent from its body. The network mode is a value taken from
    server-owned configuration and validated here: anything but `none` is
    refused, because no egress mechanism is implemented.

    The four trailing keyword parameters are additive Tool Runtime Spec fields
    (ADR Revision 6 §6.6, "Расширения Isolated Tool Runner для `apk`"); their
    defaults reproduce the pre-existing argv exactly, so Build and `msi` see no
    change. `memory_swap` (equal to `memory_limit` disables container swap),
    `read_only_rootfs` (`--read-only`) and `tmpfs` (each value a complete
    `--tmpfs` spec such as `/tmp:rw,size=512m`) only tighten the container.
    `remove_on_exit=False` omits `--rm` so the owner can inspect the exited
    container (Docker's `OOMKilled` flag) before its own confirmed
    `docker rm -f`."""
    if network_mode != "none":
        raise NetworkModeNotEnabledError(
            f"network mode {network_mode!r} is not enabled; only 'none' is implemented (ADR §6.7/§6.16)."
        )
    argv: list[str] = ["docker", "run"]
    if remove_on_exit:
        argv.append("--rm")
    argv += [
        "--pull",
        "never",  # §6.18: the Environment image is bootstrapped beforehand, never fetched by a Job.
        "--name",
        container_name,
        "--network",
        network_mode,
        "--cpus",
        cpu_limit,
        "--memory",
        memory_limit,
    ]
    if memory_swap is not None:
        argv += ["--memory-swap", memory_swap]
    argv += [
        "--pids-limit",
        str(pids_limit),
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
    ]
    if read_only_rootfs:
        argv.append("--read-only")
    for tmpfs_spec in tmpfs:
        argv += ["--tmpfs", tmpfs_spec]
    if container_user is not None:
        argv += ["--user", container_user]  # §6.10.4: unprivileged identity, server-owned per Environment
    for mount in mounts:
        argv += ["-v", mount]
    argv += ["--workdir", workdir]
    for key in sorted(container_env):
        argv += ["-e", f"{key}={container_env[key]}"]
    argv.append(image_ref)
    argv.extend(command)
    return tuple(argv)


async def _force_remove_container(name: str, *, timeout_seconds: float) -> bool:
    """Idempotent, best-effort `docker rm -f`. Returns True if the
    container is confirmed gone (removed by this call, or already absent
    -- Docker's own `--rm` may already have removed it), False only if
    removal itself could not be confirmed (a genuine cleanup failure,
    §6.16)."""
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            name,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return False
    try:
        _, stderr_bytes = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return False
    if process.returncode == 0:
        return True
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    return "No such container" in stderr_text


async def _docker_kill(name: str, *, timeout_seconds: float) -> None:
    """Best-effort `docker kill` -- killing the wrapping `docker run` CLI
    subprocess alone does not reliably stop the container itself, so
    cancellation/timeout/output-bound-exceeded always explicitly kill the
    container by its deterministic name, never rely only on signalling the
    local subprocess."""
    try:
        process = await asyncio.create_subprocess_exec(
            "docker",
            "kill",
            name,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(process.wait(), timeout=timeout_seconds)
    except (OSError, asyncio.TimeoutError):
        return
