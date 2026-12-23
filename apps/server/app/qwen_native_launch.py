"""Per-invocation launch material for Qwen Code `native_console` (docs/decisions/
chat-console-unified-governed-execution-adr.md Revision 5.0, R5 SS5.3-SS5.5,
SS5.11).

Everything here is CraftCore-computed and lives OUTSIDE every agent-writable
tree: a 0700 per-invocation directory under a CraftCore directory (readable,
not writable, inside the confinement) holding the hook relay, the read-only
system settings file (`QWEN_CODE_SYSTEM_SETTINGS_PATH`), the `--input-file` the
backend appends its constant lines to, and the backend-owned event socket.
Nothing the launch needs is placed in -- or resolved through -- the
agent-writable agent-state tree, except pinning the shared transcript store
directory with fd-anchored, symlink-refusing operations
(`open_qwen_projects_root`).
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

from .product_run_confinement import QWEN_NATIVE_SANDBOX_JSON_FILE
from .qwen_native_events import HOOK_EVENT_NAMES, MAX_FRAME_BYTES

logger = logging.getLogger("ai_platform.qwen_native_launch")

NATIVE_DIR_ENV = "CRAFTCORE_QWEN_NATIVE_DIR"
DEFAULT_NATIVE_DIR = Path("/var/lib/craftcore/qwen-native")
RELAY_PYTHON_ENV = "CRAFTCORE_QWEN_NATIVE_RELAY_PYTHON"
DEFAULT_RELAY_PYTHON = "/usr/bin/python3"
STALE_INVOCATION_MAX_AGE_SECONDS = 24 * 3600
HOOK_TIMEOUT_SECONDS = 10
# The relay reads at most this much hook input; beyond it the event is reported
# as an unparseable oversize marker (fail closed in the receiver).
RELAY_STDIN_HARD_LIMIT_BYTES = 16 * 1024 * 1024

# Private provider state: `<agent-state>/.qwen/projects` is where Qwen keeps
# `<project>/chats/<session>.jsonl` when HOME is the private agent-state (the
# same store the headless path uses).
QWEN_CONFIG_SUBDIR = ".qwen"
QWEN_PROJECTS_SUBDIR = "projects"

# `--json-file`: a secondary, UNTRUSTED sink written by the Qwen process. It
# lives in the sandbox's private `/tmp` tmpfs (R5 SS5.3): the backend does not
# read it (usage comes from the transcript), so it adds no untrusted-read
# surface, and its silent absence or corruption never affects a turn.
SANDBOX_JSON_FILE = QWEN_NATIVE_SANDBOX_JSON_FILE

# Settings of the native-only system file (R5 SS5.11) -- nothing beyond hooks
# and the three auxiliary-request switches (Q12). No retry setting is written:
# the operator decision keeps Qwen's own retry behavior (R5 SS5.10).
_SYSTEM_SETTINGS_BASE = {
    "$version": 4,
    "memory": {"enableManagedAutoMemory": False, "enableManagedAutoDream": False},
    "ui": {"enableFollowupSuggestions": False},
}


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
# with the invocation token (tool inputs/outputs and the prompt text -- which
# can be huge or sensitive and which the backend never uses -- never leave this
# process), never blocks the provider on a missing backend, never retries,
# always exits 0, and answers a static `deny` to PermissionRequest (R5 SS5.9).
# `StopFailure.last_assistant_message` (the error text, Q18) is NOT forwarded.
_RELAY_TEMPLATE = '''\
import hashlib, json, socket, sys
SOCK = {sock!r}
TOKEN = {token!r}
LIMIT = {limit}
HARD_LIMIT = {hard_limit}
DENY = {{"hookSpecificOutput": {{"hookEventName": "PermissionRequest", "decision": {{"behavior": "deny", "message": "Not permitted in a CraftCore governed run; request a PEO approval instead."}}}}}}
COMMON = ("hook_event_name", "session_id", "prompt_id")
KEEP = {{
    "MessageDisplay": COMMON + ("message_id", "displayed_text", "is_final"),
    "Stop": COMMON + ("last_assistant_message", "transcript_path"),
    "StopFailure": COMMON + ("error", "error_details"),
}}
TOOL_NAMES = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest")
TOOL_KEEP = COMMON + ("tool_name", "tool_use_id")
raw = sys.stdin.buffer.read(HARD_LIMIT + 1)
name = None
try:
    data = json.loads(raw) if len(raw) <= HARD_LIMIT else None
    if isinstance(data, dict):
        name = data.get("hook_event_name")
        keep = KEEP.get(name, TOOL_KEEP if name in TOOL_NAMES else COMMON)
        event = {{key: data[key] for key in keep if key in data}}
        if name == "Stop":
            tasks = data.get("background_tasks")
            event["background_tasks"] = [{{}} for _ in tasks] if isinstance(tasks, list) else []
        if name == "UserPromptSubmit":
            prompt = data.get("prompt")
            if isinstance(prompt, str):
                text = prompt.replace("\\r\\n", "\\n").replace("\\x00", "\\ufffd").strip()
                event["prompt_digest"] = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
                event["prompt_length"] = len(prompt)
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
    input_path: Path
    token: str

    def cleanup(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)

    def append_input_line(self, payload: dict) -> None:
        """Append ONE backend-owned JSONL command to the `--input-file`. The
        file is read-only for the agent (the directory is published read-only),
        so the agent cannot add lines of its own."""
        # ASCII-only JSON (every non-ASCII character escaped): exactly one
        # physical line per command regardless of how the reader splits lines
        # (U+2028/U+0085 are line terminators for some readers). This is the
        # encoding the delivery of a ~304 KB multi-line text was verified with.
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("ascii")
        try:
            fd = os.open(self.input_path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as exc:
            raise NativeLaunchError(f"the native input file could not be opened: {exc}") from exc
        try:
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        except OSError as exc:
            raise NativeLaunchError(f"the native input file could not be written: {exc}") from exc
        finally:
            os.close(fd)


def build_system_settings(command: str) -> dict:
    settings = {
        "hooks": {
            name: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                            "name": "craftcore-relay",
                            "timeout": HOOK_TIMEOUT_SECONDS,
                        }
                    ]
                }
            ]
            for name in HOOK_EVENT_NAMES
        }
    }
    settings.update({key: json.loads(json.dumps(value)) for key, value in _SYSTEM_SETTINGS_BASE.items()})
    return settings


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
    input_path = path / "input.jsonl"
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
        settings_path.write_text(json.dumps(build_system_settings(command)))
        os.chmod(settings_path, 0o600)
        fd = os.open(input_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.close(fd)
    except OSError as exc:
        shutil.rmtree(path, ignore_errors=True)
        raise NativeLaunchError(f"the native hook configuration could not be written: {exc}") from exc
    return NativeInvocationDir(
        path=path,
        socket_path=socket_path,
        relay_path=relay_path,
        settings_path=settings_path,
        input_path=input_path,
        token=token,
    )


def cleanup_stale_invocation_dirs(max_age_seconds: float = STALE_INVOCATION_MAX_AGE_SECONDS) -> int:
    """Startup hygiene: remove invocation directories left by a crashed
    backend. Returns how many were removed."""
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


def _open_dir_nofollow(name: str, *, dir_fd: int | None = None) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)


def open_qwen_projects_root(agent_state_subtree: Path, *, _after_config_dir_open=None) -> int:
    """Create (if needed) AND PIN `<agent-state>/.qwen/projects`: returns a
    directory file descriptor the caller owns and must close. It is the trusted
    root of the transcript persistence check -- once it is held, later
    replacement of `.qwen` or `projects` by a symlink cannot redirect reads made
    relative to it.

    The agent-state is agent-WRITABLE and this runs in the backend before
    confinement, so the canonical subtree is opened with `O_NOFOLLOW` and
    `.qwen` / `projects` are opened or created relative to directory file
    descriptors with `O_NOFOLLOW | O_DIRECTORY`; a symlink or non-directory at
    either name fails closed and nothing outside the subtree is touched."""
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
        for index, name in enumerate((QWEN_CONFIG_SUBDIR, QWEN_PROJECTS_SUBDIR)):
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
        return os.dup(current)
    finally:
        for fd in fds:
            os.close(fd)
