"""Backend-owned structured event path for one Claude Code `native_console`
invocation (docs/decisions/chat-console-unified-governed-execution-adr.md
SS12.6-SS12.8, SS16.3, SS16.4).

The interactive Claude process runs hooks (a CraftCore-owned relay command
configured through a read-only `--settings` file); each hook delivers its JSON
input to a per-invocation unix socket owned by this backend process. This
module is the receiver, the per-invocation state machine, the reconstruction
of the complete ordered logical assistant turn from `MessageDisplay` batches,
and the bounded completion barrier.

Trust model (ADR SS16.2): provider events are EVIDENCE/OUTPUT only. Nothing
here (or derived from here) owns or authorizes Run identity, execution_path,
the accepted native session id, SIS/governance identity, PEO approval,
settlement, the finalizer or cancellation. The receiver only produces the
turn text for the existing Reconciled Turn Text / RCC / finalizer pipeline,
or a typed fail-closed failure.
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

logger = logging.getLogger("ai_platform.claude_native_events")

# IMPLEMENTATION DETAIL limits (ADR SS29).
MAX_FRAME_BYTES = 256 * 1024
MAX_MESSAGES_PER_TURN = 256
MAX_DELTAS_PER_MESSAGE = 4096
MAX_TURN_TEXT_CHARS = 2_000_000
MAX_ACTIVITY_RECORDS = 500
MAX_FRAMES_TOTAL = 20_000
CONNECTION_READ_TIMEOUT_SECONDS = 5.0
# Bounded wait for missing completion evidence after `Stop` was observed
# (the final `MessageDisplay` batch may arrive after `Stop`, ADR SS12.7).
DEFAULT_BARRIER_GRACE_SECONDS = 10.0
TRANSCRIPT_TAIL_BYTES = 512 * 1024

FAILURE_PROVIDER_ERROR = "provider_error"
FAILURE_MALFORMED_EVENT = "malformed_event_frame"
FAILURE_CONFLICTING_EVENT = "conflicting_event"
FAILURE_LIMIT_EXCEEDED = "event_limit_exceeded"
FAILURE_BARRIER = "completion_barrier_unsatisfied"
FAILURE_TRANSCRIPT_MISMATCH = "transcript_mismatch"
FAILURE_PROVIDER_EXITED = "provider_exited_before_completion"


class TurnFailure(Exception):
    """A typed fail-closed outcome: the backend could not establish a valid
    canonical completion state (ADR SS12.7)."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass
class _Message:
    message_id: str
    turn_id: str | None
    order: int
    deltas: dict[int, str] = field(default_factory=dict)
    final_index: int | None = None

    @property
    def complete(self) -> bool:
        return self.final_index is not None and set(self.deltas) == set(range(self.final_index + 1))

    @property
    def text(self) -> str:
        return "".join(self.deltas[index] for index in sorted(self.deltas))


@dataclass(frozen=True)
class ClaudeTurn:
    """The complete ordered logical assistant turn (ADR SS17.1): ordered
    message texts, separately typed activity, and diagnostics."""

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


class ClaudeTurnReceiver:
    """Receiver + state machine for one invocation (one Claude process, one
    prompt). All state mutation happens on the asyncio loop thread."""

    def __init__(
        self,
        *,
        socket_path: Path,
        token: str,
        session_id: str,
        grace_seconds: float = DEFAULT_BARRIER_GRACE_SECONDS,
        clock=time.monotonic,
    ) -> None:
        self._socket_path = socket_path
        self._token = token
        self._session_id = session_id
        self._grace_seconds = grace_seconds
        self._clock = clock
        self._server: asyncio.AbstractServer | None = None
        self._changed = asyncio.Event()
        self._closed = False
        self._failure: TurnFailure | None = None
        self._frames_total = 0
        self._prompt_id: str | None = None
        self._prompt_submitted = False
        self._messages: dict[str, _Message] = {}
        self._activity: list[dict] = []
        self._pending_tools: set[str] = set()
        self._stop: dict | None = None
        self._stop_at: float | None = None
        self._stop_failure: dict | None = None
        self._session_ended = False
        self._turn_ids: list[str] = []
        self._text_chars = 0
        self.counters: dict[str, int] = {
            "accepted": 0,
            "duplicate": 0,
            "bad_token": 0,
            "session_mismatch": 0,
            "prompt_mismatch": 0,
            "unknown_event": 0,
            "permission_denied": 0,
            "subagent_message_ignored": 0,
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
        """Process one decoded relay frame: `{"t": token, "e": hook_input}`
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
            # unparseable one) can still be oversized -- that is fatal; it is
            # never silently truncated.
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
            # ADR SS16.4: the session id is assigned/accepted by the backend,
            # never by the agent. A foreign id is dropped and counted.
            self.counters["session_mismatch"] += 1
            return
        prompt_id = _as_str(event.get("prompt_id"))
        if prompt_id is not None:
            if self._prompt_id is None:
                self._prompt_id = prompt_id
            elif prompt_id != self._prompt_id:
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
        pass

    def _on_user_prompt_submit(self, event: dict) -> None:
        self._prompt_submitted = True

    def _on_message_display(self, event: dict) -> None:
        if _as_str(event.get("agent_id")) is not None:
            # Text displayed by a subagent is not the main assistant turn.
            self.counters["subagent_message_ignored"] += 1
            return
        message_id = _as_str(event.get("message_id"))
        index = event.get("index")
        delta = event.get("delta", "")
        final = event.get("final")
        if (
            message_id is None
            or not isinstance(index, int)
            or isinstance(index, bool)
            or index < 0
            or not isinstance(delta, str)
            or not isinstance(final, bool)
        ):
            self._fail(FAILURE_MALFORMED_EVENT, "a MessageDisplay event had an invalid shape")
            return
        message = self._messages.get(message_id)
        if message is None:
            if len(self._messages) >= MAX_MESSAGES_PER_TURN:
                self._fail(FAILURE_LIMIT_EXCEEDED, "too many assistant messages in one turn")
                return
            turn_id = _as_str(event.get("turn_id"))
            message = _Message(message_id=message_id, turn_id=turn_id, order=len(self._messages))
            self._messages[message_id] = message
            if turn_id is not None and turn_id not in self._turn_ids:
                self._turn_ids.append(turn_id)
        if index in message.deltas:
            if message.deltas[index] == delta and (message.final_index == index) == final:
                self.counters["duplicate"] += 1
                return
            self._fail(
                FAILURE_CONFLICTING_EVENT,
                f"message {message_id} index {index} was delivered twice with different content",
            )
            return
        if len(message.deltas) >= MAX_DELTAS_PER_MESSAGE:
            self._fail(FAILURE_LIMIT_EXCEEDED, "too many delta batches in one assistant message")
            return
        if final:
            if message.final_index is not None:
                self._fail(FAILURE_CONFLICTING_EVENT, f"message {message_id} has more than one final batch")
                return
            if any(existing > index for existing in message.deltas):
                self._fail(FAILURE_CONFLICTING_EVENT, f"message {message_id} has a batch after its final batch")
                return
            message.final_index = index
        elif message.final_index is not None and index > message.final_index:
            self._fail(FAILURE_CONFLICTING_EVENT, f"message {message_id} has a batch after its final batch")
            return
        self._text_chars += len(delta)
        if self._text_chars > MAX_TURN_TEXT_CHARS:
            self._fail(FAILURE_LIMIT_EXCEEDED, "the assistant turn text exceeded the size limit")
            return
        message.deltas[index] = delta

    def _record_activity(self, name: str, event: dict) -> None:
        # Activity is separately typed and deliberately carries no tool
        # input/output content: it never becomes assistant prose (ADR SS12.9).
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

    def _on_post_tool_batch(self, event: dict) -> None:
        self._record_activity("PostToolBatch", event)

    def _on_permission_request(self, event: dict) -> None:
        # The relay answers `deny` statically (ADR SS12.10); the backend only
        # counts it.
        self.counters["permission_denied"] += 1
        self._record_activity("PermissionRequest", event)

    def _on_stop(self, event: dict) -> None:
        background = event.get("background_tasks")
        if background is not None and not isinstance(background, list):
            self._fail(FAILURE_MALFORMED_EVENT, "Stop.background_tasks was not a list")
            return
        last = event.get("last_assistant_message")
        self._stop = {
            "last_assistant_message": last if isinstance(last, str) else None,
            "background_tasks": len(background or []),
            "transcript_path": _as_str(event.get("transcript_path")),
        }
        self._stop_at = self._clock()

    def _on_stop_failure(self, event: dict) -> None:
        self._stop_failure = {
            "error": event.get("error") if isinstance(event.get("error"), (str, dict)) else None,
            "error_details": event.get("error_details"),
            "last_assistant_message": event.get("last_assistant_message"),
        }

    def _on_session_end(self, event: dict) -> None:
        self._session_ended = True

    # -- barrier -----------------------------------------------------------

    def barrier_status(self) -> BarrierStatus:
        """ADR SS12.7 (a)-(c): Stop observed for this prompt, every message
        started in the turn has its `final` batch with contiguous indexes,
        no background work in flight, and Stop's last message agrees with the
        reconstructed last message."""
        if self._stop is None:
            return BarrierStatus(False, ("stop",))
        if self._stop["background_tasks"]:
            return BarrierStatus(False, ("background_tasks",), deadline_bound=True)
        missing: list[str] = []
        ordered = sorted(self._messages.values(), key=lambda message: message.order)
        for message in ordered:
            if not message.complete:
                missing.append(f"message_final:{message.message_id}")
        last = self._stop["last_assistant_message"]
        if last and last.strip():
            if not ordered:
                missing.append("last_message_not_received")
            elif not missing and ordered[-1].text.strip() != last.strip():
                missing.append("last_message_mismatch")
        return BarrierStatus(not missing, tuple(missing))

    async def wait_for_turn(self) -> ClaudeTurn:
        """Wait (evidence-driven, never an arbitrary sleep) until the turn is
        established, or raise `TurnFailure`. Bounded by the post-`Stop` grace
        window; background-work waits are bounded by the caller's deadline."""
        while True:
            if self._failure is not None:
                raise self._failure
            if self._stop_failure is not None:
                raise TurnFailure(FAILURE_PROVIDER_ERROR, _describe_stop_failure(self._stop_failure))
            status = self.barrier_status()
            if status.complete:
                return self._build_turn()
            timeout: float | None = None
            if self._stop_at is not None and not status.deadline_bound:
                remaining = self._stop_at + self._grace_seconds - self._clock()
                if remaining <= 0:
                    raise TurnFailure(
                        FAILURE_BARRIER,
                        "completion evidence was incomplete after Stop: " + ", ".join(status.missing),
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

    def evaluate_after_exit(self) -> ClaudeTurn:
        """The provider process ended: decide from the evidence already
        received (the caller drained in-flight frames first)."""
        if self._failure is not None:
            raise self._failure
        if self._stop_failure is not None:
            raise TurnFailure(FAILURE_PROVIDER_ERROR, _describe_stop_failure(self._stop_failure))
        status = self.barrier_status()
        if status.complete:
            return self._build_turn()
        raise TurnFailure(
            FAILURE_PROVIDER_EXITED,
            "the provider process ended before the turn completion evidence was established: "
            + ", ".join(status.missing),
        )

    def _build_turn(self) -> ClaudeTurn:
        ordered = sorted(self._messages.values(), key=lambda message: message.order)
        return ClaudeTurn(
            messages=tuple(message.text for message in ordered),
            activity=tuple(self._activity),
            stop=dict(self._stop or {}),
            transcript_path=(self._stop or {}).get("transcript_path"),
            diagnostics={
                "counters": dict(self.counters),
                "message_count": len(ordered),
                "turn_ids": list(self._turn_ids),
                "pending_tools_at_completion": len(self._pending_tools),
                "session_ended": self._session_ended,
                # Revision 2.6 (SS12a.3 p. 4, SS12a.4): the hook-side prompt id
                # (an extra anchor condition when the transcript record
                # carries one) and the Stop observation time (same monotonic
                # clock as the runner) for the Stop -> VERIFIED distribution.
                "prompt_id": self._prompt_id,
                "stop_at": self._stop_at,
            },
        )

    @property
    def failure(self) -> TurnFailure | None:
        return self._failure

    @property
    def changed(self) -> asyncio.Event:
        return self._changed


def _describe_stop_failure(info: dict) -> str:
    error = info.get("error")
    details = info.get("error_details")
    parts = [str(error)] if error else []
    if details:
        parts.append(str(details))
    return "Claude reported a turn error" + (": " + "; ".join(parts) if parts else ".")


_EVENT_HANDLERS = {
    "SessionStart": ClaudeTurnReceiver._on_session_start,
    "UserPromptSubmit": ClaudeTurnReceiver._on_user_prompt_submit,
    "MessageDisplay": ClaudeTurnReceiver._on_message_display,
    "PreToolUse": ClaudeTurnReceiver._on_pre_tool_use,
    "PostToolUse": ClaudeTurnReceiver._on_post_tool_use,
    "PostToolUseFailure": ClaudeTurnReceiver._on_post_tool_use,
    "PostToolBatch": ClaudeTurnReceiver._on_post_tool_batch,
    "PermissionRequest": ClaudeTurnReceiver._on_permission_request,
    "Stop": ClaudeTurnReceiver._on_stop,
    "StopFailure": ClaudeTurnReceiver._on_stop_failure,
    "SessionEnd": ClaudeTurnReceiver._on_session_end,
}

HOOK_EVENT_NAMES = tuple(_EVENT_HANDLERS)


# -- transcript persistence verification (ADR SS12a, Revision 2.6) -----------
#
# SECURITY. The transcript path arrives in a hook event, i.e. it is
# AGENT-INFLUENCED, and the transcript lives in the agent-WRITABLE agent-state.
# The backend therefore never turns it into a host pathname: it is parsed as a
# STRING into validated components (no `..`, no empty/`.` component, a fixed
# `<private config dir>/projects/.../<name>.jsonl` shape) and then opened
# component by component relative to a directory file descriptor that was
# pinned to the real `projects` directory BEFORE the agent process started
# (`claude_native_launch.open_claude_projects_root`). Every step uses
# `O_NOFOLLOW`, so a symlink -- planted, or swapped in concurrently at any
# moment, including `<agent-state>/.claude` itself -- is refused and can never
# redirect the read; no `Path.resolve()`, no pathname `open()`, no string-prefix
# authorization. Nothing outside the pinned directory tree is ever opened.

TRANSCRIPT_ROOT_COMPONENT = "projects"
MAX_TRANSCRIPT_PATH_COMPONENTS = 8
MAX_TRANSCRIPT_COMPONENT_BYTES = 255

FAILURE_TRANSCRIPT_REJECTED = "transcript_path_rejected"
FAILURE_TRANSCRIPT_UNAVAILABLE = "transcript_unavailable"
FAILURE_TRANSCRIPT_INCOMPLETE = "transcript_incomplete"
FAILURE_TRANSCRIPT_BOUNDARY_LOST = "transcript_boundary_lost"


def parse_transcript_components(raw: str, logical_root: str) -> list[str]:
    """Validate the reported logical transcript path WITHOUT touching the
    filesystem. Returns the components below the logical config dir
    (`projects`, ..., `<name>.jsonl`) or raises TurnFailure."""
    prefix = logical_root.rstrip("/") + "/"
    if not isinstance(raw, str) or "\x00" in raw or not raw.startswith(prefix):
        raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the reported transcript path is outside the provider config directory")
    components = raw[len(prefix) :].split("/")
    if (
        len(components) < 3
        or len(components) > MAX_TRANSCRIPT_PATH_COMPONENTS
        or components[0] != TRANSCRIPT_ROOT_COMPONENT
        or any(
            component in ("", ".", "..") or len(component.encode("utf-8", "replace")) > MAX_TRANSCRIPT_COMPONENT_BYTES
            for component in components
        )
        or not components[-1].endswith(".jsonl")
        or len(components[-1]) <= len(".jsonl")
    ):
        raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the reported transcript path has an unexpected shape")
    return components




# -- Revision 2.6 (ADR SS12a.3): turn-scoped persistence verification ----------
#
# `Stop` / the last `MessageDisplay` batch are COMPLETION SIGNALS, not proof the
# provider has durably written the turn's final assistant record. After the
# barrier the backend waits (provider still alive, nothing sent to it) for the
# CURRENT turn's final assistant record to appear in the provider JSONL. The
# transcript is never the source of the answer text (SS12a.3 p. 1-2): it only
# confirms that the reconstructed final message is persisted.

# Result classes of one read (SS12a.3 p. 5).
CLASS_VERIFIED = "verified"
CLASS_INCOMPLETE = "incomplete"
CLASS_DIFFERENT = "different"

# IMPLEMENTATION DETAIL limits (SS29): the polling window is the ADR's upper
# bound, not a pause; the interval lies in the ADR's 50-100 ms band.
PERSISTENCE_WINDOW_SECONDS = 10.0
PERSISTENCE_POLL_INTERVAL_SECONDS = 0.075
# The turn window (records after the pre-launch baseline) is read in full so
# the anchor cannot be cut off; a bound keeps the blocking read finite.
TRANSCRIPT_WINDOW_MAX_BYTES = 16 * 1024 * 1024
MAX_PROJECT_DIRECTORIES = 1024
DIAGNOSTIC_RECORD_TYPES = 8

TAIL_EMPTY = "empty"
TAIL_COMPLETE = "complete"
TAIL_UNFINISHED = "unfinished"
TAIL_SYNTHETIC = "synthetic"

_SAFE_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SYNTHETIC_MODEL = "<synthetic>"
_SYNTHETIC_TEXT = "no response requested."


@dataclass(frozen=True)
class _Record:
    """A conversational transcript record reduced to what classification
    needs. Never carries assistant text beyond the in-memory comparison."""

    kind: str  # "user_prompt" | "user_tool_result" | "assistant"
    texts: tuple[str, ...] = ()
    last_block: str | None = None  # assistant: type of its last content block
    prompt_id: str | None = None


@dataclass(frozen=True)
class TranscriptBaseline:
    """State of the session transcript BEFORE the provider starts (SS12a.3
    p. 4). `directory is None` = no transcript existed (fresh session)."""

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


def _normalize_prompt(text: str) -> str:
    """The bounded, symmetric normalization of SS12a.3 p. 4 (both sides)."""
    return text.replace("\r\n", "\n").replace("\x00", "\ufffd").strip()


def _parse_record(entry) -> _Record | None:
    """Reduce one decoded JSONL entry to a conversational record, or None for
    every non-conversational one (attachments, modes, metadata, unknown types,
    sidechain/meta/synthetic records, thinking-only assistant records)."""
    if not isinstance(entry, dict) or entry.get("isSidechain") is True or entry.get("isMeta") is True:
        return None
    kind = entry.get("type")
    message = entry.get("message")
    if kind not in ("user", "assistant") or not isinstance(message, dict):
        return None
    content = message.get("content")
    if kind == "user":
        prompt_id = _as_str(entry.get("promptId")) or _as_str(entry.get("prompt_id"))
        if isinstance(content, str):
            return _Record("user_prompt", (content,), prompt_id=prompt_id) if content.strip() else None
        if not isinstance(content, list):
            return None
        if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
            return _Record("user_tool_result")
        texts = tuple(
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
        if not any(t.strip() for t in texts):
            return None
        return _Record("user_prompt", ("\n".join(texts),), prompt_id=prompt_id)
    if message.get("model") == _SYNTHETIC_MODEL or entry.get("isApiErrorMessage") is True:
        return None
    if not isinstance(content, list):
        return None
    texts = [
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and block["text"].strip()
    ]
    block_types = [block.get("type") for block in content if isinstance(block, dict)]
    relevant = [t for t in block_types if t in ("text", "tool_use")]
    if not relevant:
        return None  # thinking-only / empty: not a final answer, class unchanged
    if texts and all(text.strip().lower() == _SYNTHETIC_TEXT for text in texts) and "tool_use" not in block_types:
        return None
    return _Record("assistant", tuple(texts), last_block=relevant[-1])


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
    """Pure classifier (SS12a.3 p. 4-5) over the records strictly after the
    baseline. `message.id` / `stop_reason` are deliberately not used (U10)."""
    info: dict = {"anchor_found": False, "has_assistant_text": any(r.texts for r in records if r.kind == "assistant")}
    anchor_index = next((i for i, record in enumerate(records) if record.kind == "user_prompt"), None)
    if anchor_index is None:
        info["reason"] = "no_anchor"
        return CLASS_INCOMPLETE, info
    anchor = records[anchor_index]
    if _normalize_prompt(anchor.texts[0]) != _normalize_prompt(prompt) or (
        anchor.prompt_id is not None and prompt_id is not None and anchor.prompt_id != prompt_id
    ):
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
    texts = [text for record in group for text in record.texts]
    if not texts:
        info["reason"] = "no_text"
        return CLASS_INCOMPLETE, info
    if texts[-1].strip() == final_text.strip():
        return CLASS_VERIFIED, info
    info["reason"] = "text_differs"
    return CLASS_DIFFERENT, info


def _tail_record_types(records: list[_Record]) -> list[str]:
    return [record.kind for record in records[-DIAGNOSTIC_RECORD_TYPES:]]


def _classify_tail_state(records: list[_Record]) -> str:
    """Resume-time best-effort classification of an existing transcript's tail
    (SS12a.3 p. 9): only an assistant text group at the end is a finished turn."""
    if not records:
        return TAIL_EMPTY
    last = records[-1]
    if last.kind != "assistant" or last.last_block == "tool_use" or not last.texts:
        return TAIL_UNFINISHED
    return TAIL_COMPLETE


def _synthetic_tail(data: bytes) -> bool:
    """True when the last conversational line is a provider-synthetic record
    (`_parse_record` drops those, so it is detected on the raw lines)."""
    for raw in reversed(data.splitlines()):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") not in ("user", "assistant") or entry.get("isSidechain") is True:
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        if entry.get("type") == "assistant":
            content = message.get("content")
            texts = (
                [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                if isinstance(content, list)
                else []
            )
            return message.get("model") == _SYNTHETIC_MODEL or (
                bool(texts) and all(isinstance(t, str) and t.strip().lower() == _SYNTHETIC_TEXT for t in texts)
            )
        return False
    return False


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
    """BEFORE the provider starts (SS12a.3 p. 4), through the pinned `projects`
    fd only (O_NOFOLLOW at every step, no host pathname): locate the session's
    `<session_id>.jsonl` below exactly one project directory and fix its state.

    * fresh session: the file must not exist -> else `transcript_boundary_lost`
      (fail closed before the provider is started);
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
                directory_fd = _open_dir(projects_fd, name)
            except OSError:
                continue  # a link / non-directory entry is never followed
            try:
                file_fd = os.open(file_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory_fd)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the session transcript is a link or unreadable") from exc
            finally:
                os.close(directory_fd)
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
        tail_state = TAIL_SYNTHETIC if _synthetic_tail(data) else _classify_tail_state(_iter_records(data))
        return TranscriptBaseline(
            directory=name,
            size=size,
            last_offset=last[0] if last else None,
            last_length=last[1] if last else None,
            last_digest=hashlib.sha256(last[2]).hexdigest() if last else None,
            tail_state=tail_state,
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
            raise TurnFailure(FAILURE_TRANSCRIPT_BOUNDARY_LOST, "the transcript became shorter than its pre-launch baseline")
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
    turn: ClaudeTurn,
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
    evidence (SS12a.3 p. 4-5). Raises TurnFailure (no re-read) for an unsafe or
    missing path / root, or a lost turn boundary; otherwise returns
    VERIFIED / INCOMPLETE / DIFFERENT. There is no "nothing to check" success."""
    raw = turn.transcript_path
    if not raw:
        raise TurnFailure(FAILURE_TRANSCRIPT_UNAVAILABLE, "the provider reported no transcript path")
    components = parse_transcript_components(raw, logical_root)
    if projects_fd is None:
        raise TurnFailure(FAILURE_TRANSCRIPT_UNAVAILABLE, "no pinned transcript root is available")
    if components[-1] != f"{session_id}.jsonl" or (
        baseline.directory is not None and components[1:-1] != [baseline.directory]
    ):
        raise TurnFailure(FAILURE_TRANSCRIPT_REJECTED, "the reported transcript is not this native session's transcript")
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
    """Bounded structural facts about the wait (SS12a.4): no assistant text."""

    attempts: int
    elapsed_seconds: float
    window_seconds: float
    provider_alive: bool
    final_class: str
    first_read_after_seconds: float | None
    verified_after_seconds: float | None
    file_changed_between_attempts: bool
    last: dict


class PersistenceFailure(TurnFailure):
    """`transcript_incomplete` / `transcript_mismatch` after the window (or
    after the provider exited); carries the structural report."""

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
    """Bounded polling for the current turn's final record (SS12a.3 p. 6-7).

    * returns at once on VERIFIED (a record that is already there costs no
      wait); the only sleep is the poll interval inside this loop;
    * INCOMPLETE / DIFFERENT are re-read until the window (<= the invocation
      deadline) is exhausted, then `PersistenceFailure`;
    * `TurnFailure` from a read (rejected / unavailable / boundary lost) is
      NOT retried;
    * the provider exiting during the wait gets exactly one final read made
      after the exit was observed;
    * the invocation deadline expiring raises `asyncio.TimeoutError` (the
      caller maps it to the timeout outcome, not to a `transcript_*` one);
      cancellation propagates out of the `sleep`/read awaits.
    Nothing is ever sent to the provider here."""
    started = clock()
    attempts = 0
    sizes: list[int] = []
    first_read: float | None = None
    last_assessment: TurnAssessment | None = None

    def report(final_class: str, alive: bool, verified: bool) -> PersistenceReport:
        now = clock()
        return PersistenceReport(
            attempts=attempts,
            elapsed_seconds=round(now - started, 3),
            window_seconds=window_seconds,
            provider_alive=alive,
            final_class=final_class,
            first_read_after_seconds=first_read,
            verified_after_seconds=round(now - (barrier_at if barrier_at is not None else started), 3) if verified else None,
            file_changed_between_attempts=len(set(sizes)) > 1,
            last=dict((last_assessment.diagnostics if last_assessment else {})),
        )

    while True:
        alive_before = provider_alive()
        attempts += 1
        if first_read is None:
            first_read = round(clock() - (barrier_at if barrier_at is not None else started), 3)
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
            reason = FAILURE_TRANSCRIPT_MISMATCH if last_assessment.cls == CLASS_DIFFERENT else FAILURE_TRANSCRIPT_INCOMPLETE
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
