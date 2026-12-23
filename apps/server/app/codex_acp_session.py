from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from .agent_interaction_history_store import (
    AgentInteractionHistoryStore,
    agent_interaction_history_store,
)
from .codex_acp_events import (
    AGENT_INTERACTION_SUBJECT_TYPE,
    AgentInteractionDecision,
    AgentInteractionRequestedEvent,
    AgentInteractionResolvedEvent,
    AgentInteractionSessionEndedEvent,
    AgentInteractionSessionStartedEvent,
    CodexAcpDecisionResponse,
    CodexAcpSessionResponse,
)
from .event_bus import EventBus, default_event_bus
from .product_run_confinement import (
    ProductRunConfinementError,
    confine_provider_launch,
    path_is_readable_in_confinement,
)


logger = logging.getLogger("ai_platform.codex_acp_session")
DEFAULT_START_TIMEOUT_SECONDS = 20.0
PROCESS_TERMINATION_TIMEOUT_SECONDS = 5.0
MAX_PENDING_REQUESTS_PER_SESSION = 10

# Agent Interaction session absolute max lifetime: a hard ceiling on how
# long a running session may stay open after its own "session_started"
# message, regardless of how many (or how few) permission requests occur
# in the meantime. Deliberately NOT an idle timeout -- a pending
# permission request or ordinary bridge activity never resets or extends
# it. Default is 1800s (30 minutes), matching the Chat Execution Timeout
# Policy's default rather than PTY Runtime's 18000s: an Agent Interaction
# session is one bounded Agent Task (a single prompt-driven turn), not an
# open-ended interactive shell, so a much shorter ceiling fits its actual
# shape. Mirrors RUNTIME_SESSION_TIMEOUT_SECONDS in terminal_sessions.py
# in spirit, not in value.
AGENT_INTERACTION_SESSION_TIMEOUT_SECONDS_ENV = "AGENT_INTERACTION_SESSION_TIMEOUT_SECONDS"
DEFAULT_AGENT_INTERACTION_SESSION_TIMEOUT_SECONDS = 1800.0
AGENT_INTERACTION_SESSION_TIMEOUT_SECONDS = float(
    os.getenv(
        AGENT_INTERACTION_SESSION_TIMEOUT_SECONDS_ENV,
        str(DEFAULT_AGENT_INTERACTION_SESSION_TIMEOUT_SECONDS),
    )
)
DECISION_EVENT_VALUES = {
    "allow_once": "allowed_once",
    "allow_always": "allowed_for_session",
    "reject_once": "rejected",
}


class CodexAcpSessionError(RuntimeError):
    pass


class CodexAcpSessionNotFoundError(CodexAcpSessionError):
    pass


class CodexAcpSessionConflictError(CodexAcpSessionError):
    pass


@dataclass
class _PendingRequest:
    """Everything Execution History Foundation Phase 1F needs to persist
    once this request is resolved -- the allowed option ids (existing
    behavior) plus the bounded command/cwd/reason fields the interaction
    itself carried, which would otherwise be discarded once the
    AgentInteractionRequestedEvent is published.
    """

    allowed_options: set[str]
    command: str | None
    cwd: str | None
    reason: str | None


@dataclass
class _SessionState:
    session_id: str
    project_id: str
    workspace_id: str
    workspace_path: str
    process: asyncio.subprocess.Process
    status: str = "starting"
    pending_requests: dict[str, _PendingRequest] = field(default_factory=dict)
    started: asyncio.Future[None] | None = None
    lifecycle_task: asyncio.Task[None] | None = None
    lifetime_task: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    lifetime_expired: bool = False
    ended: bool = False
    # Execution History Foundation Phase 1F: when this session's process
    # was spawned -- always set (dataclass construction happens only
    # after asyncio.create_subprocess_exec succeeds in start()), so it is
    # available as `started_at` even for a session that fails before the
    # ACP handshake (session_started) ever completes.
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class CodexAcpSessionManager:
    """Owns one supervised Node ACP bridge process per Codex session."""

    def __init__(
        self,
        *,
        bridge_command: list[str] | None = None,
        event_bus: EventBus = default_event_bus,
        history_store: AgentInteractionHistoryStore = agent_interaction_history_store,
        start_timeout_seconds: float = DEFAULT_START_TIMEOUT_SECONDS,
        session_lifetime_seconds: float = AGENT_INTERACTION_SESSION_TIMEOUT_SECONDS,
    ) -> None:
        self._bridge_command = bridge_command
        self._event_bus = event_bus
        self._history_store = history_store
        self._start_timeout_seconds = start_timeout_seconds
        self._session_lifetime_seconds = session_lifetime_seconds
        self._sessions: dict[str, _SessionState] = {}

    async def start(
        self,
        *,
        project_id: str,
        workspace_id: str,
        workspace_path: str,
        prompt: str,
    ) -> CodexAcpSessionResponse:
        cwd = Path(workspace_path).expanduser().resolve()
        if not cwd.is_dir():
            raise CodexAcpSessionError("Workspace does not exist.")

        command = self._resolve_bridge_command()
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # SS12.5 / SS13.5 (M2, M3): the Codex ACP session/bridge is a
        # CraftCore-managed native provider launch path -- it MUST go
        # through the common confinement boundary or fail closed. It no
        # longer inherits the backend environment via `os.environ.copy()`;
        # the launcher builds an explicit allowlist environment. The bridge
        # (Node) spawns the real `codex` process as a descendant, which
        # therefore inherits the same namespace + empty capability set
        # (S6). Only the provider-configuration inputs the bridge needs are
        # supplied.
        acp_base_env: dict[str, str] = {
            "INITIAL_AGENT_MODE": "read-only",
            "NO_BROWSER": "1",
        }
        codex_command = os.environ.get("CODEX_PATH") or shutil.which(
            os.environ.get("CODEX_COMMAND", "codex")
        )
        if codex_command:
            acp_base_env["CODEX_PATH"] = str(Path(codex_command).expanduser().resolve())
        node_command = os.environ.get("CODEX_ACP_NODE_COMMAND")
        if node_command:
            acp_base_env["CODEX_ACP_NODE_COMMAND"] = node_command

        try:
            launch = confine_provider_launch(
                command,
                workspace_path=cwd,
                provider="codex",
                base_env={**dict(os.environ), **acp_base_env},
            )
        except ProductRunConfinementError as exc:
            raise CodexAcpSessionError(
                f"Failed to establish Product Run confinement for the Codex ACP "
                f"session: {exc}"
            ) from exc

        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # SS12.5 / SS13 / SS21 / SS24.3b (M2): the resolved ACP bridge entry
        # point and the Node runtime live inside the CraftCore repository
        # tree, which the accepted confinement profile masks (`--tmpfs`,
        # SS13). Stage 0 ships no external read-only runtime view of the
        # bridge, so once confinement is active the bridge is not visible to
        # its own launch. Rather than attempt an unusable spawn/handshake,
        # the Codex ACP Product Run path fails closed here --
        # deterministically, before the spawn -- exactly as SS12.5/SS21/
        # SS24.3b permit ("изолирован или выключен, никогда без изоляции").
        # There is no unconfined fallback. If an operator later provisions a
        # bridge view outside every protected tree and points
        # `CODEX_ACP_BRIDGE_ENTRY` at it, this check passes and the ACP path
        # is confined normally with no code change. The explicit
        # `bridge_command` seam (tests) bypasses this by construction.
        if self._bridge_command is None and launch.confinement is not None:
            for entry in (command[0], command[-1]):
                candidate = Path(entry)
                if candidate.is_absolute() and not path_is_readable_in_confinement(
                    candidate, launch.confinement
                ):
                    raise CodexAcpSessionError(
                        "Codex ACP Product Run is unavailable under Stage 0 "
                        f"confinement: the ACP bridge runtime ('{candidate}') is "
                        "inside a masked CraftCore tree and no external bridge "
                        "view is provisioned. This path fails closed with no "
                        "unconfined fallback (ADR SS12.5 / SS21 / SS24.3b). Set "
                        "CODEX_ACP_BRIDGE_ENTRY to a bridge view outside every "
                        "protected CraftCore tree to enable confined ACP runs."
                    )

        try:
            process = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise CodexAcpSessionError(f"Failed to start Codex ACP bridge: {exc}") from exc

        loop = asyncio.get_running_loop()
        session_id = str(uuid4())
        state = _SessionState(
            session_id=session_id,
            project_id=project_id,
            workspace_id=workspace_id,
            workspace_path=str(cwd),
            process=process,
            started=loop.create_future(),
        )
        self._sessions[session_id] = state
        state.lifecycle_task = asyncio.create_task(self._run_lifecycle(state))

        try:
            await self._write_message(
                state,
                {"type": "start", "workspace_path": str(cwd), "prompt": prompt},
            )
            await asyncio.wait_for(asyncio.shield(state.started), timeout=self._start_timeout_seconds)
        except (asyncio.TimeoutError, CodexAcpSessionError) as exc:
            await self._terminate_process(state)
            if state.lifecycle_task is not None:
                await asyncio.shield(state.lifecycle_task)
            if state.started is not None and state.started.done() and not state.started.cancelled():
                state.started.exception()
            detail = "Codex ACP bridge did not start in time." if isinstance(exc, asyncio.TimeoutError) else str(exc)
            raise CodexAcpSessionError(detail) from exc
        except asyncio.CancelledError:
            state.cancel_requested = True
            await asyncio.shield(self._terminate_process(state))
            if state.lifecycle_task is not None:
                await asyncio.shield(state.lifecycle_task)
            raise

        return CodexAcpSessionResponse(session_id=session_id, status=state.status)

    async def decide(
        self,
        *,
        session_id: str,
        request_id: str,
        decision: AgentInteractionDecision,
    ) -> CodexAcpDecisionResponse:
        state = self._require_session(session_id)
        pending = state.pending_requests.get(request_id)
        if pending is None:
            raise CodexAcpSessionConflictError("Agent interaction request is not pending.")
        if decision not in pending.allowed_options:
            raise CodexAcpSessionConflictError("Decision is not available for this request.")

        await self._write_message(
            state,
            {"type": "decision", "request_id": request_id, "decision": decision},
        )
        state.pending_requests.pop(request_id, None)
        resolved_decision = DECISION_EVENT_VALUES[decision]
        event = AgentInteractionResolvedEvent(
            project_id=state.project_id,
            workspace_id=state.workspace_id,
            session_id=state.session_id,
            request_id=request_id,
            decision=resolved_decision,
        )
        self._publish(event)
        # Execution History Foundation Phase 1F: written immediately, on
        # its own, independent of whether this session ever reaches
        # _finalize() -- a decision already made must survive even if the
        # session later crashes. Best-effort: a persistence failure must
        # never break the decision itself, which has already taken effect
        # against the live bridge process above.
        try:
            await self._history_store.record_decision(
                session_id=state.session_id,
                request_id=request_id,
                project_id=state.project_id,
                workspace_id=state.workspace_id,
                agent_id="codex",
                command=pending.command,
                cwd=pending.cwd,
                reason=pending.reason,
                decision=resolved_decision,
                decided_at=datetime.now(UTC),
            )
        except Exception as exc:
            logger.error(
                "Agent interaction decision history write failed session_id=%s request_id=%s stage=record_decision error_type=%s",
                session_id,
                request_id,
                type(exc).__name__,
            )
        return CodexAcpDecisionResponse(
            session_id=session_id,
            request_id=request_id,
            decision=decision,
        )

    async def cancel(self, session_id: str) -> CodexAcpSessionResponse:
        state = self._require_session(session_id)
        if state.ended:
            raise CodexAcpSessionConflictError("Codex ACP session has already ended.")
        state.cancel_requested = True
        await self._terminate_process(state)
        if state.lifecycle_task is not None:
            await asyncio.shield(state.lifecycle_task)
        return CodexAcpSessionResponse(session_id=session_id, status="cancelled")

    async def shutdown(self) -> None:
        active = [state for state in self._sessions.values() if not state.ended]
        for state in active:
            state.cancel_requested = True
            await self._terminate_process(state)
        tasks = [state.lifecycle_task for state in active if state.lifecycle_task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def get(self, session_id: str) -> CodexAcpSessionResponse | None:
        state = self._sessions.get(session_id)
        if state is None:
            return None
        return CodexAcpSessionResponse(session_id=session_id, status=state.status)

    def _resolve_bridge_command(self) -> list[str]:
        if self._bridge_command is not None:
            return list(self._bridge_command)
        node = shutil.which(os.getenv("CODEX_ACP_NODE_COMMAND", "node"))
        if node is None:
            raise CodexAcpSessionError("Node.js command not found for Codex ACP bridge.")
        # Generated Product Root & CraftCore Platform Self-Protection ADR
        # SS12.5 / SS24.3b (M2): the in-repo bridge is masked by the Product
        # Run confinement profile. An operator may provision a safe external
        # read-only runtime view of the bridge (outside every protected
        # CraftCore tree, with its Node dependencies) and point
        # CODEX_ACP_BRIDGE_ENTRY at it; otherwise the default in-repo path
        # resolves and the confinement pre-flight in `start()` fails closed.
        override = os.getenv("CODEX_ACP_BRIDGE_ENTRY")
        bridge = (
            Path(override).expanduser()
            if override
            else Path(__file__).resolve().parents[2] / "codex-acp-bridge" / "index.mjs"
        )
        if not bridge.is_file():
            raise CodexAcpSessionError("Codex ACP bridge entry point not found.")
        return [node, str(bridge)]

    async def _run_lifecycle(self, state: _SessionState) -> None:
        stderr_task = asyncio.create_task(self._drain_stderr(state))
        bridge_end: dict[str, object] | None = None
        lifecycle_error: str | None = None
        try:
            if state.process.stdout is None:
                raise CodexAcpSessionError("Codex ACP bridge stdout is unavailable.")
            while True:
                line = await state.process.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise CodexAcpSessionError("Codex ACP bridge emitted malformed protocol output.") from exc
                if not isinstance(message, dict) or not isinstance(message.get("type"), str):
                    raise CodexAcpSessionError("Codex ACP bridge emitted an invalid protocol message.")
                if message["type"] == "session_started":
                    self._handle_started(state, message)
                elif message["type"] == "interaction_requested":
                    self._handle_requested(state, message)
                elif message["type"] == "session_ended":
                    bridge_end = message
                else:
                    raise CodexAcpSessionError("Codex ACP bridge emitted an unsupported protocol message.")
        except (CodexAcpSessionError, ValidationError, ValueError) as exc:
            lifecycle_error = str(exc)
            await self._terminate_process(state)
        finally:
            await state.process.wait()
            await stderr_task
            await self._terminate_remaining_process_group(state)

        if state.lifetime_expired:
            await self._finalize(state, status="cancelled", stop_reason="max_lifetime_expiry")
        elif state.cancel_requested:
            await self._finalize(state, status="cancelled")
        elif bridge_end is not None and bridge_end.get("status") == "completed" and state.process.returncode == 0:
            await self._finalize(
                state,
                status="completed",
                stop_reason=self._optional_string(bridge_end.get("stop_reason"), 128),
            )
        else:
            error = lifecycle_error or self._optional_string((bridge_end or {}).get("error"), 2000)
            if not error:
                error = f"Codex ACP bridge exited with code {state.process.returncode}."
            await self._finalize(state, status="failed", error=error)

    def _handle_started(self, state: _SessionState, message: dict[str, object]) -> None:
        if state.status != "starting":
            raise CodexAcpSessionError("Codex ACP bridge reported duplicate session start.")
        event = AgentInteractionSessionStartedEvent(
            project_id=state.project_id,
            workspace_id=state.workspace_id,
            session_id=state.session_id,
            protocol_version=message.get("protocol_version"),
            load_session_supported=message.get("load_session_supported"),
        )
        state.status = "running"
        self._publish(event)
        if state.started is not None and not state.started.done():
            state.started.set_result(None)
        state.lifetime_task = asyncio.create_task(self._expire_after_max_lifetime(state.session_id))

    def _handle_requested(self, state: _SessionState, message: dict[str, object]) -> None:
        if state.status != "running":
            raise CodexAcpSessionError("Codex ACP bridge requested interaction outside a running session.")
        if len(state.pending_requests) >= MAX_PENDING_REQUESTS_PER_SESSION:
            raise CodexAcpSessionError("Codex ACP bridge exceeded the pending interaction limit.")
        event = AgentInteractionRequestedEvent(
            project_id=state.project_id,
            workspace_id=state.workspace_id,
            session_id=state.session_id,
            request_id=message.get("request_id"),
            command=message.get("command"),
            cwd=message.get("cwd"),
            reason=message.get("reason"),
            options=message.get("options"),
        )
        if event.request_id in state.pending_requests:
            raise CodexAcpSessionError("Codex ACP bridge reused an interaction request id.")
        state.pending_requests[event.request_id] = _PendingRequest(
            allowed_options={option.option_id for option in event.options},
            command=event.command,
            cwd=event.cwd,
            reason=event.reason,
        )
        self._publish(event)

    async def _expire_after_max_lifetime(self, session_id: str) -> None:
        try:
            await asyncio.sleep(self._session_lifetime_seconds)
        except asyncio.CancelledError:
            return
        state = self._sessions.get(session_id)
        if state is None or state.ended:
            # Already stopped (normal completion, explicit cancel, or
            # failure) before the timer fired -- nothing to do.
            return
        state.lifetime_expired = True
        await self._terminate_process(state)

    async def _finalize(
        self,
        state: _SessionState,
        *,
        status: str,
        stop_reason: str | None = None,
        error: str | None = None,
    ) -> None:
        if state.ended:
            return
        state.ended = True
        if state.lifetime_task is not None and not state.lifetime_task.done():
            state.lifetime_task.cancel()
        state.status = status
        state.pending_requests.clear()
        if state.started is not None and not state.started.done():
            state.started.set_exception(CodexAcpSessionError(error or "Codex ACP session ended before startup."))
        event = AgentInteractionSessionEndedEvent(
            project_id=state.project_id,
            workspace_id=state.workspace_id,
            session_id=state.session_id,
            status=status,
            stop_reason=stop_reason,
            error=error,
        )
        self._publish(event)
        # Execution History Foundation Phase 1F: written exactly once,
        # only here, only for the three terminal statuses this method is
        # ever called with. Best-effort: a persistence failure must never
        # break session finalization, which has already taken effect
        # above (EventBus already published, process already terminated).
        try:
            await self._history_store.record_session_completed(
                session_id=state.session_id,
                project_id=state.project_id,
                workspace_id=state.workspace_id,
                agent_id="codex",
                status=status,
                stop_reason=stop_reason,
                error=error,
                started_at=state.started_at,
                completed_at=datetime.now(UTC),
            )
        except Exception as exc:
            logger.error(
                "Agent interaction session history write failed session_id=%s stage=record_session_completed error_type=%s",
                state.session_id,
                type(exc).__name__,
            )

    async def _write_message(self, state: _SessionState, message: dict[str, object]) -> None:
        if state.ended or state.process.returncode is not None or state.process.stdin is None:
            raise CodexAcpSessionConflictError("Codex ACP session is not running.")
        try:
            state.process.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode())
            await state.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise CodexAcpSessionConflictError("Codex ACP bridge is no longer available.") from exc

    async def _drain_stderr(self, state: _SessionState) -> None:
        if state.process.stderr is None:
            return
        while True:
            line = await state.process.stderr.readline()
            if not line:
                return
            logger.info(
                "Codex ACP bridge stderr session_id=%s message=%s",
                state.session_id,
                line.decode(errors="replace").rstrip()[:2000],
            )

    async def _terminate_process(self, state: _SessionState) -> None:
        process = state.process
        if process.returncode is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(asyncio.shield(process.wait()), timeout=PROCESS_TERMINATION_TIMEOUT_SECONDS)
            return
        except asyncio.TimeoutError:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await asyncio.shield(process.wait())

    async def _terminate_remaining_process_group(self, state: _SessionState) -> None:
        """Fail closed if the bridge exited before one of its descendants."""
        try:
            os.killpg(state.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        await asyncio.sleep(0)
        try:
            os.killpg(state.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _require_session(self, session_id: str) -> _SessionState:
        state = self._sessions.get(session_id)
        if state is None:
            raise CodexAcpSessionNotFoundError("Codex ACP session not found.")
        return state

    def _publish(self, event: object) -> None:
        event_type = getattr(event, "event_type")
        payload = event.model_dump(exclude={"event_type"})
        self._event_bus.publish(
            subject_type=AGENT_INTERACTION_SUBJECT_TYPE,
            subject_id=payload["session_id"],
            event_type=event_type,
            payload=payload,
        )

    @staticmethod
    def _optional_string(value: object, max_length: int) -> str | None:
        return value[:max_length] if isinstance(value, str) else None


codex_acp_session_manager = CodexAcpSessionManager()
