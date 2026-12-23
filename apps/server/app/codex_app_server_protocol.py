"""Codex `app-server` protocol client for the Codex `native_console` path
(docs/decisions/chat-console-unified-governed-execution-adr.md SS13).

Strict, typed JSON-RPC handling of exactly the subset CraftCore depends on:
`initialize`, `thread/start`, `thread/resume`, `thread/read`, `turn/start`,
`turn/interrupt` and the turn/item/settings notifications of ONE thread. The
`app-server` protocol is EXPERIMENTAL (ADR SS13 item 7), so every deviation from
the expected shape is a fail-closed `CodexProtocolError`, never a guess.

Governance model (ADR SS13 items 2, 5; SS16): the backend is the only client
that starts turns. The `app-server` authenticates connections only by the
capability token, so the PTY-hosted TUI is a second authenticated client that
is NOT technically prevented from issuing requests; what CraftCore does is

* never forward any input to that TUI (enforced in the runner),
* send explicit `approvalPolicy` + `sandboxPolicy` on EVERY `turn/start`,
* verify the effective policy of the thread and of every observed
  `thread/settings/updated`,
* treat any turn that the backend did not start, any additional user input and
  any queue/goal control activity on the thread as a governance violation
  (`TurnTracker`),
* reject every server-initiated request (approval, tool, permission, user
  input, elicitation, unknown) with a static error and record it.

Two protocol vocabularies exist and must not be confused: `thread/start` and
`thread/resume` take a sandbox MODE STRING (`"danger-full-access"`), while
`turn/start` takes a sandbox POLICY OBJECT (`{"type": "dangerFullAccess"}`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .codex_thread_history_validation import SchemaViolation, validate_thread

logger = logging.getLogger("ai_platform.codex_app_server_protocol")

# --- governance constants (headless-equivalent axis, ADR SS13 item 5) -------
# Inside the CraftCore bwrap boundary, exactly like the headless runner's
# `-s danger-full-access` (product_run_confinement._CODEX_ACCEPTED_SANDBOX):
# Codex's own nested sandbox cannot run in the outer user namespace, and no
# human approval is ever requested (only the canonical PEO approves).
APPROVAL_POLICY = "never"
THREAD_SANDBOX_MODE = "danger-full-access"  # thread/start, thread/resume: string
TURN_SANDBOX_POLICY: dict[str, Any] = {"type": "dangerFullAccess"}  # turn/start: object
EFFECTIVE_SANDBOX_TYPE = "dangerFullAccess"

MAX_FRAME_BYTES = 32 * 1024 * 1024
DEFAULT_REQUEST_TIMEOUT_SECONDS = 60.0
CAPABILITY_TOKEN_ENV = "CRAFTCORE_CODEX_REMOTE_TOKEN"

# Static refusal of EVERY server-initiated request (ADR SS13 item 5).
SERVER_REQUEST_REJECTION_CODE = -32000
SERVER_REQUEST_REJECTION_MESSAGE = (
    "Rejected by the CraftCore governed Codex policy: approvals, tools, permissions and user "
    "input are not available in a governed run; use the canonical PEO flow."
)

# Notifications that indicate another client is steering the thread.
CONTROL_PLANE_VIOLATION_METHODS = frozenset({"thread/queue/changed", "thread/goal/updated"})

REASON_MALFORMED_FRAME = "malformed_frame"
REASON_UNEXPECTED_RESPONSE = "unexpected_response"
REASON_RESPONSE_SHAPE = "response_shape"
REASON_REQUEST_ERROR = "request_error"
REASON_REQUEST_TIMEOUT = "request_timeout"
REASON_CONNECTION_CLOSED = "connection_closed"
REASON_POLICY_MISMATCH = "policy_mismatch"
REASON_FOREIGN_TURN = "foreign_turn"
REASON_UNEXPECTED_INPUT = "unexpected_user_input"
REASON_CONTROL_PLANE = "control_plane_activity"
REASON_DUPLICATE_ITEM = "duplicate_item"
REASON_TURN_FAILED = "turn_failed"
REASON_TURN_INTERRUPTED = "turn_interrupted"
REASON_PERSISTENCE = "persistence_unverified"

#: Reasons that mean "someone other than the backend acted on the thread".
GOVERNANCE_VIOLATION_REASONS = frozenset(
    {REASON_POLICY_MISMATCH, REASON_FOREIGN_TURN, REASON_UNEXPECTED_INPUT, REASON_CONTROL_PLANE}
)


class CodexProtocolError(Exception):
    """Fail-closed protocol / governance failure (never a successful Run)."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail

    @property
    def is_governance_violation(self) -> bool:
        return self.reason in GOVERNANCE_VIOLATION_REASONS


# --- frames ------------------------------------------------------------------


@dataclass(frozen=True)
class Response:
    id: int
    result: Any = None
    error: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ServerRequest:
    id: int | str
    method: str


@dataclass(frozen=True)
class Notification:
    method: str
    params: Mapping[str, Any]


def classify_frame(raw: str | bytes) -> Response | ServerRequest | Notification:
    """Strict JSON-RPC frame classification. Anything that is not exactly a
    response, a server request or a notification is a protocol error."""
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise CodexProtocolError(REASON_MALFORMED_FRAME, f"frame is not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CodexProtocolError(REASON_MALFORMED_FRAME, "frame is not a JSON object")
    has_id = "id" in data
    method = data.get("method")
    if method is not None and not isinstance(method, str):
        raise CodexProtocolError(REASON_MALFORMED_FRAME, "method is not a string")
    if method is None:
        if not has_id or not isinstance(data["id"], int) or isinstance(data["id"], bool):
            raise CodexProtocolError(REASON_MALFORMED_FRAME, "response without an integer id")
        has_result, has_error = "result" in data, "error" in data
        if has_result == has_error:
            raise CodexProtocolError(REASON_MALFORMED_FRAME, "response must carry exactly one of result/error")
        error = data["error"] if has_error else None
        if has_error and not isinstance(error, dict):
            raise CodexProtocolError(REASON_MALFORMED_FRAME, "error is not an object")
        return Response(id=data["id"], result=data.get("result"), error=error)
    if has_id:
        request_id = data["id"]
        if isinstance(request_id, bool) or not isinstance(request_id, (int, str)):
            raise CodexProtocolError(REASON_MALFORMED_FRAME, "server request id must be an integer or string")
        return ServerRequest(id=request_id, method=method)
    params = data.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise CodexProtocolError(REASON_MALFORMED_FRAME, f"notification '{method}' params is not an object")
    return Notification(method=method, params=params)


# --- typed responses -----------------------------------------------------------


def _require(mapping: Any, key: str, kind: type | tuple, where: str):
    if not isinstance(mapping, dict) or key not in mapping:
        raise CodexProtocolError(REASON_RESPONSE_SHAPE, f"{where}: missing '{key}'")
    value = mapping[key]
    if isinstance(value, bool) and kind is not bool:
        raise CodexProtocolError(REASON_RESPONSE_SHAPE, f"{where}: '{key}' has the wrong type")
    if not isinstance(value, kind):
        raise CodexProtocolError(REASON_RESPONSE_SHAPE, f"{where}: '{key}' has the wrong type")
    return value


def verify_effective_policy(approval_policy: Any, sandbox: Any, *, where: str) -> None:
    """Fail closed unless the EFFECTIVE policy is exactly the governed one."""
    if approval_policy != APPROVAL_POLICY:
        raise CodexProtocolError(
            REASON_POLICY_MISMATCH, f"{where}: effective approvalPolicy is {approval_policy!r}, expected 'never'"
        )
    sandbox_type = sandbox.get("type") if isinstance(sandbox, dict) else None
    if sandbox_type != EFFECTIVE_SANDBOX_TYPE:
        raise CodexProtocolError(
            REASON_POLICY_MISMATCH, f"{where}: effective sandbox is {sandbox!r}, expected {EFFECTIVE_SANDBOX_TYPE}"
        )


@dataclass(frozen=True)
class ThreadInfo:
    thread_id: str
    model: str | None
    # `instructionSources` of the thread/start|resume response (paths of the
    # instruction files the provider loaded for this thread), or None when the
    # installed version does not report it.
    instruction_sources: tuple[str, ...] | None = None


def parse_thread_response(result: Any, *, method: str, expected_thread_id: str | None = None) -> ThreadInfo:
    thread = _require(result, "thread", dict, method)
    thread_id = _require(thread, "id", str, f"{method}.thread")
    if not thread_id:
        raise CodexProtocolError(REASON_RESPONSE_SHAPE, f"{method}: empty thread id")
    if expected_thread_id is not None and thread_id != expected_thread_id:
        raise CodexProtocolError(
            REASON_RESPONSE_SHAPE, f"{method}: returned thread {thread_id!r}, requested {expected_thread_id!r}"
        )
    verify_effective_policy(result.get("approvalPolicy"), result.get("sandbox"), where=method)
    model = result.get("model")
    sources = result.get("instructionSources")
    return ThreadInfo(
        thread_id=thread_id,
        model=model if isinstance(model, str) else None,
        instruction_sources=(
            tuple(item for item in sources if isinstance(item, str)) if isinstance(sources, list) else None
        ),
    )


def parse_turn_start_response(result: Any) -> str:
    turn = _require(result, "turn", dict, "turn/start")
    turn_id = _require(turn, "id", str, "turn/start.turn")
    if not turn_id:
        raise CodexProtocolError(REASON_RESPONSE_SHAPE, "turn/start: empty turn id")
    return turn_id


# --- turn tracking -----------------------------------------------------------


@dataclass(frozen=True)
class AgentMessage:
    item_id: str
    text: str


@dataclass(frozen=True)
class TurnOutcome:
    turn_id: str
    status: str  # completed | failed | interrupted
    messages: tuple[AgentMessage, ...]
    error_message: str | None = None


@dataclass
class _TurnState:
    started: bool = False
    user_messages: int = 0
    messages: list[AgentMessage] = field(default_factory=list)
    completed_status: str | None = None
    error_message: str | None = None


class TurnTracker:
    """State machine over the notifications of ONE thread and ONE backend-
    started turn. Pure (no I/O): `feed()` is called for every notification and
    raises nothing -- a violation is recorded in `failure` and wakes `wait()`.

    Identity rules (the backend is the only authorised turn source):
    * the backend announces the request with `begin_turn_request()` and adopts
      the id from the `turn/start` response with `adopt_turn()`;
    * notifications that arrive BEFORE the response are buffered per turn id;
      at adoption every buffered turn other than the adopted one is foreign;
    * afterwards any turn-scoped notification of another turn is foreign;
    * more than one `userMessage` item in the turn means extra input was
      steered into it; `thread/queue/changed` / `thread/goal/updated` mean the
      thread is being controlled by someone else.
    """

    def __init__(self, thread_id: str, *, on_diagnostic: Callable[[str], None] | None = None) -> None:
        self.thread_id = thread_id
        self._turns: dict[str, _TurnState] = {}
        self._our_turn_id: str | None = None
        self._request_open = False
        self._armed = False
        self._done: asyncio.Future[TurnOutcome] = asyncio.get_running_loop().create_future()
        self.failure: CodexProtocolError | None = None
        self.counters: dict[str, int] = {}
        self.last_error_text: str | None = None
        self._diagnostic = on_diagnostic or (lambda _text: None)

    # -- control -----------------------------------------------------------
    def arm(self) -> None:
        """From now on `thread/settings/updated` must carry the governed policy
        (called right after the thread response was verified)."""
        self._armed = True

    def begin_turn_request(self) -> None:
        self._request_open = True

    @property
    def our_turn_id(self) -> str | None:
        return self._our_turn_id

    def adopt_turn(self, turn_id: str) -> None:
        self._request_open = False
        self._our_turn_id = turn_id
        foreign = sorted(tid for tid in self._turns if tid != turn_id)
        if foreign:
            self._fail(REASON_FOREIGN_TURN, f"turn(s) {foreign} were active on the thread but the backend started {turn_id}")
            return
        self._evaluate()

    def fail_external(self, error: CodexProtocolError) -> None:
        self._fail(error.reason, error.detail)

    async def wait(self) -> TurnOutcome:
        return await asyncio.shield(self._done)

    # -- feed --------------------------------------------------------------
    def feed(self, note: Notification) -> None:
        self.counters[note.method] = self.counters.get(note.method, 0) + 1
        if self._done.done():
            return
        params = note.params
        if note.method == "thread/settings/updated":
            if params.get("threadId") == self.thread_id and self._armed:
                settings = params.get("threadSettings")
                settings = settings if isinstance(settings, dict) else {}
                try:
                    verify_effective_policy(
                        settings.get("approvalPolicy"), settings.get("sandboxPolicy"), where="thread/settings/updated"
                    )
                except CodexProtocolError as error:
                    self._fail(error.reason, error.detail)
            return
        if note.method in CONTROL_PLANE_VIOLATION_METHODS:
            if params.get("threadId") in (None, self.thread_id):
                self._fail(REASON_CONTROL_PLANE, f"'{note.method}' was observed on the governed thread")
            return
        if note.method == "error":
            if params.get("threadId") in (None, self.thread_id):
                error = params.get("error")
                if isinstance(error, dict) and isinstance(error.get("message"), str):
                    self.last_error_text = error["message"][:500]
            return
        if note.method not in ("turn/started", "turn/completed", "item/completed"):
            return
        if params.get("threadId") != self.thread_id:
            return  # another thread (not subscribed state for this run)
        turn_id = self._turn_id_of(note)
        if turn_id is None:
            self._fail("malformed_notification", f"'{note.method}' carries no turn id")
            return
        if self._our_turn_id is not None and turn_id != self._our_turn_id:
            self._fail(REASON_FOREIGN_TURN, f"'{note.method}' for turn {turn_id}; the backend started {self._our_turn_id}")
            return
        state = self._turns.setdefault(turn_id, _TurnState())
        if note.method == "turn/started":
            state.started = True
        elif note.method == "item/completed":
            self._feed_item(turn_id, state, params.get("item"))
        else:
            turn = params.get("turn")
            status = turn.get("status") if isinstance(turn, dict) else None
            if status not in ("completed", "failed", "interrupted"):
                self._fail("malformed_notification", f"turn/completed has an unexpected status {status!r}")
                return
            state.completed_status = status
            err = turn.get("error") if isinstance(turn, dict) else None
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                state.error_message = err["message"][:1000]
        if not self._done.done():
            self._evaluate()

    @staticmethod
    def _turn_id_of(note: Notification) -> str | None:
        params = note.params
        if note.method == "item/completed":
            value = params.get("turnId")
        else:
            turn = params.get("turn")
            value = turn.get("id") if isinstance(turn, dict) else None
        return value if isinstance(value, str) and value else None

    def _feed_item(self, turn_id: str, state: _TurnState, item: Any) -> None:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            self._fail("malformed_notification", "item/completed carries no typed item")
            return
        kind = item["type"]
        if kind == "userMessage":
            state.user_messages += 1
            if state.user_messages > 1:
                self._fail(REASON_UNEXPECTED_INPUT, f"turn {turn_id} received user input beyond the backend's prompt")
        elif kind == "agentMessage":
            item_id, text = item.get("id"), item.get("text")
            if not isinstance(item_id, str) or not item_id or not isinstance(text, str):
                self._fail("malformed_notification", "agentMessage item without string id/text")
                return
            if any(existing.item_id == item_id for existing in state.messages):
                self._fail(REASON_DUPLICATE_ITEM, f"agentMessage {item_id} was completed twice")
                return
            state.messages.append(AgentMessage(item_id=item_id, text=text))

    # -- completion --------------------------------------------------------
    def _evaluate(self) -> None:
        if self._done.done() or self._our_turn_id is None:
            return
        state = self._turns.get(self._our_turn_id)
        if state is None or state.completed_status is None:
            return
        if state.completed_status == "completed" and not state.started:
            # turn/completed without turn/started would mean we lost events.
            self._fail("malformed_notification", "turn completed without a turn/started notification")
            return
        self._done.set_result(
            TurnOutcome(
                turn_id=self._our_turn_id,
                status=state.completed_status,
                messages=tuple(state.messages),
                error_message=state.error_message or (self.last_error_text if state.completed_status != "completed" else None),
            )
        )

    def _fail(self, reason: str, detail: str) -> None:
        if self.failure is None:
            self.failure = CodexProtocolError(reason, detail)
        if not self._done.done():
            self._done.set_exception(self.failure)
            self._done.exception()  # mark retrieved; wait() re-raises it


# --- client ------------------------------------------------------------------


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class CodexAppServerClient:
    """One authenticated loopback WebSocket connection to the per-Run
    `app-server`. Every server-initiated request is rejected statically."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        on_notification: Callable[[Notification], None] | None = None,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._url = url
        self._token = token
        self._on_notification = on_notification or (lambda _note: None)
        self._request_timeout = request_timeout_seconds
        self._ws: Any = None
        self._reader: asyncio.Task | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self.rejected_requests: list[str] = []
        self.protocol_error: CodexProtocolError | None = None
        self.closed = asyncio.Event()

    async def connect(self, *, timeout_seconds: float, retry_interval_seconds: float = 0.1) -> None:
        import websockets  # transitive dependency of uvicorn[standard]

        deadline = asyncio.get_running_loop().time() + timeout_seconds
        last: Exception | None = None
        while True:
            try:
                self._ws = await websockets.connect(
                    self._url,
                    additional_headers={"Authorization": f"Bearer {self._token}"},
                    max_size=MAX_FRAME_BYTES,
                    ping_interval=None,
                    open_timeout=5,
                )
                break
            except Exception as exc:  # noqa: BLE001 -- server not listening yet
                last = exc
                if asyncio.get_running_loop().time() >= deadline:
                    raise CodexProtocolError(REASON_CONNECTION_CLOSED, f"app-server did not accept a connection: {last}") from exc
                await asyncio.sleep(retry_interval_seconds)
        self._reader = asyncio.ensure_future(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                frame = classify_frame(raw)
                if isinstance(frame, Response):
                    future = self._pending.pop(frame.id, None)
                    if future is None:
                        raise CodexProtocolError(REASON_UNEXPECTED_RESPONSE, f"response for unknown request id {frame.id}")
                    if not future.done():
                        future.set_result(frame)
                elif isinstance(frame, ServerRequest):
                    self.rejected_requests.append(frame.method)
                    await self._ws.send(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": frame.id,
                                "error": {
                                    "code": SERVER_REQUEST_REJECTION_CODE,
                                    "message": SERVER_REQUEST_REJECTION_MESSAGE,
                                },
                            }
                        )
                    )
                else:
                    self._on_notification(frame)
        except CodexProtocolError as error:
            self.protocol_error = error
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- connection lost / transport error
            self.protocol_error = CodexProtocolError(REASON_CONNECTION_CLOSED, f"{type(exc).__name__}: {exc}")
        finally:
            if self.protocol_error is None:
                self.protocol_error = CodexProtocolError(REASON_CONNECTION_CLOSED, "app-server closed the connection")
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(self.protocol_error)
                    future.exception()
            self._pending.clear()
            self.closed.set()

    async def request(self, method: str, params: Mapping[str, Any], *, timeout_seconds: float | None = None) -> Any:
        if self._ws is None or self.closed.is_set():
            raise self.protocol_error or CodexProtocolError(REASON_CONNECTION_CLOSED, "not connected")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}))
            response: Response = await asyncio.wait_for(future, timeout_seconds or self._request_timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise CodexProtocolError(REASON_REQUEST_TIMEOUT, f"'{method}' got no response") from exc
        except CodexProtocolError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._pending.pop(request_id, None)
            raise CodexProtocolError(REASON_CONNECTION_CLOSED, f"'{method}' failed: {type(exc).__name__}: {exc}") from exc
        if response.error is not None:
            message = response.error.get("message")
            raise CodexProtocolError(REASON_REQUEST_ERROR, f"'{method}' was refused: {message if isinstance(message, str) else response.error!r}")
        return response.result

    # -- the typed operations the backend uses ------------------------------
    async def initialize(self) -> None:
        result = await self.request(
            "initialize",
            {
                "clientInfo": {"name": "craftcore-backend", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        if not isinstance(result, dict):
            raise CodexProtocolError(REASON_RESPONSE_SHAPE, "initialize: result is not an object")

    async def thread_start(
        self,
        *,
        cwd: str,
        model: str | None = None,
        developer_instructions: str | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> ThreadInfo:
        params: dict[str, Any] = {
            "cwd": cwd,
            "approvalPolicy": APPROVAL_POLICY,
            "sandbox": THREAD_SANDBOX_MODE,
            "ephemeral": False,
        }
        if model is not None:
            params["model"] = model
        # SIS ADR SS19.3: the complete Stable Instruction Set as the thread's
        # native developer state, and the thread config that disables the
        # provider's own project-doc loading. Sent only when given, so a
        # `conversation_legacy` thread/start is byte-identical to before.
        if developer_instructions is not None:
            params["developerInstructions"] = developer_instructions
        if config is not None:
            params["config"] = dict(config)
        return parse_thread_response(await self.request("thread/start", params), method="thread/start")

    async def thread_resume(
        self,
        *,
        thread_id: str,
        cwd: str,
        model: str | None = None,
        developer_instructions: str | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> ThreadInfo:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "cwd": cwd,
            "approvalPolicy": APPROVAL_POLICY,
            "sandbox": THREAD_SANDBOX_MODE,
        }
        if model is not None:
            params["model"] = model
        # SIS ADR SS19.3 (I3): on every resume of a native_system thread the
        # SAME bytes as at thread/start. The provider silently ignores a changed
        # value, so the host-side identity check -- not this call -- is the guard.
        if developer_instructions is not None:
            params["developerInstructions"] = developer_instructions
        if config is not None:
            params["config"] = dict(config)
        return parse_thread_response(
            await self.request("thread/resume", params), method="thread/resume", expected_thread_id=thread_id
        )

    async def turn_start(
        self, *, thread_id: str, text: str, cwd: str, model: str | None = None, effort: str | None = None
    ) -> str:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text, "text_elements": []}],
            "approvalPolicy": APPROVAL_POLICY,
            "sandboxPolicy": dict(TURN_SANDBOX_POLICY),
            "cwd": cwd,
        }
        if model is not None:
            params["model"] = model
        if effort is not None:
            params["effort"] = effort
        return parse_turn_start_response(await self.request("turn/start", params))

    async def turn_interrupt(self, *, thread_id: str, turn_id: str) -> None:
        await self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout_seconds=5.0)

    async def read_turn_messages(self, *, thread_id: str, turn_id: str) -> tuple[str, tuple[AgentMessage, ...]]:
        """Rollout-backed read of one turn: (status, agentMessage items)."""
        result = await self.request("thread/read", {"threadId": thread_id, "includeTurns": True})
        thread = _require(result, "thread", dict, "thread/read")
        returned_id = _require(thread, "id", str, "thread/read.thread")
        if not returned_id or returned_id != thread_id:
            raise CodexProtocolError(REASON_PERSISTENCE, f"thread/read returned thread {returned_id!r}, expected {thread_id!r}")
        # The WHOLE Thread (every Turn, every ThreadItem variant -- the target turn
        # and all others) must satisfy the pinned protocol schema.
        try:
            validate_thread(thread)
        except SchemaViolation as violation:
            raise CodexProtocolError(REASON_RESPONSE_SHAPE, f"thread/read does not match the pinned protocol schema: {violation}") from violation
        turns = _require(thread, "turns", list, "thread/read.thread")
        # Strict (Turn: id/items/status required; AgentMessageThreadItem: id/text/type
        # required; `text` may legitimately be the empty string): every turn and every
        # item is validated, nothing is silently skipped.
        matches = []
        for turn in turns:
            turn_key = _require(turn, "id", str, "thread/read.turn")
            if turn_key == turn_id:
                matches.append(turn)
        if len(matches) > 1:
            raise CodexProtocolError(REASON_PERSISTENCE, f"turn {turn_id} appears {len(matches)} times in the thread history")
        if matches:
            turn = matches[0]
            status = _require(turn, "status", str, "thread/read.turn")
            items = _require(turn, "items", list, "thread/read.turn")
            messages: list[AgentMessage] = []
            for item in items:
                kind = _require(item, "type", str, "thread/read.turn.item")
                if kind != "agentMessage":
                    continue
                item_id = _require(item, "id", str, "thread/read.agentMessage")
                text = _require(item, "text", str, "thread/read.agentMessage")
                if not item_id:
                    raise CodexProtocolError(REASON_RESPONSE_SHAPE, "thread/read.agentMessage: empty id")
                if any(existing.item_id == item_id for existing in messages):
                    raise CodexProtocolError(REASON_PERSISTENCE, f"agentMessage {item_id} appears twice in the persisted turn")
                messages.append(AgentMessage(item_id=item_id, text=text))
            return status, tuple(messages)
        raise CodexProtocolError(REASON_PERSISTENCE, f"turn {turn_id} is not present in the thread history")

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await asyncio.wait_for(ws.close(), timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        reader, self._reader = self._reader, None
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


# --- protocol fingerprint (ADR SS13 item 7) ------------------------------------

#: Client requests the backend sends.
#: SIS ADR SS19.3: thread config supplied on every native_system thread/start and
#: thread/resume -- disables the provider's automatic project-doc (`AGENTS.md`)
#: loading, so the platform AGENTS.md arrives only inside the SIS, once and whole.
NATIVE_SIS_THREAD_CONFIG: Mapping[str, Any] = {"project_doc_max_bytes": 0}
#: Thread params a native_system Run depends on; a missing one is
#: `instruction_delivery_unavailable` (never a silent skip, ADR SS19.3).
NATIVE_SIS_REQUIRED_THREAD_PARAMS = ("developerInstructions", "config")

USED_CLIENT_METHODS = ("initialize", "thread/start", "thread/resume", "thread/read", "turn/start", "turn/interrupt")
#: Params definitions (and the properties of each that the backend sets).
_USED_PARAMS: dict[str, tuple[str, ...]] = {
    "ThreadStartParams": (
        "approvalPolicy", "sandbox", "cwd", "model", "ephemeral", "developerInstructions", "config",
    ),
    "ThreadResumeParams": (
        "threadId", "approvalPolicy", "sandbox", "cwd", "model", "developerInstructions", "config",
    ),
    "TurnStartParams": ("threadId", "input", "approvalPolicy", "sandboxPolicy", "cwd", "model", "effort"),
    "TurnInterruptParams": ("threadId", "turnId"),
    "ThreadReadParams": ("threadId", "includeTurns"),
}
_USED_DEFINITIONS = ("SandboxPolicy", "SandboxMode", "AskForApproval", "TurnStatus")
_USED_NOTIFICATIONS = ("turn/started", "turn/completed", "item/completed", "thread/settings/updated")


def protocol_fingerprint(bundle: Mapping[str, Any], client_request: Mapping[str, Any], server_request: Mapping[str, Any], server_notification: Mapping[str, Any]) -> str:
    """SHA-256 over exactly the protocol surface CraftCore depends on, taken
    from the schema the installed CLI generates for itself
    (`codex app-server generate-json-schema --experimental`). Drift in any
    of it disables the path for NEW Runs."""
    definitions = bundle.get("definitions", bundle)

    def methods(root: Mapping[str, Any]) -> list[str]:
        out = []
        for option in root.get("oneOf", []):
            enum = option.get("properties", {}).get("method", {}).get("enum")
            if enum:
                out.append(enum[0])
        return sorted(out)

    client_methods = methods(client_request)
    surface = {
        "client_methods_used": {name: (name in client_methods) for name in USED_CLIENT_METHODS},
        "server_request_methods": methods(server_request),
        "notifications_used": {name: (name in methods(server_notification)) for name in _USED_NOTIFICATIONS},
        "params": {
            name: {prop: definitions.get(name, {}).get("properties", {}).get(prop) for prop in props}
            | {"required": definitions.get(name, {}).get("required")}
            for name, props in _USED_PARAMS.items()
        },
        "definitions": {name: definitions.get(name) for name in _USED_DEFINITIONS},
        "notification_params": {
            name: definitions.get(name)
            for name in ("TurnStartedNotification", "TurnCompletedNotification", "ItemCompletedNotification", "ThreadSettingsUpdatedNotification")
        },
    }
    canonical = json.dumps(surface, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
