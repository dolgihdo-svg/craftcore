"""Capability gate for the Qwen Code `native_console` execution path
(docs/decisions/chat-console-unified-governed-execution-adr.md Revision 5.0,
R5 SS5.1-SS5.2).

Same contract as `claude_native_console_gate` / `codex_native_console_gate`: the
path is chosen ONCE, for a NEW Run, before it starts, and is immutable
afterwards. A NEW Run gets `native_console` only when every condition below
holds; otherwise it silently (with a logged reason, never an error) takes the
unchanged headless `qwen --output-format json` path. An ESTABLISHED Run never
changes path: if its `native_console` is no longer qualified, the next
invocation fails closed before the provider (`instruction_delivery_unavailable`).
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

from .claude_native_console_gate import (
    EXECUTION_PATH_HEADLESS,
    EXECUTION_PATH_NATIVE_CONSOLE,
    ExecutionPathDecision,
)
from .product_run_confinement import locate_bwrap
from .qwen_native_events import QwenTurnReceiver
from .qwen_native_launch import create_invocation_dir, relay_python

logger = logging.getLogger("ai_platform.qwen_native_console_gate")

__all__ = [
    "EXECUTION_PATH_HEADLESS",
    "EXECUTION_PATH_NATIVE_CONSOLE",
    "ExecutionPathDecision",
]

# R5 SS5.2 (1): per-provider operator flag, OFF by default. It decides NEW Runs
# only; it never changes the path of an established Run.
QWEN_NATIVE_CONSOLE_ENABLED_ENV = "CRAFTCORE_QWEN_NATIVE_CONSOLE_ENABLED"
# R5 SS5.2 (6): separate instance-wide limit of concurrent native_console Runs.
QWEN_NATIVE_CONSOLE_MAX_CONCURRENT_ENV = "CRAFTCORE_QWEN_NATIVE_CONSOLE_MAX_CONCURRENT"
DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS = 2

# R5 SS5.2 (2): the earliest (and only) release with evidence (Q1-Q10). There is
# deliberately NO upper bound and no allowlist: a newer version is never
# "unqualified" merely for being newer; a real incompatibility surfaces as a
# fail-closed execution failure, not a silent headless fallback.
NATIVE_CONSOLE_MINIMUM_CLI_VERSION: tuple[int, int, int] = (0, 25, 1)

# R5 SS5.2 (4): a code-owned maximum, not larger than what was proven by the
# tests (Q3: a multi-line text of about 304 KB reached the provider in a single
# request). Above it a NEW Run takes headless; an ESTABLISHED Run is refused
# explicitly, never truncated.
NATIVE_MAX_PROMPT_BYTES = 300_000
# The gate sees only the operator message; the runner appends the dynamic blocks
# (staging instruction, catalogs, governance framing) before submitting. This
# margin keeps a NEW Run from being admitted with an input the runner would
# then have to refuse.
GATE_DYNAMIC_BLOCKS_MARGIN_BYTES = 48 * 1024

_TRUTHY = {"1", "true", "yes", "on"}


def gate_prompt_budget() -> int:
    """Conservative pre-Run budget for the operator message alone."""
    return max(0, NATIVE_MAX_PROMPT_BYTES - GATE_DYNAMIC_BLOCKS_MARGIN_BYTES)


def is_native_console_qualified(cli_version: tuple[int, int, int] | None) -> bool:
    """True when the CLI version is detected and is at least the proven
    minimum. There is deliberately no maximum (see above)."""
    if cli_version is None:
        return False
    return cli_version >= NATIVE_CONSOLE_MINIMUM_CLI_VERSION


def native_console_flag_enabled(environ: Mapping[str, str] | None = None) -> bool:
    source = environ if environ is not None else os.environ
    return source.get(QWEN_NATIVE_CONSOLE_ENABLED_ENV, "").strip().lower() in _TRUTHY


def max_concurrent_native_console_runs(environ: Mapping[str, str] | None = None) -> int:
    source = environ if environ is not None else os.environ
    raw = source.get(QWEN_NATIVE_CONSOLE_MAX_CONCURRENT_ENV)
    try:
        value = int(raw) if raw is not None else DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS
    except ValueError:
        value = DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS
    return max(0, value)


def decide_new_run_execution_path(
    *,
    cli_version: tuple[int, int, int] | None,
    has_image_attachments: bool,
    active_native_console_runs: int,
    environ: Mapping[str, str] | None = None,
    relay_python_path: str | None = None,
    prompt_bytes: int = 0,
) -> ExecutionPathDecision:
    """R5 SS5.2: all conditions must hold for `native_console`; any other
    outcome is `headless` with a telemetry-only reason."""
    if not native_console_flag_enabled(environ):
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "flag_disabled")
    if not is_native_console_qualified(cli_version):
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "cli_version_not_qualified")
    if has_image_attachments:
        # No verified image channel for interactive Qwen (Q17).
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "image_attachments")
    if prompt_bytes > gate_prompt_budget():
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
    """An established native_console Run continues only while its path is still
    qualified; the operator flag deliberately does NOT strand in-flight Runs
    (rollback affects future Runs only, R2.6 SS25)."""
    if not is_native_console_qualified(cli_version):
        return (
            "the native_console execution path recorded for this run is no longer qualified for the "
            "installed Qwen CLI version"
        )
    if locate_bwrap() is None:
        return "the confinement boundary required by the native_console path is unavailable"
    return None


_probe_cache: dict[str, bool] = {}


async def probe_event_channel(relay_python_path: str | None = None) -> bool:
    """R5 SS5.2 (5): round-trip of the structured event channel WITHOUT any
    model request -- a real per-invocation receiver, the real generated relay
    and one synthetic hook event. Cached per relay interpreter. This proves the
    backend half and the relay script; the sandboxed hop and the live provider
    are covered by the targeted tests and the coordinated live verification
    (R5 SS7 B/C)."""
    key = relay_python_path or relay_python()
    if key in _probe_cache:
        return _probe_cache[key]
    ok = False
    invocation = None
    receiver = None
    try:
        invocation = create_invocation_dir(relay_python_path=key)
        session_id = str(uuid.uuid4())
        receiver = QwenTurnReceiver(socket_path=invocation.socket_path, token=invocation.token, session_id=session_id)
        await receiver.start()
        event = json.dumps({"hook_event_name": "SessionStart", "session_id": session_id, "source": "startup"}).encode()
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
        logger.exception("Qwen native_console event channel probe failed")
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
