"""Per-invocation launch material for Claude Code `native_console` (docs/
decisions/chat-console-unified-governed-execution-adr.md SS12.4-SS12.6,
SS16.3, SS23.1).

Everything here is CraftCore-computed and lives OUTSIDE every agent-writable
tree: a 0700 per-invocation directory under a CraftCore directory (readable,
not writable, inside the confinement -- like the Native SIS instruction
file) holding the hook relay, the read-only `--settings` file, the
exact-Workspace trust state file and the backend-owned event socket. Nothing
the launch needs is placed in -- or resolved through -- the agent-writable
agent-state tree, except creating the shared session store directory with
fd-anchored, symlink-refusing operations (`ensure_claude_projects_dir`).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .claude_native_events import HOOK_EVENT_NAMES, MAX_FRAME_BYTES

logger = logging.getLogger("ai_platform.claude_native_launch")

NATIVE_DIR_ENV = "CRAFTCORE_CLAUDE_NATIVE_DIR"
DEFAULT_NATIVE_DIR = Path("/var/lib/craftcore/claude-native")
RELAY_PYTHON_ENV = "CRAFTCORE_CLAUDE_NATIVE_RELAY_PYTHON"
DEFAULT_RELAY_PYTHON = "/usr/bin/python3"
STALE_INVOCATION_MAX_AGE_SECONDS = 24 * 3600
HOOK_TIMEOUT_SECONDS = 10
# The relay reads at most this much hook input; beyond it the event is reported
# as an unparseable oversize marker (fail closed in the receiver). Claude caps
# tool output far below this; it exists to bound the relay's memory.
RELAY_STDIN_HARD_LIMIT_BYTES = 16 * 1024 * 1024

# The only provider state CraftCore prepares: `<agent-state>/.claude/.claude.json`
# is where Claude looks when CLAUDE_CONFIG_DIR points at `<agent-state>/.claude`
# (the existing private `<HOME>/.claude`, so credentials/settings overlays and
# the session store stay exactly the headless path's -- ADR SS12.5, U2).
CLAUDE_CONFIG_SUBDIR = ".claude"
CLAUDE_STATE_FILE = ".claude.json"


def native_base_dir() -> Path:
    raw = os.environ.get(NATIVE_DIR_ENV)
    return Path(raw) if raw else DEFAULT_NATIVE_DIR


def relay_python() -> str:
    return os.environ.get(RELAY_PYTHON_ENV) or DEFAULT_RELAY_PYTHON


class NativeLaunchError(Exception):
    """Pre-provider launch material could not be prepared; the invocation
    fails closed before the provider process exists."""


# The relay is intentionally tiny and stdlib-only. It reads one hook JSON from
# stdin, forwards ONLY an allowlisted projection of it to the backend socket
# with the invocation token (tool inputs/outputs -- which can be huge or
# sensitive and which the backend never uses -- never leave this process),
# never blocks the provider on a missing backend, and answers a static `deny`
# to PermissionRequest (ADR SS12.10) without reading anything else.
_RELAY_TEMPLATE = '''\
import json, socket, sys
SOCK = {sock!r}
TOKEN = {token!r}
LIMIT = {limit}
HARD_LIMIT = {hard_limit}
DENY = {{"hookSpecificOutput": {{"hookEventName": "PermissionRequest", "decision": {{"behavior": "deny", "message": "Not permitted in a CraftCore governed run; request a PEO approval instead."}}}}}}
COMMON = ("hook_event_name", "session_id", "prompt_id", "agent_id", "turn_id")
KEEP = {{
    "MessageDisplay": COMMON + ("message_id", "index", "delta", "final"),
    "Stop": COMMON + ("last_assistant_message", "transcript_path"),
    "StopFailure": COMMON + ("error", "error_details", "last_assistant_message"),
}}
TOOL_KEEP = COMMON + ("tool_name", "tool_use_id")
raw = sys.stdin.buffer.read(HARD_LIMIT + 1)
name = None
try:
    data = json.loads(raw) if len(raw) <= HARD_LIMIT else None
    if isinstance(data, dict):
        name = data.get("hook_event_name")
        keep = KEEP.get(name, TOOL_KEEP if name in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PostToolBatch", "PermissionRequest") else COMMON)
        event = {{key: data[key] for key in keep if key in data}}
        if name == "Stop":
            tasks = data.get("background_tasks")
            event["background_tasks"] = [{{}} for _ in tasks] if isinstance(tasks, list) else []
        frame = {{"t": TOKEN, "e": event}}
        encoded = json.dumps(frame, separators=(",", ":")).encode()
        if len(encoded) > LIMIT:
            frame = {{"t": TOKEN, "x": "oversize", "n": name}}
    else:
        frame = {{"t": TOKEN, "x": "oversize", "n": None}}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    s.connect(SOCK)
    s.sendall(json.dumps(frame, separators=(",", ":")).encode() + b"\\n")
    s.close()
except Exception:
    pass
if name == "PermissionRequest":
    sys.stdout.write(json.dumps(DENY))
sys.exit(0)
'''


@dataclass
class NativeInvocationDir:
    path: Path
    socket_path: Path
    relay_path: Path
    settings_path: Path
    token: str

    def cleanup(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


def create_invocation_dir(*, relay_python_path: str | None = None) -> NativeInvocationDir:
    base = native_base_dir()
    try:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=f"inv-{uuid.uuid4().hex[:12]}-", dir=base))
        os.chmod(path, 0o700)
    except OSError as exc:
        raise NativeLaunchError(f"the native invocation directory could not be created: {exc}") from exc
    token = secrets.token_hex(24)
    socket_path = path / "ev.sock"
    relay_path = path / "relay.py"
    settings_path = path / "settings.json"
    try:
        relay_path.write_text(
            _RELAY_TEMPLATE.format(
                sock=str(socket_path),
                token=token,
                limit=MAX_FRAME_BYTES - 1024,
                hard_limit=RELAY_STDIN_HARD_LIMIT_BYTES,
            )
        )
        os.chmod(relay_path, 0o600)
        command = f"{relay_python_path or relay_python()} {relay_path}"
        settings = {
            # Verified locally (no model call): without this the interactive
            # `bypassPermissions` start blocks on a modal acknowledgement
            # dialog. It only acknowledges the mode CraftCore already confines
            # (operator-approved ADR Rev 2.2 SS12.10); it grants nothing beyond
            # that mode.
            "skipDangerousModePermissionPrompt": True,
            "hooks": {
                name: [{"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}]}]
                for name in HOOK_EVENT_NAMES
            }
        }
        settings_path.write_text(json.dumps(settings))
        os.chmod(settings_path, 0o600)
    except OSError as exc:
        shutil.rmtree(path, ignore_errors=True)
        raise NativeLaunchError(f"the native hook configuration could not be written: {exc}") from exc
    return NativeInvocationDir(
        path=path, socket_path=socket_path, relay_path=relay_path, settings_path=settings_path, token=token
    )


def cleanup_stale_invocation_dirs(max_age_seconds: float = STALE_INVOCATION_MAX_AGE_SECONDS) -> int:
    """Startup hygiene (ADR SS20.7): remove invocation directories left by a
    crashed backend. Returns how many were removed."""
    base = native_base_dir()
    removed = 0
    try:
        entries = list(base.iterdir())
    except OSError:
        return 0
    now = time.time()
    for entry in entries:
        if not entry.name.startswith("inv-"):
            continue
        try:
            if now - entry.stat().st_mtime > max_age_seconds:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def write_trust_state_file(invocation: NativeInvocationDir, workspace_root: Path) -> Path:
    """Write the exact-Workspace trust state (ADR SS12.4/SS12.5, U1) as a file
    of the per-invocation CraftCore directory: only `hasCompletedOnboarding`
    plus `projects[<canonical Workspace path>].hasTrustDialogAccepted`. No
    parent, sibling or global trust, no permission-mode state.

    SECURITY (launch-time TOCTOU): the file lives OUTSIDE every agent-writable
    tree (a fresh 0700 directory the backend just created) and the confinement
    publishes it read-only as `<private config dir>/.claude.json`. The previous
    design wrote it into the agent-writable agent-state and let `bwrap`
    resolve that pathname later; a concurrent process could swap `.claude` for
    a symlink in between. Here no agent-controlled path is ever a bind source
    or destination, so there is nothing to substitute.
    """
    target = invocation.path / "claude.json"
    payload = json.dumps(
        {
            "hasCompletedOnboarding": True,
            "projects": {str(workspace_root): {"hasTrustDialogAccepted": True}},
        },
        sort_keys=True,
    ).encode()
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
    except OSError as exc:
        raise NativeLaunchError(f"the Claude Workspace trust state could not be written: {exc}") from exc
    return target


def _open_dir_nofollow(name: str, *, dir_fd: int | None = None) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)


def open_claude_projects_root(agent_state_subtree: Path, *, _after_config_dir_open=None) -> int:
    """Create (if needed) AND PIN `<agent-state>/.claude/projects`: returns a
    directory file descriptor the caller owns and must close. It is the trusted
    root of the transcript persistence check (`claude_native_events.
    assess_turn_persistence`, `capture_transcript_baseline`) -- once it is held, later replacement of
    `.claude` or `projects` by a symlink cannot redirect reads made relative to
    it.

    The agent-state is agent-WRITABLE and this runs in the backend before
    confinement, so the canonical subtree is opened with `O_NOFOLLOW` and
    `.claude` / `projects` are opened or created relative to directory file
    descriptors with `O_NOFOLLOW | O_DIRECTORY`; a symlink or non-directory at
    either name fails closed and nothing outside the subtree is touched.
    Nothing here feeds a `bwrap` argument (see `write_trust_state_file`)."""
    fds: list[int] = []
    try:
        subtree = Path(agent_state_subtree)
        if os.path.realpath(subtree) != str(subtree):
            raise NativeLaunchError("the agent-state subtree is not a canonical, symlink-free path; refusing it")
        try:
            current = _open_dir_nofollow(str(subtree))
        except OSError as exc:
            raise NativeLaunchError(f"the agent-state subtree could not be opened safely: {exc}") from exc
        fds.append(current)
        for index, name in enumerate((CLAUDE_CONFIG_SUBDIR, "projects")):
            try:
                try:
                    child = _open_dir_nofollow(name, dir_fd=current)
                except FileNotFoundError:
                    os.mkdir(name, 0o700, dir_fd=current)
                    child = _open_dir_nofollow(name, dir_fd=current)
            except OSError as exc:  # ELOOP (symlink) / ENOTDIR / EACCES
                raise NativeLaunchError(f"'{name}' in the agent-state is not a plain directory: {exc}") from exc
            fds.append(child)
            current = child
            if index == 0 and _after_config_dir_open is not None:
                _after_config_dir_open()  # test seam: simulates a concurrent path swap
        pinned = os.dup(current)
        return pinned
    finally:
        for fd in fds:
            os.close(fd)


def ensure_claude_projects_dir(agent_state_subtree: Path, *, _after_config_dir_open=None) -> None:
    """Create `<agent-state>/.claude/projects` safely (see
    `open_claude_projects_root`) without keeping it pinned."""
    os.close(open_claude_projects_root(agent_state_subtree, _after_config_dir_open=_after_config_dir_open))


# -- positional prompt delivery budget (ADR SS12.1) --------------------------

# Safety margin below the kernel limits for the pointer table and anything the
# launcher adds that this estimate cannot see.
POSITIONAL_PROMPT_SAFETY_MARGIN_BYTES = 8 * 1024
# Estimate used by the capability gate BEFORE the Run starts (the exact
# per-invocation budget is computed from the real launch argv/env): room
# reserved for the dynamic blocks the runner appends to the operator message.
GATE_DYNAMIC_BLOCKS_MARGIN_BYTES = 24 * 1024


def max_single_argument_bytes() -> int:
    """Linux `MAX_ARG_STRLEN` = 32 pages, counting the terminating NUL. The
    governed input is ONE positional argument (ADR SS12.1), so this is the hard
    ceiling no environment can raise; bwrap re-`exec`s Claude with the same
    argument, so it applies at both hops."""
    return 32 * os.sysconf("SC_PAGE_SIZE") - 1


def positional_prompt_budget(fixed_argv, env) -> int:
    """Bytes the positional prompt may occupy for THIS launch: the smaller of
    the per-argument ceiling and what is left of the kernel's total
    argv+environment limit (`SC_ARG_MAX`) after the other arguments, the
    environment, their pointers and a safety margin. Never negative."""
    arg_max = os.sysconf("SC_ARG_MAX")
    pointer = 8
    used = sum(len(str(arg).encode()) + 1 + pointer for arg in fixed_argv)
    used += sum(len(key.encode()) + len(value.encode()) + 2 + pointer for key, value in env.items())
    room = arg_max - used - pointer - POSITIONAL_PROMPT_SAFETY_MARGIN_BYTES
    return max(0, min(max_single_argument_bytes(), room))


def gate_prompt_budget() -> int:
    """Conservative pre-Run budget for the operator message alone."""
    return max(0, max_single_argument_bytes() - GATE_DYNAMIC_BLOCKS_MARGIN_BYTES)
