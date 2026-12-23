"""Settings -> Platform Control: the operator's Stop / Restart of the CraftCore
backend through its existing systemd lifecycle.

This is a thin trigger, not a lifecycle subsystem. It adds no state, no
recovery mode and no authorization of its own (the existing model applies):
the normal systemd rules and the existing startup reconciliation stay the
source of truth.

The backend cannot reliably stop or restart itself from inside a request: a
child it spawned dies with its cgroup (`KillMode=control-group`). The
operation is therefore handed to systemd as a transient timer+service
(`systemd-run --on-active`), which lives outside the backend's cgroup, runs
after a short delay (about 2 s: `--on-active` with a narrowed `AccuracySec`, not an
exact guarantee) so the 202 response is normally flushed first, and then performs
`systemctl stop|restart ai-platform-backend.service`.
`ai-platform-mcp-remote.service` (`Requires=` the backend) follows by systemd's
own dependency rules; the frontend (`Wants=` only) is left running. There is
deliberately no Start action: a stopped backend cannot serve one.

The action is a strict allowlist and the argv is fully server-built from
validated installation configuration -- nothing from the request selects a unit.
Unconfigured private installations retain the original backend and timer names.
Explicit installations use their S-9 unit prefix and refuse the private prefix.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from .command_executor import SYSTEM_PATH, CommandExecutor, SubprocessCommandExecutor
from .installation_config import InstallationConfigurationError, installation_layout

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/system", tags=["system"])

BACKEND_UNIT = "ai-platform-backend.service"
# Fixed transient unit name: systemd refuses a second `systemd-run --unit` while
# the first still exists, which is the single-flight guard across processes.
LIFECYCLE_UNIT = "craftcore-platform-lifecycle"
# Lets the HTTP 202 reach the client before the backend receives SIGTERM.
LIFECYCLE_DELAY_SECONDS = 2
# systemd timers fire anywhere inside an accuracy window (default 1 min), so the window is
# narrowed explicitly. This is still "about 2 s", not a guarantee.
LIFECYCLE_TIMER_ACCURACY = "100ms"
# Without this the elapsed timer stays loaded/active and would block every later request
# (the in-progress check below treats an active .timer as "pending").
LIFECYCLE_TIMER_REMAIN_AFTER_ELAPSE = "no"
COMMAND_TIMEOUT_SECONDS = 10.0

LifecycleAction = Literal["stop", "restart"]
_SYSTEMCTL_VERBS: dict[str, str] = {"stop": "stop", "restart": "restart"}

_COMMAND_ENV = {"PATH": SYSTEM_PATH, "LANG": "C.UTF-8"}

command_executor: CommandExecutor = SubprocessCommandExecutor()
_schedule_lock = asyncio.Lock()


class PlatformLifecycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: LifecycleAction


class PlatformLifecycleResponse(BaseModel):
    action: LifecycleAction
    status: Literal["accepted"] = "accepted"


def lifecycle_targets() -> tuple[str, str]:
    """Installation configuration only; request data never selects a service."""
    layout = installation_layout()
    if len(layout.unit_prefix) > 180 or (layout.state_file is not None and layout.unit_prefix == "ai-platform-"):
        raise InstallationConfigurationError("Invalid installation lifecycle unit prefix.")
    return (layout.unit_prefix + "backend.service",
            layout.unit_prefix + "backend-lifecycle" if layout.state_file is not None else LIFECYCLE_UNIT)


def build_schedule_argv(action: str, *, targets: tuple[str, str] | None = None) -> list[str]:
    """The one place the lifecycle command line is built."""
    verb = _SYSTEMCTL_VERBS[action]
    backend_unit, lifecycle_unit = targets if targets is not None else lifecycle_targets()
    return [
        "systemd-run",
        "--quiet",
        "--collect",
        "--unit",
        lifecycle_unit,
        f"--on-active={LIFECYCLE_DELAY_SECONDS}",
        f"--timer-property=AccuracySec={LIFECYCLE_TIMER_ACCURACY}",
        f"--timer-property=RemainAfterElapse={LIFECYCLE_TIMER_REMAIN_AFTER_ELAPSE}",
        "systemctl",
        verb,
        backend_unit,
    ]


async def _lifecycle_in_progress(unit: str = LIFECYCLE_UNIT) -> bool:
    for suffix in (".timer", ".service"):
        result = await command_executor.run(
            ["systemctl", "is-active", "--quiet", f"{unit}{suffix}"],
            timeout=COMMAND_TIMEOUT_SECONDS,
            env=_COMMAND_ENV,
        )
        if result.timed_out:
            raise RuntimeError("is-active timed out")
        if result.returncode == 0:
            return True
    return False


@router.post("/lifecycle", status_code=202)
async def request_platform_lifecycle(body: PlatformLifecycleRequest) -> PlatformLifecycleResponse:
    async with _schedule_lock:
        try:
            targets = lifecycle_targets()
            if await _lifecycle_in_progress(targets[1]):
                raise HTTPException(status_code=409, detail="A platform Stop or Restart is already in progress.")
            result = await command_executor.run(
                build_schedule_argv(body.action, targets=targets), timeout=COMMAND_TIMEOUT_SECONDS, env=_COMMAND_ENV
            )
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001 -- a fixed message; the cause is logged
            logger.exception("Platform lifecycle %s could not be scheduled", body.action)
            raise HTTPException(status_code=503, detail="Could not schedule the platform operation.") from None
        if result.timed_out or result.returncode != 0:
            logger.error(
                "Platform lifecycle %s could not be scheduled: returncode=%s timed_out=%s stderr=%s",
                body.action,
                result.returncode,
                result.timed_out,
                result.stderr[:500],
            )
            raise HTTPException(status_code=503, detail="Could not schedule the platform operation.")
    logger.warning("Platform lifecycle %s accepted; systemd will run it in about %ss", body.action, LIFECYCLE_DELAY_SECONDS)
    return PlatformLifecycleResponse(action=body.action)
