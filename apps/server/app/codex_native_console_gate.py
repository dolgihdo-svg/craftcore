"""Capability gate for the Codex `native_console` execution path
(docs/decisions/chat-console-unified-governed-execution-adr.md SS13, SS11.3,
SS18.4).

Same contract as `claude_native_console_gate`: the path is chosen ONCE, for a
NEW Run, before it starts, and is immutable afterwards. A NEW Run gets
`native_console` only when every condition holds; otherwise it silently (with a
logged reason, never an error) takes the unchanged headless `codex exec` path
(the ADR SS13 item 7 fallback). An ESTABLISHED Run never changes path: if its
`native_console` is no longer qualified, the next invocation fails closed.

Optimistic compatibility (ADR Revision 4.0 R4 SS5.5): the Codex `app-server`
protocol is EXPERIMENTAL, but neither the installed CLI version nor its protocol
fingerprint is an admission condition. A new Codex version is simply attempted;
a genuine protocol incompatibility fails the selected native Run at run time
(`CodexProtocolError`, strict `thread/read` validation) -- never a silent
headless fallback. Compatibility with any version is established only by testing
that version. What remains here are environment and operator-policy conditions.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from .claude_native_console_gate import (
    EXECUTION_PATH_HEADLESS,
    EXECUTION_PATH_NATIVE_CONSOLE,
    ExecutionPathDecision,
)
from .codex_app_server_protocol import NATIVE_SIS_REQUIRED_THREAD_PARAMS, protocol_fingerprint
from .product_run_confinement import locate_bwrap
from .stable_instruction_set import parse_cli_version

logger = logging.getLogger("ai_platform.codex_native_console_gate")

__all__ = [
    "EXECUTION_PATH_HEADLESS",
    "EXECUTION_PATH_NATIVE_CONSOLE",
    "ExecutionPathDecision",
]

# Per-provider operator flag, OFF by default (SS11.3 (1)). It decides NEW Runs
# only; it never changes the path of an established Run.
CODEX_NATIVE_CONSOLE_ENABLED_ENV = "CRAFTCORE_CODEX_NATIVE_CONSOLE_ENABLED"
CODEX_NATIVE_CONSOLE_MAX_CONCURRENT_ENV = "CRAFTCORE_CODEX_NATIVE_CONSOLE_MAX_CONCURRENT"
DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS = 2

_TRUTHY = {"1", "true", "yes", "on"}


def native_console_flag_enabled(environ: Mapping[str, str] | None = None) -> bool:
    source = environ if environ is not None else os.environ
    return source.get(CODEX_NATIVE_CONSOLE_ENABLED_ENV, "").strip().lower() in _TRUTHY


def max_concurrent_native_console_runs(environ: Mapping[str, str] | None = None) -> int:
    source = environ if environ is not None else os.environ
    raw = source.get(CODEX_NATIVE_CONSOLE_MAX_CONCURRENT_ENV)
    try:
        value = int(raw) if raw is not None else DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS
    except ValueError:
        value = DEFAULT_MAX_CONCURRENT_NATIVE_CONSOLE_RUNS
    return max(0, value)


def _websockets_available() -> bool:
    try:
        import websockets  # noqa: F401
    except ImportError:
        return False
    return True


def decide_new_run_execution_path(
    *,
    has_image_attachments: bool,
    active_native_console_runs: int,
    environ: Mapping[str, str] | None = None,
) -> ExecutionPathDecision:
    """SS11.3 / SS13: all conditions must hold for `native_console`. The Codex
    CLI version and protocol fingerprint are deliberately NOT among them."""
    if not native_console_flag_enabled(environ):
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "flag_disabled")
    if has_image_attachments:
        # The app-server turn input is text-only here; headless carries `--image`.
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "image_attachments")
    if locate_bwrap() is None:
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "confinement_unavailable")
    if not _websockets_available():
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "websocket_client_unavailable")
    if active_native_console_runs >= max_concurrent_native_console_runs(environ):
        return ExecutionPathDecision(EXECUTION_PATH_HEADLESS, "native_console_limit_reached")
    return ExecutionPathDecision(EXECUTION_PATH_NATIVE_CONSOLE)


def established_run_native_console_problem() -> str | None:
    """An established native_console Run continues while its environment
    dependencies exist; the operator flag deliberately does NOT strand
    in-flight Runs (rollback affects future Runs only), and neither the CLI
    version nor the protocol fingerprint is checked (R4 SS5.5)."""
    if locate_bwrap() is None:
        return "the confinement boundary required by the native_console path is unavailable"
    if not _websockets_available():
        return "the WebSocket client required by the native_console path is unavailable"
    return None


# -- installed protocol fingerprint (diagnostic only; never an admission input) -----

_fingerprint_cache: dict[tuple[str, int, int], str | None] = {}


def detect_installed_protocol_fingerprint(executable: str = "codex") -> str | None:
    """Fingerprint of the protocol schema the INSTALLED CLI generates for
    itself (`codex app-server generate-json-schema --experimental`, ~0.1 s, no
    network and no model call). Cached per (resolved path, mtime, size) so a CLI
    upgrade is noticed without a backend restart. Blocking: call through
    `asyncio.to_thread`. Optional DIAGNOSTIC information only (ADR Revision 4.0
    R4 SS5.5): None = unavailable, which does NOT affect Native Console
    admission -- that depends solely on the environment / operator-policy
    conditions in `decide_new_run_execution_path`; runtime protocol and strict
    Thread validation are enforced independently of this value."""
    path = shutil.which(executable)
    if path is None:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key in _fingerprint_cache:
        return _fingerprint_cache[key]
    fingerprint: str | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="craftcore-codex-schema-") as out_dir:
            completed = subprocess.run(
                [path, "app-server", "generate-json-schema", "--experimental", "--out", out_dir],
                capture_output=True,
                timeout=30,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            if completed.returncode == 0:
                root = Path(out_dir)
                bundle = json.loads((root / "codex_app_server_protocol.v2.schemas.json").read_text())
                fingerprint = protocol_fingerprint(
                    bundle,
                    json.loads((root / "ClientRequest.json").read_text()),
                    json.loads((root / "ServerRequest.json").read_text()),
                    json.loads((root / "ServerNotification.json").read_text()),
                )
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.exception("Codex app-server protocol fingerprint could not be computed")
        fingerprint = None
    _fingerprint_cache[key] = fingerprint
    return fingerprint


# -- native SIS transport fields (ADR SS19.3: "missing field => unavailable") ---------

_thread_params_cache: dict[tuple[str, int, int], str | None] = {}


def native_sis_thread_params_problem(executable: str = "codex") -> str | None:
    """SIS ADR SS19.3: the installed CLI's own generated schema must carry the
    thread params a native_system Run depends on (`developerInstructions`,
    `config`) on BOTH `thread/start` and `thread/resume`. None = present;
    otherwise a description -- the caller maps it to
    `instruction_delivery_unavailable` (a silent skip of the field is
    forbidden). Local schema generation only (no network, no model call);
    cached per (resolved path, mtime, size). Blocking: call through
    `asyncio.to_thread`."""
    path = shutil.which(executable)
    if path is None:
        return "the Codex command was not found"
    try:
        stat = os.stat(path)
    except OSError:
        return "the Codex command could not be inspected"
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key in _thread_params_cache:
        return _thread_params_cache[key]
    problem: str | None
    try:
        with tempfile.TemporaryDirectory(prefix="craftcore-codex-schema-") as out_dir:
            completed = subprocess.run(
                [path, "app-server", "generate-json-schema", "--experimental", "--out", out_dir],
                capture_output=True,
                timeout=30,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            if completed.returncode != 0:
                problem = "the installed Codex protocol schema could not be generated"
            else:
                bundle = json.loads((Path(out_dir) / "codex_app_server_protocol.v2.schemas.json").read_text())
                definitions = bundle.get("definitions", bundle)
                missing = [
                    f"{name}.{prop}"
                    for name in ("ThreadStartParams", "ThreadResumeParams")
                    for prop in NATIVE_SIS_REQUIRED_THREAD_PARAMS
                    if prop not in (definitions.get(name, {}).get("properties") or {})
                ]
                problem = (
                    "the installed Codex protocol does not support the native instruction channel "
                    f"(missing {', '.join(missing)})"
                    if missing
                    else None
                )
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.exception("Codex app-server thread params could not be inspected")
        problem = "the installed Codex protocol schema could not be inspected"
    _thread_params_cache[key] = problem
    return problem


def parse_codex_cli_version(text: str | None) -> tuple[int, int, int] | None:
    return parse_cli_version(text)


def reset_fingerprint_cache_for_tests() -> None:
    _fingerprint_cache.clear()
    _thread_params_cache.clear()
