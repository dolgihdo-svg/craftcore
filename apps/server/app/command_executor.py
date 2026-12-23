"""Neutral host command execution shared by Independent Console and Platform
Control (`platform_lifecycle`).

Public Distribution ADR §5.7.1 seam S-1(a): the executor abstraction used to
live inside `independent_console.py`, which made the otherwise unrelated
Platform Stop/Restart depend on that module. It is extracted unchanged so this
module has no dependency on Independent Console or any managed-machine module.

This is the ONE process-creation site of that abstraction. Its invariants are
guarded structurally by `tests/test_command_executor_spawn_boundary.py`
(registered in `STRUCTURALLY_GUARDED_MODULES` of
`tests/test_product_run_launch_boundary_regression.py`): exactly one
`create_subprocess_exec`, argv passed as a list, an explicit `env`, no shell.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence

SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


class CommandExecutor(Protocol):
    async def run(self, argv: Sequence[str], *, timeout: float, env: Mapping[str, str]) -> CommandResult: ...


class SubprocessCommandExecutor:
    """Runs a fully server-built argv with a fully explicit environment and no
    stdin. Output goes to anonymous temp files, not pipes: a daemonizing child
    (the tmux server, the Codex daemon) can then never keep a pipe open and
    stall the call. Bounded by `timeout`; on timeout the process group is
    killed."""

    _OUTPUT_LIMIT = 64 * 1024

    async def run(self, argv: Sequence[str], *, timeout: float, env: Mapping[str, str]) -> CommandResult:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                env=dict(env),
                start_new_session=True,
            )
            timed_out = False
            try:
                await asyncio.wait_for(process.wait(), timeout)
            except asyncio.TimeoutError:
                timed_out = True
                try:
                    os.killpg(process.pid, 9)
                except (ProcessLookupError, PermissionError):
                    process.kill()
                await process.wait()

            def read(handle) -> str:
                handle.seek(0)
                return handle.read(self._OUTPUT_LIMIT).decode("utf-8", errors="replace")

            return CommandResult(process.returncode if process.returncode is not None else -1, read(out), read(err), timed_out)
