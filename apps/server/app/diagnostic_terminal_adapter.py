import sys

from .agent_execution import RuntimeLaunchRequest

# Fixed, non-configurable diagnostic PTY command. It is not a shell and takes
# no arguments derived from the request: the command is always exactly this
# script, regardless of session_id, project, or workspace. It only proves
# the PTY/WebSocket streaming chain end to end (banner, periodic heartbeat,
# stdin-line echo) — it is deliberately not a general-purpose shell.
_DIAGNOSTIC_SCRIPT = """
import select
import sys
import time

print("AI Business Platform - diagnostic terminal preview", flush=True)
print("Fixed safe command. No shell access. Type a line and press Enter.", flush=True)

next_heartbeat = time.monotonic() + 5.0
while True:
    timeout = max(0.0, next_heartbeat - time.monotonic())
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    if ready:
        line = sys.stdin.readline()
        if line == "":
            break
        print("echo: " + line.rstrip(chr(10)), flush=True)
    if time.monotonic() >= next_heartbeat:
        print("heartbeat", flush=True)
        next_heartbeat = time.monotonic() + 5.0
"""


class DiagnosticTerminalAdapter:
    """Builds the fixed Phase 1 diagnostic PTY command.

    build_command() never reads anything from the request: the diagnostic
    command is identical for every session. This adapter exists only to
    validate the live terminal streaming foundation; it must never be
    registered for a real agent/provider pair.
    """

    def build_command(self, request: RuntimeLaunchRequest) -> list[str]:
        return [sys.executable, "-c", _DIAGNOSTIC_SCRIPT]
