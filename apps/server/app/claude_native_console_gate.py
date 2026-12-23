"""Capability gate for the Claude Code `native_console` execution path
(docs/decisions/chat-console-unified-governed-execution-adr.md SS11.3, SS18.4,
SS25).

The path is chosen ONCE, for a NEW Run, before it starts, and is immutable
afterwards. A NEW Run gets `native_console` only when every condition below
holds; otherwise it silently (with a logged reason, never an error) takes the
unchanged `headless` path. An ESTABLISHED Run never changes path: if its
`native_console` is no longer qualified, the next invocation fails closed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from .claude_native_events import ClaudeTurnReceiver
from .claude_native_launch import create_invocation_dir, gate_prompt_budget, relay_python
from .product_run_confinement import locate_bwrap
from .stable_instruction_set import (
    CLAUDE_NATIVE_SESSION_PROVIDER,
    DELIVERY_MODE_NATIVE_SYSTEM,
)

logger = logging.getLogger("ai_platform.claude_native_console_gate")

EXECUTION_PATH_HEADLESS = "headless"
EXECUTION_PATH_NATIVE_CONSOLE = "native_console"

# An ESTABLISHED native_console Run that can no longer continue on its path
# fails closed with the EXISTING `instruction_delivery_unavailable` reason
# (its definition already covers "the Run's recorded native path is
# unavailable or no longer qualified", chat_execution_timeout.py) -- the
# closed terminal-reason vocabulary is not extended by this slice.

# SS11.3 (1): per-provider operator flag, OFF by default. It decides NEW Runs
# only; it never changes the path of an established Run.
CLAUDE_NATIVE_CONSOLE_ENABLED_ENV = "CRAFTCORE_CLAUDE_NATIVE_CONSOLE_ENABLED"
# SS18.4: separate instance-wide limit of concurrent native_console Runs.
CLAUDE_NATIVE_CONSOLE_MAX_CONCURRENT_ENV = "CRAFTCORE_CLAUDE_NATIVE_CONSOLE_MAX_CONCURRENT"
DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS = 2

# SS11.3 (2), operating rule (Revision 2.5): routine Claude CLI updates must not
# disable native Chat Console solely because of a new version number. There is
# therefore NO upper bound and no allowlist of patch versions -- only a LOWER
# bound: the earliest release on which the mechanism was proven (SS5.2: the
# `MessageDisplay` hook with `prompt_id`, `--system-prompt-snapshot`,
# `--session-id`/`--resume`, `--settings` hooks). An older CLI is not known to
# provide those capabilities. A newer version is never "unqualified" merely for
# being newer; a real incompatibility surfaces as a fail-closed execution
# failure (the barrier / process-exit paths) and is then fixed in CraftCore.
NATIVE_CONSOLE_MINIMUM_CLI_VERSION: dict[str, tuple[int, int, int]] = {
    CLAUDE_NATIVE_SESSION_PROVIDER: (2, 1, 292),
}

_TRUTHY = {"1", "true", "yes", "on"}


def is_native_console_qualified(provider: str, cli_version: tuple[int, int, int] | None) -> bool:
    """True when the CLI version is detected and is at least the proven
    minimum. There is deliberately no maximum (see above)."""
    minimum = NATIVE_CONSOLE_MINIMUM_CLI_VERSION.get(provider)
    if cli_version is None or minimum is None:
        return False
    return cli_version >= minimum


def native_console_flag_enabled(environ: Mapping[str, str] | None = None) -> bool:
    source = environ if environ is not None else os.environ
    return source.get(CLAUDE_NATIVE_CONSOLE_ENABLED_ENV, "").strip().lower() in _TRUTHY


def max_concurrent_native_console_runs(environ: Mapping[str, str] | None = None) -> int:
    source = environ if environ is not None else os.environ
    raw = source.get(CLAUDE_NATIVE_CONSOLE_MAX_CONCURRENT_ENV)
    try:
        value = int(raw) if raw is not None else DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS
    except ValueError:
        value = DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS
    return max(0, value)


@dataclass(frozen=True)
class ExecutionPathDecision:
    path: str
    # Telemetry only: why a NEW Run was routed to headless (not an error).
    fallback_reason: str | None = None


def decide_new_run_execution_path(
    *,
    cli_version: tuple[int, int, int] | None,
    delivery_mode: str | None,
    has_image_attachments: bool,
    active_native_console_runs: int,
    environ: Mapping[str, str] | None = None,
    relay_python_path: str | None = None,
    prompt_bytes: int = 0,
) -> ExecutionPathDecision:
    """SS11.3: all conditions must hold for `native_console`."""
    if not native_console_flag_enabled(environ):
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "flag_disabled")
    if not is_native_console_qualified(CLAUDE_NATIVE_SESSION_PROVIDER, cli_version):
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "cli_version_not_qualified")
    if delivery_mode != DELIVERY_MODE_NATIVE_SYSTEM:
        # `native_sis` is a required capability (SS11.3 (3)).
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "native_sis_not_active")
    if has_image_attachments:
        # Interactive Claude has no image channel (headless uses stream-json).
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "image_attachments")
    if prompt_bytes > gate_prompt_budget():
        # The ADR's positional delivery cannot carry this operator message
        # (Linux per-argument limit): the NEW Run takes the headless path
        # instead of failing after it started. Never truncated.
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "prompt_exceeds_native_delivery_budget")
    if locate_bwrap() is None:
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "confinement_unavailable")
    relay = relay_python_path or relay_python()
    if not (os.path.isfile(relay) and os.access(relay, os.X_OK)) and shutil.which(relay) is None:
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "hook_relay_unavailable")
    if active_native_console_runs >= max_concurrent_native_console_runs(environ):
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "native_console_limit_reached")
    return ExecutionPathDecision(EXECUTION_PATH_NATIVE_CONSOLE)


def established_run_native_console_problem(cli_version: tuple[int, int, int] | None) -> str | None:
    """SS11.3 last paragraph: an established native_console Run continues
    only while its path is still qualified; the operator flag deliberately
    does NOT strand in-flight Runs (rollback affects future Runs only)."""
    if not is_native_console_qualified(CLAUDE_NATIVE_SESSION_PROVIDER, cli_version):
        return (
            "the native_console execution path recorded for this run is no longer qualified for the "
            "installed Claude CLI version"
        )
    if locate_bwrap() is None:
        return "the confinement boundary required by the native_console path is unavailable"
    return None


_probe_cache: dict[str, bool] = {}


async def probe_event_channel(relay_python_path: str | None = None) -> bool:
    """SS11.3 (4): round-trip of the structured event channel WITHOUT any
    model request -- a real per-invocation receiver, the real generated relay
    and one synthetic hook event. Cached per relay interpreter. This proves
    the backend half and the relay script; the sandboxed hop and the live
    provider are covered by the targeted tests and the coordinated live
    verification."""
    key = relay_python_path or relay_python()
    if key in _probe_cache:
        return _probe_cache[key]
    ok = False
    invocation = None
    receiver = None
    try:
        invocation = create_invocation_dir(relay_python_path=key)
        session_id = str(uuid.uuid4())
        receiver = ClaudeTurnReceiver(
            socket_path=invocation.socket_path, token=invocation.token, session_id=session_id
        )
        await receiver.start()
        event = json.dumps(
            {"hook_event_name": "SessionStart", "session_id": session_id, "source": "startup"}
        ).encode()
        completed = await asyncio.to_thread(
            subprocess.run,
            [key, str(invocation.relay_path)],
            input=event,
            capture_output=True,
            timeout=10,
            check=False,
        )
        for _ in range(20):
            if receiver.counters["accepted"]:
                break
            await asyncio.sleep(0.05)
        ok = completed.returncode == 0 and receiver.counters["accepted"] == 1
    except Exception:
        logger.exception("native_console event channel probe failed")
        ok = False
    finally:
        if receiver is not None:
            await receiver.close()
        if invocation is not None:
            invocation.cleanup()
    _probe_cache[key] = ok
    return ok


def reset_probe_cache_for_tests() -> None:
    _probe_cache.clear()
