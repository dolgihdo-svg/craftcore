from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


AGENT_INTERACTION_SUBJECT_TYPE = "agent_interaction_session"
AGENT_INTERACTION_SESSION_STARTED = "agent_interaction_session_started"
AGENT_INTERACTION_REQUESTED = "agent_interaction_requested"
AGENT_INTERACTION_RESOLVED = "agent_interaction_resolved"
AGENT_INTERACTION_SESSION_ENDED = "agent_interaction_session_ended"

AgentInteractionDecision = Literal["allow_once", "allow_always", "reject_once"]
AgentInteractionResolution = Literal["allowed_once", "allowed_for_session", "rejected"]
AgentInteractionSessionStatus = Literal["starting", "running", "completed", "failed", "cancelled"]


class CodexAcpSessionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=20_000)


class CodexAcpDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=128)
    decision: AgentInteractionDecision


class CodexAcpSessionResponse(BaseModel):
    session_id: str
    status: AgentInteractionSessionStatus


class CodexAcpDecisionResponse(BaseModel):
    session_id: str
    request_id: str
    decision: AgentInteractionDecision
    status: Literal["resolved"] = "resolved"


class AgentInteractionPermissionOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    option_id: AgentInteractionDecision
    name: str = Field(min_length=1, max_length=128)
    kind: Literal["allow_once", "allow_always", "reject_once"]


class AgentInteractionSessionStartedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_type: Literal["agent_interaction_session_started"] = AGENT_INTERACTION_SESSION_STARTED
    project_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    agent_id: Literal["codex"] = "codex"
    session_id: str = Field(min_length=1, max_length=128)
    protocol_version: int = Field(ge=1)
    load_session_supported: bool


class AgentInteractionRequestedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_type: Literal["agent_interaction_requested"] = AGENT_INTERACTION_REQUESTED
    project_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    agent_id: Literal["codex"] = "codex"
    session_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    command: str | None = Field(default=None, max_length=4096)
    cwd: str | None = Field(default=None, max_length=4096)
    reason: str | None = Field(default=None, max_length=2000)
    options: list[AgentInteractionPermissionOption] = Field(min_length=1, max_length=3)


class AgentInteractionResolvedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_type: Literal["agent_interaction_resolved"] = AGENT_INTERACTION_RESOLVED
    project_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    agent_id: Literal["codex"] = "codex"
    session_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    decision: AgentInteractionResolution


class AgentInteractionSessionEndedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_type: Literal["agent_interaction_session_ended"] = AGENT_INTERACTION_SESSION_ENDED
    project_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    agent_id: Literal["codex"] = "codex"
    session_id: str = Field(min_length=1, max_length=128)
    status: Literal["completed", "failed", "cancelled"]
    stop_reason: str | None = Field(default=None, max_length=128)
    error: str | None = Field(default=None, max_length=2000)
