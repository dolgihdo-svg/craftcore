"""Backend-owned structured event path for one Qwen Code `native_console`
invocation (docs/decisions/chat-console-unified-governed-execution-adr.md
Revision 5.0, R5 SS5.5-SS5.7).

The interactive Qwen process runs hooks (a CraftCore-owned relay command
configured through a read-only system settings file); each hook delivers an
allowlisted projection of its JSON input to a per-invocation unix socket owned
by this backend process. This module is the receiver, the per-invocation state
machine, the reconstruction of the ordered assistant turn from `MessageDisplay`
payloads, the two SEPARATE completion paths (successful `Stop` barrier and
`StopFailure`), and the persisted-transcript verification.

Qwen specifics that differ from Claude's event model (so `ClaudeTurnReceiver`
is deliberately NOT reused): `MessageDisplay.displayed_text` is CUMULATIVE (the
only content of a message is the payload with `is_final=true`; intermediate
payloads are display state and are never concatenated), there is no `result`
event in interactive mode, `Stop`/final `MessageDisplay`/transcript order is not
fixed, and the transcript is a `chats/<session>.jsonl` file of `user` /
`assistant` / `tool_result` records with `parts`.

Trust model (R2.6 SS16.2): hook events are EVIDENCE only and are not
authenticated against the agent. Nothing here authorizes Run identity,
execution_path, the native session id, governance, PEO approval, settlement or
cancellation; the result goes to the existing Reconciled Turn Text / RCC /
finalizer pipeline, or to a typed fail-closed failure.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("ai_platform.qwen_native_events")

# IMPLEMENTATION DETAIL limits (R5 SS5.5, ADR SS29).
MAX_FRAME_BYTES = 256 * 1024
MAX_MESSAGES_PER_TURN = 256
MAX_TURN_TEXT_CHARS = 2_000_000
MAX_ACTIVITY_RECORDS = 500
MAX_FRAMES_TOTAL = 20_000
MAX_ERROR_DETAIL_CHARS = 500
CONNECTION_READ_TIMEOUT_SECONDS = 5.0
# Bounded wait for missing completion evidence after `Stop` was observed (the
# final `MessageDisplay` payload may arrive after `Stop`, R5 SS5.5 / Q8).
DEFAULT_BARRIER_GRACE_SECONDS = 10.0
TRANSCRIPT_TAIL_BYTES = 512 * 1024

FAILURE_PROVIDER_ERROR = "provider_error"
FAILURE_MALFORMED_EVENT = "malformed_event_frame"
FAILURE_CONFLICTING_EVENT = "conflicting_event"
FAILURE_LIMIT_EXCEEDED = "event_limit_exceeded"
FAILURE_BARRIER = "completion_barrier_unsatisfied"
FAILURE_PROMPT_UNBOUND = "prompt_correlation_failed"
FAILURE_PROVIDER_EXITED = "provider_exited_before_completion"
FAILURE_TRANSCRIPT_MISMATCH = "transcript_mismatch"

# `StopFailure.error` values documented by the Qwen CLI (R5 SS5.7 B.4); anything
# else, missing or unparseable is `unknown` -- a failure stays a failure.
STOP_FAILURE_ERROR_TYPES = frozenset(
    {
        "rate_limit",
        "server_error",
        "authentication_failed",
        "billing_error",
        "invalid_request",
        "max_output_tokens",
        "loop_detected",
        "unknown",
    }
)


class TurnFailure(Exception):
    """A typed fail-closed outcome: the backend could not establish a valid
    canonical completion state."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class ProviderTurnFailure(TurnFailure):
    """Path B (`StopFailure`): a provider-reported turn failure. Carries the
    provider error type and details; it is never a `transcript_*` failure."""

    def __init__(self, error_type: str, details: str | None) -> None:
        text = f"Qwen reported a turn error ({error_type})" + (f": {details}" if details else ".")
        super().__init__(FAILURE_PROVIDER_ERROR, text)
        self.error_type = error_type
        self.details = details


@dataclass
class _Message:
    message_id: str
    order: int
    text: str = ""
    final: bool = False


@dataclass(frozen=True)
class QwenTurn:
    """The ordered assistant turn of the successful path: message texts (the
    `is_final` payload of each message), separately typed activity, and
    diagnostics."""

    messages: tuple[str, ...]
    activity: tuple[dict, ...]
    stop: dict
    transcript_path: str | None
    diagnostics: dict


@dataclass(frozen=True)
class BarrierStatus:
    complete: bool
    missing: tuple[str, ...]
    # True when waiting is only bounded by the invocation deadline (background
    # work in flight), not by the post-Stop grace window.
    deadline_bound: bool = False


def _as_str(value) -> str | None:
    return value if isinstance(value, str) and value else None


def normalize_prompt(text: str) -> str:
    """The symmetric normalization used for the prompt digest and the
    transcript anchor (both sides)."""
    return text.replace("\r\n", "\n").replace("\x00", "�").strip()


def prompt_digest(text: str) -> str:
    return hashlib.sha256(normalize_prompt(text).encode("utf-8", errors="replace")).hexdigest()


class QwenTurnReceiver:
    """Receiver + state machine for one invocation (one Qwen process, one
    prompt). All state mutation happens on the asyncio loop thread."""

    def __init__(
        self,
        *,
        socket_path: Path,
        token: str,
        session_id: str,
        expected_prompt_digest: str | None = None,
        grace_seconds: float = DEFAULT_BARRIER_GRACE_SECONDS,
        clock=time.monotonic,
    ) -> None:
        self._socket_path = socket_path
        self._token = token
        self._session_id = session_id
        self._expected_prompt_digest = expected_prompt_digest
        self._grace_seconds = grace_seconds
        self._clock = clock
        self._server: asyncio.AbstractServer | None = None
        self._changed = asyncio.Event()
        self._closed = False
        self._sealed = False
        self._failure: TurnFailure | None = None
        self._frames_total = 0
        self._session_started = False
        self._prompt_id: str | None = None
        self._messages: dict[str, _Message] = {}
        self._activity: list[dict] = []
        self._pending_tools: set[str] = set()
        self._stop: dict | None = None
        self._stop_at: float | None = None
        self._stop_failure: dict | None = None
        # A `Stop` seen while no prompt is bound (the UserPromptSubmit digest
        # never matched the delivered text): it cannot complete the turn, but it
        # starts the bounded grace so the invocation fails closed instead of
        # hanging until the platform deadline.
        self._unbound_stop_at: float | None = None
        self._session_ended = False
        self._text_chars = 0
        self.counters: dict[str, int] = {
            "accepted": 0,
            "duplicate": 0,
            "bad_token": 0,
            "session_mismatch": 0,
            "prompt_mismatch": 0,
            "prompt_digest_mismatch": 0,
            "unbound_prompt_event": 0,
            "unknown_event": 0,
            "permission_denied": 0,
            "late_after_failure": 0,
            "late_after_stop": 0,
            "stop_failure_prompt_mismatch": 0,
            "stop_and_stop_failure_conflict": 0,
        }

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(
            self._handle_connection, path=str(self._socket_path), limit=MAX_FRAME_BYTES + 1024
        )
        os.chmod(self._socket_path, 0o600)

    async def close(self) -> None:
        """Idempotent. After this no further frame is accepted."""
        self._closed = True
        server, self._server = self._server, None
        if server is not None:
            server.close()
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=2.0)
            except (asyncio.TimeoutError, Exception):
                pass
        try:
            self._socket_path.unlink()
        except OSError:
            pass
        self._changed.set()

    async def drain(self, seconds: float) -> None:
        """Bounded grace for frames already in flight (e.g. after the
        provider process exited)."""
        await asyncio.sleep(max(0.0, seconds))

    # -- transport ---------------------------------------------------------

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=CONNECTION_READ_TIMEOUT_SECONDS)
            except (asyncio.LimitOverrunError, ValueError):
                self._fail(FAILURE_LIMIT_EXCEEDED, "an event frame exceeded the size limit")
                return
            except asyncio.TimeoutError:
                return
            if not line:
                return
            self.feed_line(line)
        finally:
            writer.close()

    def feed_line(self, line: bytes) -> None:
        if self._closed:
            return
        if len(line) > MAX_FRAME_BYTES:
            self._fail(FAILURE_LIMIT_EXCEEDED, "an event frame exceeded the size limit")
            return
        try:
            frame = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            self._fail(FAILURE_MALFORMED_EVENT, "an event frame was not valid JSON")
            return
        if not isinstance(frame, dict):
            self._fail(FAILURE_MALFORMED_EVENT, "an event frame was not a JSON object")
            return
        self.feed(frame)

    # -- state machine -----------------------------------------------------

    def feed(self, frame: dict) -> None:
        """Process one decoded relay frame: `{"t": token, "e": hook_projection}`
        or `{"t": token, "x": "oversize", "n": hook_event_name}`."""
        if self._closed:
            return
        self._frames_total += 1
        if self._frames_total > MAX_FRAMES_TOTAL:
            self._fail(FAILURE_LIMIT_EXCEEDED, "too many event frames for one invocation")
            return
        if frame.get("t") != self._token:
            self.counters["bad_token"] += 1
            return
        if frame.get("x") == "oversize":
            # The relay forwards only a small allowlisted projection, so only
            # an event the turn text / completion depends on (or an
            # unparseable one) can still be oversized -- fatal, never
            # silently truncated.
            self._fail(FAILURE_LIMIT_EXCEEDED, f"a {frame.get('n') or 'hook'} event exceeded the size limit")
            return
        event = frame.get("e")
        if not isinstance(event, dict):
            self._fail(FAILURE_MALFORMED_EVENT, "an event frame carried no hook input object")
            return
        name = _as_str(event.get("hook_event_name"))
        if name is None:
            self._fail(FAILURE_MALFORMED_EVENT, "an event had no hook_event_name")
            return
        if event.get("session_id") != self._session_id:
            # The session id is assigned by the backend, never by the agent: a
            # foreign id (any event, `StopFailure` included) is dropped.
            self.counters["session_mismatch"] += 1
            return
        if self._sealed:
            # The turn was already accepted by path A; later events never
            # influence the outcome (R5 SS5.7 B.6).
            self.counters["late_after_stop"] += 1
            return
        if name == "StopFailure":
            self._on_stop_failure(event)
            self._changed.set()
            return
        if self._stop_failure is not None and name in ("MessageDisplay", "Stop"):
            # Late events after a failure are ignored (B.6); a `Stop` that
            # follows a `StopFailure` is a contradiction: failure wins.
            self.counters["late_after_failure"] += 1
            if name == "Stop":
                self.counters["stop_and_stop_failure_conflict"] += 1
            return
        prompt_id = _as_str(event.get("prompt_id"))
        if name == "UserPromptSubmit":
            self._on_user_prompt_submit(event, prompt_id)
        elif name in ("MessageDisplay", "Stop"):
            if self._prompt_id is None:
                self.counters["unbound_prompt_event"] += 1
                if name == "Stop" and self._unbound_stop_at is None:
                    self._unbound_stop_at = self._clock()
                    self._changed.set()
                return
            if prompt_id != self._prompt_id:
                self.counters["prompt_mismatch"] += 1
                return
        elif prompt_id is not None and self._prompt_id is not None and prompt_id != self._prompt_id:
            self.counters["prompt_mismatch"] += 1
            return
        self.counters["accepted"] += 1
        handler = _EVENT_HANDLERS.get(name)
        if handler is None:
            self.counters["unknown_event"] += 1
        else:
            handler(self, event)
        self._changed.set()

    def _fail(self, reason: str, detail: str) -> None:
        if self._failure is None:
            self._failure = TurnFailure(reason, detail)
        self._changed.set()

    def _on_session_start(self, event: dict) -> None:
        self._session_started = True

    def _on_user_prompt_submit(self, event: dict, prompt_id: str | None) -> None:
        if self._prompt_id is not None:
            # A repeated `UserPromptSubmit` carrying the bound prompt_id and an
            # empty prompt is the tool-result return (Q7): not a new turn.
            if prompt_id != self._prompt_id:
                self.counters["prompt_mismatch"] += 1
            return
        if prompt_id is None:
            self.counters["unbound_prompt_event"] += 1
            return
        digest = _as_str(event.get("prompt_digest"))
        if self._expected_prompt_digest is not None and digest != self._expected_prompt_digest:
            # The prompt did not arrive as delivered: never bind the turn.
            self.counters["prompt_digest_mismatch"] += 1
            return
        self._prompt_id = prompt_id

    def _on_message_display(self, event: dict) -> None:
        message_id = _as_str(event.get("message_id"))
        text = event.get("displayed_text")
        final = event.get("is_final")
        if message_id is None or not isinstance(text, str) or not isinstance(final, bool):
            self._fail(FAILURE_MALFORMED_EVENT, "a MessageDisplay event had an invalid shape")
            return
        message = self._messages.get(message_id)
        if message is None:
            if len(self._messages) >= MAX_MESSAGES_PER_TURN:
                self._fail(FAILURE_LIMIT_EXCEEDED, "too many assistant messages in one turn")
                return
            message = _Message(message_id=message_id, order=len(self._messages))
            self._messages[message_id] = message
        if message.final:
            if final and text != message.text:
                self._fail(
                    FAILURE_CONFLICTING_EVENT,
                    f"message {message_id} has more than one final payload with different content",
                )
            else:
                self.counters["duplicate"] += 1
            return
        # Cumulative text: the latest payload replaces the previous one, it is
        # never appended (no duplication).
        self._text_chars += max(0, len(text) - len(message.text))
        if self._text_chars > MAX_TURN_TEXT_CHARS:
            self._fail(FAILURE_LIMIT_EXCEEDED, "the assistant turn text exceeded the size limit")
            return
        message.text = text
        message.final = final

    def _record_activity(self, name: str, event: dict) -> None:
        # Activity is separately typed and carries no tool input/output: it
        # never becomes assistant prose.
        if len(self._activity) < MAX_ACTIVITY_RECORDS:
            self._activity.append(
                {
                    "event": name,
                    "tool": _as_str(event.get("tool_name")),
                    "tool_use_id": _as_str(event.get("tool_use_id")),
                }
            )

    def _on_pre_tool_use(self, event: dict) -> None:
        self._record_activity("PreToolUse", event)
        tool_use_id = _as_str(event.get("tool_use_id"))
        if tool_use_id is not None:
            self._pending_tools.add(tool_use_id)

    def _on_post_tool_use(self, event: dict) -> None:
        self._record_activity(str(event.get("hook_event_name")), event)
        tool_use_id = _as_str(event.get("tool_use_id"))
        if tool_use_id is not None:
            self._pending_tools.discard(tool_use_id)

    def _on_permission_request(self, event: dict) -> None:
        # The relay answers a static `deny`; the backend only counts it.
        self.counters["permission_denied"] += 1
        self._record_activity("PermissionRequest", event)

    def _on_stop(self, event: dict) -> None:
        background = event.get("background_tasks")
        if background is not None and not isinstance(background, (list, int)):
            self._fail(FAILURE_MALFORMED_EVENT, "Stop.background_tasks was malformed")
            return
        count = background if isinstance(background, int) and not isinstance(background, bool) else len(background or [])
        last = event.get("last_assistant_message")
        self._stop = {
            "last_assistant_message": last if isinstance(last, str) else None,
            "background_tasks": count,
            "transcript_path": _as_str(event.get("transcript_path")),
        }
        self._stop_at = self._clock()

    def _on_stop_failure(self, event: dict) -> None:
        """Path B correlation (R5 SS5.7 B.1): the session matches (checked by
        the caller). A missing / different `prompt_id` still fails the
        invocation (one turn per invocation): an erroneous binding can only
        fail the turn, never complete it, so it is safe; the mismatch is
        diagnostic only. `last_assistant_message` (the error text, Q18) is
        deliberately not read."""
        if self._stop_failure is not None:
            self.counters["duplicate"] += 1
            return
        prompt_id = _as_str(event.get("prompt_id"))
        if self._prompt_id is None or prompt_id != self._prompt_id:
            self.counters["stop_failure_prompt_mismatch"] += 1
        error = event.get("error")
        error_type = error if isinstance(error, str) and error in STOP_FAILURE_ERROR_TYPES else "unknown"
        details = event.get("error_details")
        details_text = details.strip()[:MAX_ERROR_DETAIL_CHARS] if isinstance(details, str) and details.strip() else None
        self._stop_failure = {"error_type": error_type, "error_details": details_text}
        if self._stop is not None:
            # Contradiction (both events for the turn): the failure wins.
            self.counters["stop_and_stop_failure_conflict"] += 1

    def _on_session_end(self, event: dict) -> None:
        self._session_ended = True

    # -- observation helpers ----------------------------------------------

    @property
    def session_started(self) -> bool:
        return self._session_started

    @property
    def prompt_bound(self) -> bool:
        return self._prompt_id is not None

    @property
    def prompt_id(self) -> str | None:
        return self._prompt_id

    @property
    def failure(self) -> TurnFailure | None:
        return self._failure

    @property
    def changed(self) -> asyncio.Event:
        return self._changed

    def terminal_failure(self) -> TurnFailure | None:
        """The failure that already decides the turn (path B has priority), or
        None."""
        return self._provider_failure() or self._failure

    def _provider_failure(self) -> ProviderTurnFailure | None:
        if self._stop_failure is None:
            return None
        return ProviderTurnFailure(self._stop_failure["error_type"], self._stop_failure["error_details"])

    async def wait_for_session_start(self, timeout: float) -> bool:
        """Bounded wait for `SessionStart` (the moment the input file may be
        written). Returns False on timeout or a failure."""
        deadline = self._clock() + timeout
        while not self._session_started:
            if self.terminal_failure() is not None:
                return False
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False
            self._changed.clear()
            if self._session_started:
                break
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass
        return True

    # -- barrier -----------------------------------------------------------

    def barrier_status(self) -> BarrierStatus:
        """R5 SS5.7 A (a)-(c): `Stop` for the bound prompt, the final payload of
        EVERY message started in the turn, no background work in flight, and
        `Stop.last_assistant_message` agreeing with the last collected message."""
        if self._prompt_id is None:
            return BarrierStatus(False, ("prompt_not_bound",))
        if self._stop is None:
            return BarrierStatus(False, ("stop",))
        if self._stop["background_tasks"]:
            return BarrierStatus(False, ("background_tasks",), deadline_bound=True)
        missing: list[str] = []
        ordered = sorted(self._messages.values(), key=lambda message: message.order)
        for message in ordered:
            if not message.final:
                missing.append(f"message_final:{message.message_id}")
        last = self._stop["last_assistant_message"]
        if last and last.strip():
            if not ordered:
                missing.append("last_message_not_received")
            elif not missing and ordered[-1].text.strip() != last.strip():
                missing.append("last_message_mismatch")
        return BarrierStatus(not missing, tuple(missing))

    async def wait_for_turn(self) -> QwenTurn:
        """Wait (evidence-driven, never an arbitrary sleep) until the turn is
        established by path A, or raise `TurnFailure` (path B or fail-closed).
        Bounded by the post-`Stop` grace window; background-work waits are
        bounded by the caller's deadline."""
        while True:
            self._raise_if_failed()
            status = self.barrier_status()
            if status.complete:
                return self._build_turn()
            timeout: float | None = None
            reference = self._stop_at if self._stop_at is not None else self._unbound_stop_at
            if reference is not None and not status.deadline_bound:
                remaining = reference + self._grace_seconds - self._clock()
                if remaining <= 0:
                    reason = FAILURE_PROMPT_UNBOUND if status.missing == ("prompt_not_bound",) else FAILURE_BARRIER
                    raise TurnFailure(
                        reason, "completion evidence was incomplete after Stop: " + ", ".join(status.missing)
                    )
                timeout = remaining
            self._changed.clear()
            # Re-check after clearing so a change between the evaluation and
            # the clear is never lost.
            if self._failure is not None or self._stop_failure is not None or self.barrier_status().complete:
                continue
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    def _raise_if_failed(self) -> None:
        # Path B has priority over everything, including a satisfied barrier.
        provider_failure = self._provider_failure()
        if provider_failure is not None:
            raise provider_failure
        if self._failure is not None:
            raise self._failure

    def evaluate_after_exit(self) -> QwenTurn:
        """The provider process ended: decide from the evidence already
        received (the caller drained in-flight frames first)."""
        self._raise_if_failed()
        status = self.barrier_status()
        if status.complete:
            return self._build_turn()
        raise TurnFailure(
            FAILURE_PROVIDER_EXITED,
            "the provider process ended before the turn completion evidence was established: "
            + ", ".join(status.missing),
        )

    def seal(self) -> None:
        """Accept the turn (path A). Called by the runner only AFTER the
        transcript persistence is verified: a `StopFailure` that arrived
        meanwhile still wins (R5 SS5.7 B.6) and raises here. Afterwards
        events no longer influence the outcome."""
        self._raise_if_failed()
        self._sealed = True

    def _build_turn(self) -> QwenTurn:
        ordered = sorted(self._messages.values(), key=lambda message: message.order)
        return QwenTurn(
            messages=tuple(message.text for message in ordered),
            activity=tuple(self._activity),
            stop=dict(self._stop or {}),
            transcript_path=(self._stop or {}).get("transcript_path"),
            diagnostics={
                "counters": dict(self.counters),
                "message_count": len(ordered),
                "pending_tools_at_completion": len(self._pending_tools),
                "session_ended": self._session_ended,
                "prompt_id": self._prompt_id,
                "stop_at": self._stop_at,
            },
        )


_EVENT_HANDLERS = {
    "SessionStart": QwenTurnReceiver._on_session_start,
    "UserPromptSubmit": lambda self, event: None,  # bound in feed() (needs prompt_id)
    "MessageDisplay": QwenTurnReceiver._on_message_display,
    "PreToolUse": QwenTurnReceiver._on_pre_tool_use,
    "PostToolUse": QwenTurnReceiver._on_post_tool_use,
    "PostToolUseFailure": QwenTurnReceiver._on_post_tool_use,
    "PermissionRequest": QwenTurnReceiver._on_permission_request,
    "Stop": QwenTurnReceiver._on_stop,
    "StopFailure": lambda self, event: None,  # handled in feed() (path B)
    "Notification": lambda self, event: None,
    "SessionEnd": QwenTurnReceiver._on_session_end,
}

HOOK_EVENT_NAMES = tuple(_EVENT_HANDLERS)


# -- transcript persistence verification (R5 SS5.7 A.d) -----------------------
#
# SECURITY. The transcript path arrives in a hook event, i.e. it is
# AGENT-INFLUENCED, and the transcript lives in the agent-WRITABLE agent-state.
# The backend therefore never turns it into a host pathname: it is parsed as a
# STRING into validated components (no `..`, no empty/`.` component, the fixed
# `<private .qwen dir>/projects/<project>/chats/<session>.jsonl` shape) and then
# opened component by component relative to a directory file descriptor that was
# pinned to the real `projects` directory BEFORE the agent process started
# (`qwen_native_launch.open_qwen_projects_root`). Every step uses `O_NOFOLLOW`,
# so a symlink -- planted, or swapped in concurrently -- is refused and can
# never redirect the read; no `Path.resolve()`, no pathname `open()`, no
# string-prefix authorization.

TRANSCRIPT_ROOT_COMPONENT = "projects"
TRANSCRIPT_CHATS_COMPONENT = "chats"
TRANSCRIPT_COMPONENT_COUNT = 4  # projects / <project> / chats / <session>.jsonl
MAX_TRANSCRIPT_COMPONENT_BYTES = 255

FAILURE_TRANSCRIPT_REJECTED = "transcript_path_rejected"
FAILURE_TRANSCRIPT_UNAVAILABLE = "transcript_unavailable"
FAILURE_TRANSCRIPT_INCOMPLETE = "transcript_incomplete"
FAILURE_TRANSCRIPT_BOUNDARY_LOST = "transcript_boundary_lost"


def parse_transcript_components(raw: str, logical_root: str) -> list[str]:
    """Validate the reported logical transcript path WITHOUT touching the
    filesystem. Returns `[projects, <project>, chats, <session>.jsonl]` or
    raises TurnFailure (`transcript_path_rejected`)."""
    prefix = logical_root.rstrip("/") + "/"
    if not isinstance(raw, str) or "\x00" in raw or not raw.startswith(prefix):
        raise TurnFailure(
            FAILURE_TRANSCRIPT_REJECTED, "the reported transcript path is outside the provider config directory"
        )
    components = raw[len(prefix) :].split("/")
    if (
        len(components) != TRANSCRIPT_COMPONENT_COUNT
        or components[0] != TRANSCRIPT_ROOT_COMPONENT
        or components[2] != TRANSCRIPT_CHATS_COMPONENT
        or any(
            component in ("", ".", "..") or len(component.encode("utf-8", "replace")) > MAX_TRANSCRIPT_COMPONENT_BYTES
            for component in components
        )
        or not components[-1].endswith(".jsonl")
        or len(components[-1]) <= len(".jsonl")
    ):
        raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the reported transcript path has an unexpected shape")
    return components


# Result classes of one read.
CLASS_VERIFIED = "verified"
CLASS_INCOMPLETE = "incomplete"
CLASS_DIFFERENT = "different"

# IMPLEMENTATION DETAIL limits: the polling window is the upper bound, not a
# pause (never larger than the Claude window, R5 SS5.7 A.d).
PERSISTENCE_WINDOW_SECONDS = 10.0
PERSISTENCE_POLL_INTERVAL_SECONDS = 0.075
TRANSCRIPT_WINDOW_MAX_BYTES = 16 * 1024 * 1024
MAX_PROJECT_DIRECTORIES = 1024
DIAGNOSTIC_RECORD_TYPES = 8

TAIL_EMPTY = "empty"
TAIL_COMPLETE = "complete"
TAIL_UNFINISHED = "unfinished"

_SAFE_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


@dataclass(frozen=True)
class _Record:
    """A conversational transcript record reduced to what classification needs.
    Never carries assistant text beyond the in-memory comparison."""

    kind: str  # "user_prompt" | "user_tool_result" | "assistant"
    text: str = ""
    last_block: str | None = None  # assistant: "text" | "tool_use"
    prompt_id: str | None = None


@dataclass(frozen=True)
class TranscriptBaseline:
    """State of the session transcript BEFORE the provider starts.
    `directory is None` = no transcript existed (fresh session)."""

    directory: str | None = None
    size: int = 0
    last_offset: int | None = None
    last_length: int | None = None
    last_digest: str | None = None
    tail_state: str = TAIL_EMPTY


@dataclass(frozen=True)
class TurnAssessment:
    cls: str
    diagnostics: dict


def _parts(entry: dict) -> list[dict]:
    message = entry.get("message")
    parts = message.get("parts") if isinstance(message, dict) else None
    return [part for part in parts if isinstance(part, dict)] if isinstance(parts, list) else []


def _parse_record(entry) -> _Record | None:
    """Reduce one decoded JSONL entry to a conversational record, or None for
    every non-conversational one (`system` records, unknown types, empty or
    thought-only assistant records)."""
    if not isinstance(entry, dict) or entry.get("isSidechain") is True:
        return None
    kind = entry.get("type")
    if kind == "tool_result":
        return _Record("user_tool_result")
    if kind not in ("user", "assistant"):
        return None
    parts = _parts(entry)
    texts = [
        part["text"]
        for part in parts
        if isinstance(part.get("text"), str) and part.get("thought") is not True and part["text"].strip()
    ]
    if kind == "user":
        if any("functionResponse" in part for part in parts):
            return _Record("user_tool_result")
        if not texts:
            return None
        return _Record("user_prompt", "\n".join(texts), prompt_id=_as_str(entry.get("promptId")))
    relevant = [
        "tool_use" if "functionCall" in part else "text"
        for part in parts
        if "functionCall" in part
        or (isinstance(part.get("text"), str) and part.get("thought") is not True and part["text"].strip())
    ]
    if not relevant:
        return None  # thought-only / empty: not a final answer
    return _Record("assistant", "".join(texts), last_block=relevant[-1])


def _iter_records(data: bytes) -> list[_Record]:
    records: list[_Record] = []
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        record = _parse_record(entry)
        if record is not None:
            records.append(record)
    return records


def classify_turn_window(
    records: list[_Record], *, prompt: str, prompt_id: str | None, final_text: str
) -> tuple[str, dict]:
    """Pure classifier over the records strictly after the baseline. The turn
    anchor is the first user prompt of the window: it must carry the bound
    `promptId`, or (when the record has no prompt id) the delivered text."""
    info: dict = {"anchor_found": False, "has_assistant_text": any(r.text for r in records if r.kind == "assistant")}
    anchor_index = next((i for i, record in enumerate(records) if record.kind == "user_prompt"), None)
    if anchor_index is None:
        info["reason"] = "no_anchor"
        return CLASS_INCOMPLETE, info
    anchor = records[anchor_index]
    if anchor.prompt_id is not None and prompt_id is not None:
        anchored = anchor.prompt_id == prompt_id
    else:
        anchored = normalize_prompt(anchor.text) == normalize_prompt(prompt)
    if not anchored:
        info["reason"] = "anchor_mismatch"
        return CLASS_INCOMPLETE, info
    info["anchor_found"] = True
    after = records[anchor_index + 1 :]
    last_user = max((i for i, record in enumerate(after) if record.kind != "assistant"), default=-1)
    group = after[last_user + 1 :]
    if not group:
        info["reason"] = "no_assistant_group"
        return CLASS_INCOMPLETE, info
    if group[-1].last_block == "tool_use":
        info["reason"] = "ends_with_tool_use"
        return CLASS_INCOMPLETE, info
    if not group[-1].text.strip():
        info["reason"] = "no_text"
        return CLASS_INCOMPLETE, info
    if group[-1].text.strip() == final_text.strip():
        return CLASS_VERIFIED, info
    info["reason"] = "text_differs"
    return CLASS_DIFFERENT, info


def _tail_record_types(records: list[_Record]) -> list[str]:
    return [record.kind for record in records[-DIAGNOSTIC_RECORD_TYPES:]]


def _classify_tail_state(records: list[_Record]) -> str:
    """Resume-time best-effort classification of an existing transcript's tail
    (R5 SS5.6): only an assistant text record at the end is a finished turn. A
    failed turn (a user record with no assistant answer) is `unfinished`."""
    if not records:
        return TAIL_EMPTY
    last = records[-1]
    if last.kind != "assistant" or last.last_block == "tool_use" or not last.text.strip():
        return TAIL_UNFINISHED
    return TAIL_COMPLETE


def _open_dir(parent_fd: int, name: str) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)


def _read_fd_range(file_fd: int, start: int, length: int) -> bytes:
    chunks: list[bytes] = []
    offset, remaining = start, length
    while remaining > 0:
        chunk = os.pread(file_fd, min(remaining, 1 << 20), offset)
        if not chunk:
            break
        chunks.append(chunk)
        offset += len(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def capture_transcript_baseline(projects_fd: int, session_id: str, *, resume: bool) -> TranscriptBaseline:
    """BEFORE the provider starts, through the pinned `projects` fd only
    (O_NOFOLLOW at every step, no host pathname): locate the session's
    `<project>/chats/<session_id>.jsonl` below exactly one project directory.

    * fresh session: the file must not exist -> else `transcript_boundary_lost`;
    * resume: size, the identity (offset/length/digest) of the last
      conversational record, and the tail classification. A missing file is a
      baseline with `directory=None` (the caller starts a fresh session)."""
    if _SAFE_SESSION_ID.fullmatch(session_id) is None or session_id in (".", ".."):
        raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the native session id is not a safe file name")
    file_name = f"{session_id}.jsonl"
    try:
        names = sorted(os.listdir(projects_fd))
    except OSError as exc:
        raise TurnFailure(FAILURE_TRANSCRIPT_UNAVAILABLE, "the transcript store cannot be listed") from exc
    if len(names) > MAX_PROJECT_DIRECTORIES:
        raise TurnFailure(FAILURE_TRANSCRIPT_BOUNDARY_LOST, "too many project directories to locate the transcript")
    found: list[tuple[str, int]] = []
    try:
        for name in names:
            try:
                project_fd = _open_dir(projects_fd, name)
            except OSError:
                continue  # a link / non-directory entry is never followed
            try:
                try:
                    chats_fd = _open_dir(project_fd, TRANSCRIPT_CHATS_COMPONENT)
                except OSError:
                    continue
                try:
                    file_fd = os.open(
                        file_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=chats_fd
                    )
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise TurnFailure(
                        FAILURE_TRANSCRIPT_REJECTED, "the session transcript is a link or unreadable"
                    ) from exc
                finally:
                    os.close(chats_fd)
            finally:
                os.close(project_fd)
            found.append((name, file_fd))
        if not found:
            return TranscriptBaseline()
        if len(found) > 1 or not resume:
            raise TurnFailure(
                FAILURE_TRANSCRIPT_BOUNDARY_LOST,
                "the session transcript already exists" if not resume else "the session transcript is ambiguous",
            )
        name, file_fd = found[0]
        status = os.fstat(file_fd)
        if not stat.S_ISREG(status.st_mode):
            raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the session transcript is not a regular file")
        size = status.st_size
        tail_start = max(0, size - TRANSCRIPT_TAIL_BYTES)
        data = _read_fd_range(file_fd, tail_start, size - tail_start)
        if tail_start > 0:
            cut = data.find(b"\n")
            if cut < 0:
                return TranscriptBaseline(directory=name, size=size, tail_state=TAIL_UNFINISHED)
            data, tail_start = data[cut + 1 :], tail_start + cut + 1
        last: tuple[int, int, bytes] | None = None
        offset = tail_start
        for raw in data.split(b"\n"):
            try:
                entry = json.loads(raw) if raw.strip() else None
            except ValueError:
                entry = None
            if _parse_record(entry) is not None:
                last = (offset, len(raw), raw)
            offset += len(raw) + 1
        return TranscriptBaseline(
            directory=name,
            size=size,
            last_offset=last[0] if last else None,
            last_length=last[1] if last else None,
            last_digest=hashlib.sha256(last[2]).hexdigest() if last else None,
            tail_state=_classify_tail_state(_iter_records(data)),
        )
    finally:
        for _name, file_fd in found:
            os.close(file_fd)


def read_transcript_window(
    projects_fd: int,
    components: list[str],
    baseline: TranscriptBaseline,
    *,
    _before_final_open=None,
) -> tuple[bytes, int]:
    """Open `components` (below `projects`) relative to the pinned directory fd
    with `O_NOFOLLOW` at every step and read the records strictly after the
    baseline. Returns `(window bytes, file size)`. Never follows a link; the
    file may only have GROWN since the baseline and its identifiable last
    pre-launch record must be unchanged, else `transcript_boundary_lost`."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    current = projects_fd
    opened: list[int] = []
    try:
        for name in components[1:-1]:
            try:
                current = os.open(name, directory_flags, dir_fd=current)
            except FileNotFoundError as exc:
                raise TurnFailure(FAILURE_TRANSCRIPT_UNAVAILABLE, "the transcript directory does not exist") from exc
            except OSError as exc:  # ELOOP (symlink), ENOTDIR, ...
                raise TurnFailure(
                    FAILURE_TRANSCRIPT_REJECTED, "the transcript directory is a link or not a directory"
                ) from exc
            opened.append(current)
        if _before_final_open is not None:
            _before_final_open()  # test seam: a concurrent substitution at open time
        try:
            file_fd = os.open(
                components[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=current
            )
        except FileNotFoundError as exc:
            raise TurnFailure(FAILURE_TRANSCRIPT_UNAVAILABLE, "the transcript file does not exist") from exc
        except OSError as exc:
            raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the transcript file is a link or unreadable") from exc
        opened.append(file_fd)
        status = os.fstat(file_fd)
        if not stat.S_ISREG(status.st_mode):
            raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the transcript is not a regular file")
        size = status.st_size
        if size < baseline.size:
            raise TurnFailure(
                FAILURE_TRANSCRIPT_BOUNDARY_LOST, "the transcript became shorter than its pre-launch baseline"
            )
        if baseline.last_offset is not None and baseline.last_length is not None:
            previous = _read_fd_range(file_fd, baseline.last_offset, baseline.last_length)
            if hashlib.sha256(previous).hexdigest() != baseline.last_digest:
                raise TurnFailure(FAILURE_TRANSCRIPT_BOUNDARY_LOST, "the last pre-launch transcript record changed")
        if size - baseline.size > TRANSCRIPT_WINDOW_MAX_BYTES:
            raise TurnFailure(FAILURE_TRANSCRIPT_BOUNDARY_LOST, "the turn window exceeds the read bound")
        return _read_fd_range(file_fd, baseline.size, size - baseline.size), size
    finally:
        for fd in opened:
            os.close(fd)


def assess_turn_persistence(
    turn: QwenTurn,
    projects_fd: int | None,
    logical_root: str,
    *,
    session_id: str,
    prompt: str,
    baseline: TranscriptBaseline,
    _after_validation=None,
    _before_final_open=None,
) -> TurnAssessment:
    """ONE blocking read + classification of the current turn's persisted
    evidence. Raises TurnFailure (no re-read) for an unsafe or missing path /
    root, or a lost turn boundary; otherwise returns VERIFIED / INCOMPLETE /
    DIFFERENT. There is no "nothing to check" success."""
    raw = turn.transcript_path
    if not raw:
        raise TurnFailure(FAILURE_TRANSCRIPT_UNAVAILABLE, "the provider reported no transcript path")
    components = parse_transcript_components(raw, logical_root)
    if projects_fd is None:
        raise TurnFailure(FAILURE_TRANSCRIPT_UNAVAILABLE, "no pinned transcript root is available")
    if components[-1] != f"{session_id}.jsonl" or (
        baseline.directory is not None and components[1] != baseline.directory
    ):
        raise TurnFailure(
            FAILURE_TRANSCRIPT_REJECTED, "the reported transcript is not this native session's transcript"
        )
    if _after_validation is not None:
        _after_validation()  # test seam: concurrent substitution after validation
    window, size = read_transcript_window(projects_fd, components, baseline, _before_final_open=_before_final_open)
    records = _iter_records(window)
    cls, info = classify_turn_window(
        records,
        prompt=prompt,
        prompt_id=turn.diagnostics.get("prompt_id"),
        final_text=turn.messages[-1] if turn.messages else "",
    )
    info.update(
        {
            "file_size": size,
            "window_bytes": len(window),
            "baseline_size": baseline.size,
            "tail_record_types": _tail_record_types(records),
        }
    )
    return TurnAssessment(cls, info)


@dataclass(frozen=True)
class PersistenceReport:
    """Bounded structural facts about the wait: no assistant text."""

    attempts: int
    elapsed_seconds: float
    window_seconds: float
    provider_alive: bool
    final_class: str
    verified_after_seconds: float | None
    file_changed_between_attempts: bool
    last: dict = field(default_factory=dict)


class PersistenceFailure(TurnFailure):
    """`transcript_incomplete` / `transcript_mismatch` after the window (or
    after the provider exited); carries the structural report. Only ever raised
    on path A."""

    def __init__(self, reason: str, detail: str, report: PersistenceReport) -> None:
        super().__init__(reason, detail)
        self.report = report


async def await_final_record(
    read_attempt: Callable[[], Awaitable[TurnAssessment]],
    *,
    provider_alive: Callable[[], bool],
    window_seconds: float = PERSISTENCE_WINDOW_SECONDS,
    interval_seconds: float = PERSISTENCE_POLL_INTERVAL_SECONDS,
    deadline_at: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    barrier_at: float | None = None,
) -> PersistenceReport:
    """Bounded polling for the current turn's final record.

    * returns at once on VERIFIED;
    * INCOMPLETE / DIFFERENT are re-read until the window (<= the invocation
      deadline) is exhausted, then `PersistenceFailure`;
    * `TurnFailure` from a read (rejected / unavailable / boundary lost) is NOT
      retried;
    * the provider exiting during the wait gets exactly one final read made
      after the exit was observed;
    * the invocation deadline expiring raises `asyncio.TimeoutError` (the
      caller maps it to the timeout outcome, never to a `transcript_*` one).
    Nothing is ever sent to the provider here."""
    started = clock()
    attempts = 0
    sizes: list[int] = []
    last_assessment: TurnAssessment | None = None

    def report(final_class: str, alive: bool, verified: bool) -> PersistenceReport:
        now = clock()
        return PersistenceReport(
            attempts=attempts,
            elapsed_seconds=round(now - started, 3),
            window_seconds=window_seconds,
            provider_alive=alive,
            final_class=final_class,
            verified_after_seconds=(
                round(now - (barrier_at if barrier_at is not None else started), 3) if verified else None
            ),
            file_changed_between_attempts=len(set(sizes)) > 1,
            last=dict(last_assessment.diagnostics if last_assessment else {}),
        )

    while True:
        alive_before = provider_alive()
        attempts += 1
        last_assessment = await read_attempt()
        size = last_assessment.diagnostics.get("file_size")
        if isinstance(size, int):
            sizes.append(size)
        if last_assessment.cls == CLASS_VERIFIED:
            return report(CLASS_VERIFIED, alive_before, True)
        now = clock()
        if deadline_at is not None and now >= deadline_at:
            raise asyncio.TimeoutError
        exhausted = not alive_before or now - started >= window_seconds
        if exhausted:
            reason = (
                FAILURE_TRANSCRIPT_MISMATCH if last_assessment.cls == CLASS_DIFFERENT else FAILURE_TRANSCRIPT_INCOMPLETE
            )
            detail = (
                "the provider transcript's final assistant record differs from the reconstructed turn"
                if reason == FAILURE_TRANSCRIPT_MISMATCH
                else "the current turn's final assistant record was not persisted: "
                + str(last_assessment.diagnostics.get("reason", "unknown"))
            )
            raise PersistenceFailure(reason, detail, report(last_assessment.cls, alive_before, False))
        pause = min(interval_seconds, window_seconds - (now - started))
        if deadline_at is not None:
            pause = min(pause, deadline_at - now)
        await sleep(max(0.0, pause))
