"""The CraftCore MCP adapter's Tool/Resource surface.

Every Tool and every Resource below is exactly one entry from
docs/decisions/craftcore-mcp-integration-phase1-adr.md SS5.7/SS5.8, plus
the five additions docs/decisions/craftcore-mcp-integration-phase5-project-
context-orchestration-surface-adr.md SS5.1/SS5.3 authorizes (`craftcore://
chats`, `craftcore://chat-runs/{run_id}`, `craftcore://workspace-update-
proposal-decisions`, `craftcore://workspace-timeline`,
`get_orchestrator_recommendation`), plus the one Phase 7 addition
docs/decisions/craftcore-mcp-integration-phase7-canonical-project-context-
tool-adr.md SS5.2 authorizes (`get_project_context`), plus the three Phase 8
additions docs/decisions/craftcore-mcp-integration-phase8-chat-run-artifact-
drill-down-tools-adr.md SS5.3 authorizes (`get_chat_run_status`,
`get_artifact`, `read_artifact`), plus the one Phase 9 addition
docs/decisions/craftcore-mcp-integration-phase9-platform-selection-
snapshot-adr.md SS5.2 authorizes (`get_workspace_snapshot`), plus the one
Phase 10 addition docs/decisions/craftcore-mcp-integration-phase10-agent-
discovery-tool-adr.md SS5.2 authorizes (`list_agents`), plus the one Phase
11 addition docs/decisions/craftcore-mcp-integration-phase11-pending-
external-operation-approval-adr.md SS5.2 authorizes
(`approve_pending_external_operation`), plus the one Phase 12 addition
docs/decisions/craftcore-mcp-integration-phase12-role-aware-chat-creation-
adr.md SS4.3/SS4.11 authorizes (`list_execution_roles`), plus the six Phase
13 additions docs/decisions/craftcore-mcp-integration-phase13-project-
milestone-control-adr.md SS6/SS6a/SS11/SS12/SS13 authorizes (`list_projects`,
`get_project`, `rename_project`, `update_project_lifecycle`,
`create_milestone`, `update_milestone`), plus the six Phase 14 additions
docs/decisions/craftcore-mcp-integration-phase14-managed-chat-run-
preparation-adr.md SS6/SS9/SS10/SS11/SS12 authorizes (`get_chat`,
`update_chat_model_selection`, `get_model_catalog`, `refresh_model_catalog`, and the
two managed-machine discovery Tools owned by `managed_machine_mcp`), plus the one Platform Capabilities
addition docs/decisions/platform-capabilities-adr.md SS4.6 authorizes
(`get_platform_capabilities`) -- Phase 1
Acceptance Criterion 3,
Phase 5 Acceptance Criterion 1, Phase 7 Acceptance Criterion 5, and Phase 8
Acceptance Criterion 1 all require that no Tool or Resource outside these
lists exists, and none does. Phase 12 SS4.11/SS4.12 additionally adds one
optional structured parameter -- `role_selection` -- to the existing
`send_chat_turn` Tool: it mirrors the backend `POST /api/chat`
`RoleSelectionRequest` discriminator (`state` "role"/"no_role") one-for-one
and was, at the time, the only change to an existing Tool's signature.
Phase 14 SS7/SS8 adds two more, strictly additive changes: `selected_model`/
`selected_reasoning_effort` on `start_chat`, and the managed-machine destination
on `send_chat_turn` (owned by `managed_machine_mcp`) -- each a presence-detecting sentinel-defaulted optional
parameter (see `_OMITTED` below) so a pre-Phase-14 call naming none of them
produces a byte-for-byte unchanged outgoing backend payload (Phase 14 ADR
SS7/SS8/SS21.2/SS21.4). No other existing Tool's signature changes. Every
handler function is a thin translation
to one existing backend REST endpoint (Phase 1 SS5.2/SS5.6; Phase 5 SS5.5;
Phase 7 SS5.2; Phase 8 SS5.3; Phase 9 SS5.2; Phase 10 SS5.2; Phase 11
SS5.2; Phase 12 SS4.3; Phase 13 SS11/SS12/SS13; Phase 14 SS9/SS10/SS11/
SS12),
except `craftcore://chat-runs/{run_id}`'s mandatory Workspace-ownership
guard (Phase 5 SS5.3), which is a short, fixed sequence of two existing
backend endpoint calls, never a new one, and which `get_chat_run_status`
(Phase 8 SS5.3) reuses unchanged rather than duplicating, and except
`approve_pending_external_operation`'s mandatory Workspace-ownership guard
(Phase 11 SS5.2/SS5.3), which is its own short, fixed, two-call sequence
over the existing `GET .../pending` list and the existing, unmodified
`POST .../approve` endpoint, never a new backend endpoint, and except the
five Phase 13 Project-addressing Tools' shared `_find_project_or_raise()`
existence guard (Phase 13 SS18/SS26 Required Test 11), its own short,
fixed, one-call check over the existing `GET /api/projects` list, run
before each of those Tools' own single backend call. None of these
functions touch a store, a Postgres table, or any backend-owned execution
function directly.

Phase 15 (docs/decisions/craftcore-mcp-integration-phase15-explicit-
workspace-targeting-adr.md) supersedes the paragraph below for the Tools
it names, and only those: Class T (`start_chat`, `send_chat_turn` without
`chat_id`, `upload_workspace_memory_document`,
`approve_pending_external_operation`) take a mandatory explicit
`project_id`/`workspace_id` pair; Class C (`send_chat_turn` with `chat_id`,
`get_chat`, `list_chat_messages`, `update_chat_model_selection`,
`cancel_chat_run`, `get_chat_run_status`) derive the Workspace from the
Chat's/Run's durable ownership. Neither `config` nor the Platform Selection
is a target or fallback for either class, and `get_chat_run_status` is no
longer one of Phase 9's selection-resolved Tools. Every other Tool/Resource
keeps the scoping described next (Class U).

Workspace scoping (SS5.5, narrowed by Phase 9 SS5.4 for exactly four
Tools): `config.project_id`/`config.workspace_id` are the only source of
Workspace identity for every Tool/Resource below except
`get_workspace_snapshot`, `get_chat_run_status`, `get_artifact`, and
`read_artifact` -- those four instead resolve the current, server-
published Platform Selection fresh on every call via
`_resolve_current_platform_selection()`, never falling back to `config` as
a hidden default. No Tool below declares a `project_id`/`workspace_id`
parameter in its signature, so an MCP client can never directly override
which Workspace a Workspace-scoped call resolves against -- the source of
that server-resolved identity changed for those four Tools, not the
guarantee that it is never a client argument -- with one further, narrow,
explicitly named exception (Phase 13 SS6a): the five Project-addressing
Tools `_register_project_milestone_tools()` registers below
(`get_project`, `rename_project`, `update_project_lifecycle`,
`create_milestone`, `update_milestone`) each declare an explicit,
client-supplied `project_id: str`, because each addresses one specific,
already-existing Project rather than resolving a Workspace at all. None of
the six declares `workspace_id`, and this exception is scoped to exactly
those five Tools -- it is not a general relaxation for the rest of this
surface, and `list_projects` (the sixth Phase 13 Tool, platform-wide
discovery) declares neither parameter. `list_chat_messages`
additionally takes an *indirect* Workspace selector (`chat_id`) that the
wrapped backend endpoint does not itself validate ownership of, so that
one Tool enforces the same guarantee with an explicit runtime check
(`_ensure_chat_in_configured_workspace`) rather than by parameter absence
alone -- see that function's own docstring (Independent Implementation
Review, Finding 1). Phase 14 ADR SS10 independently found the identical gap
in `PATCH /api/chats/{chat_id}/model` and closed it the same way:
`update_chat_model_selection` below also calls
`_ensure_chat_in_configured_workspace` before its own PATCH request, reusing
this exact function rather than duplicating it. `list_chat_messages` and the `craftcore://chat-runs/
{run_id}` Resource both continue to pass `config.project_id`/
`config.workspace_id` unchanged (Phase 9 SS5.4/AC17) -- Phase 9 only
generalized `_ensure_chat_in_configured_workspace()`/`_read_chat_run()` to
accept Workspace identity as explicit parameters instead of an implicit
`config` closure; it did not change either call site's own behavior.
"""

from __future__ import annotations

import base64
import binascii
import importlib
import json
import re
import warnings
from urllib.parse import quote
from typing import Annotated, Any, Literal

from mcp.server.auth.provider import OAuthAuthorizationServerProvider
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp import types
from pydantic import AnyUrl, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import PydanticJsonSchemaWarning

from .backend_client import BackendClient, BackendError
from .config import AdapterConfig

_ARTIFACT_DOWNLOAD_URI_RE = re.compile(r"^craftcore://artifacts/(?P<artifact_id>[^/]+)/download$")
_ARTIFACT_METADATA_URI_RE = re.compile(r"^craftcore://artifacts/(?P<artifact_id>[^/]+)$")
# Excludes "craftcore://chat-runs/history" -- that literal URI is matched as
# its own static Resource, checked first in read_resource() below, so this
# pattern only ever matches an actual {run_id}.
_CHAT_RUN_URI_RE = re.compile(r"^craftcore://chat-runs/(?P<run_id>[^/]+)$")


# ---------------------------------------------------------------------------
# Phase 12 ADR SS4.12 -- the one structured public MCP role-selection input.
#
# `RoleSelection` is a Pydantic discriminated union that mirrors the backend
# `RoleSelectionRequest` wire contract (apps/server/app/models.py) one-for-
# one: State A (`{"state": "role", "role": "<name>"}`) and State B
# (`{"state": "no_role"}`), discriminated by `state` -- the same
# discriminator the backend already uses. The adapter validates only this
# *structure*; canonical role-name validity stays entirely backend-side
# (SS4.5): a structurally valid but unknown role (e.g.
# `{"state": "role", "role": "Unknown Role"}`) is forwarded unchanged and
# fails through the existing backend error path.
#
# `role` is intentionally absent from `RoleSelectionNoRole` (not merely
# `None`) so State B serializes to exactly `{"state": "no_role"}`, matching
# the ADR's required backend payload.
#
# The `role` field's only adapter-side check is *structural*: it must
# contain at least one non-whitespace character, mirroring the backend
# `RoleSelectionRequest._role_matches_state` validator's own
# `self.role and self.role.strip()` idiom (models.py). It is never trimmed,
# normalized, or looked up against a canonical list here -- so
# `{"state": "role", "role": "Unknown Role"}` stays structurally valid and
# still reaches the backend, which remains the sole canonical authority.
# ---------------------------------------------------------------------------


class RoleSelectionExplicitRole(BaseModel):
    """Phase 12 ADR SS4.12 State A: an explicit canonical execution Role."""

    model_config = ConfigDict(extra="forbid")

    state: Literal["role"]
    role: str

    @field_validator("role")
    @classmethod
    def _role_must_not_be_blank(cls, value: str) -> str:
        """Phase 12 ADR SS4.12/SS2.1: State A carries a *required, non-empty*
        role. An empty or whitespace-only string is malformed structural
        input and is rejected here, at the MCP/Pydantic boundary, before any
        backend request -- the same non-blank requirement the backend
        `RoleSelectionRequest` validator already enforces. The value is
        returned unchanged (never trimmed/normalized): canonical resolution,
        including whitespace/case folding, stays entirely backend-side.
        """

        if not value.strip():
            raise ValueError(
                'role_selection.role must contain a non-whitespace character when state="role".'
            )
        return value


class RoleSelectionNoRole(BaseModel):
    """Phase 12 ADR SS4.12 State B: an explicit "no Role" decision."""

    model_config = ConfigDict(extra="forbid")

    state: Literal["no_role"]


RoleSelection = Annotated[
    RoleSelectionExplicitRole | RoleSelectionNoRole,
    Field(discriminator="state"),
]


class _OmittedRoleSelection:
    """Phase 12 ADR SS4.12 -- the omission sentinel that keeps "argument not
    supplied" (State C: legacy first-line parsing, backward compatible)
    observably distinct from an explicit `role_selection: null`.

    The mechanism (ADR SS4.12, verified against mcp==1.29.0 /
    pydantic==2.13.4): `send_chat_turn`'s `role_selection` parameter is
    typed as the non-`Optional` `RoleSelection` union and defaults to this
    sentinel. FastMCP's `func_metadata` builds the Tool arg model from the
    signature and copies only the keys the client actually sent
    (`pre_parse_json` -> `data.copy()`); Pydantic v2 does not validate a
    field's default unless `validate_default=True` (set nowhere here).
    Therefore:

    * key omitted  -> the default sentinel is used untouched; the handler
      sees `_OMITTED_ROLE_SELECTION` and omits `role_selection` from the
      `POST /api/chat` body entirely.
    * `role_selection: null` -> the key is present, so `None` is validated
      against the `RoleSelection` union (which admits neither `null` nor
      `None`) and Pydantic rejects the call at the MCP boundary, before any
      backend request -- exactly the ADR's "explicit null is invalid MCP
      input" requirement.

    A module-level singleton (never re-instantiated) so identity checks in
    the handler are unambiguous.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "<role_selection omitted>"


_OMITTED_ROLE_SELECTION: Any = _OmittedRoleSelection()


# ---------------------------------------------------------------------------
# Phase 14 ADR SS7/SS8/SS10/SS20 -- the generic presence-detecting omission
# sentinel, reused at every Phase 14 optional-parameter point: start_chat's
# `selected_model`/`selected_reasoning_effort` (SS7), send_chat_turn's
# the managed-machine destination (SS8), and update_chat_model_selection's
# `selected_model`/`selected_reasoning_effort` (SS10). Same underlying
# mechanism as `_OmittedRoleSelection` above (FastMCP `pre_parse_json`
# copies only client-supplied keys; Pydantic does not validate a field's
# default unless `validate_default=True`, set nowhere here), but every field
# defaulting to `_OMITTED` is declared `Optional` (`X | None`), unlike
# `RoleSelection`'s non-Optional union -- so an explicit client-supplied
# `null` is never rejected here; it validates through to plain `None`,
# observably distinct from this sentinel. That is the exact three-state
# contract update_chat_model_selection needs (ADR SS10: omitted / explicit
# null / explicit value), and it is also sufficient for the other three
# fields, where the backend itself still only knows two meanings for `None`
# -- the sentinel exists there purely so the outgoing JSON payload for a
# pre-Phase-14 call shape stays byte-for-byte unchanged (ADR SS7/SS8
# Blocker 1). A module-level singleton (never re-instantiated) so identity
# checks in each handler below are unambiguous.
# ---------------------------------------------------------------------------


class _Omitted:
    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "<omitted>"


_OMITTED: Any = _Omitted()


# Public Distribution ADR §5.7.1 seam S-6: the managed-machine part of the MCP surface (`list_devices`,
# `list_server_targets`, the `managed_machine_destination` input and the private `send_chat_turn` parameterization)
# lives in `managed_machine_mcp`, a fixed, explicitly named optional module. Loaded once, at import, by an explicit,
# name-checked `except ModuleNotFoundError` (a missing dependency of ANY OTHER module is re-raised, never taken for
# absence). Where it is absent the Public Core surface is registered and nothing private is reachable.
try:
    _MANAGED_MACHINE_MCP = importlib.import_module(f"{__package__}.managed_machine_mcp")
except ModuleNotFoundError as _managed_machine_mcp_error:
    if _managed_machine_mcp_error.name != f"{__package__}.managed_machine_mcp":
        raise
    _MANAGED_MACHINE_MCP = None

# The shared description of `send_chat_turn`, up to the sentence the private edition extends.
_SEND_CHAT_TURN_DESCRIPTION_HEAD = (
    "Send a message into a Chat, producing a real "
                    "Chat Run -- indistinguishable in storage from a browser-originated one. "
                    "Targeting: WITH chat_id, the Workspace is the Chat's own durable Workspace (no "
                    "project_id/workspace_id needed; if you pass both they are only an assertion that "
                    "must equal the Chat's Workspace, otherwise the call fails). WITHOUT chat_id, "
                    "project_id AND workspace_id are REQUIRED and name the Workspace whose default Chat "
                    "is used/created; without them the call fails and nothing is created. No default "
                    "Workspace is applied (not the configured one, not the browser selection). "
                    "This is the only Phase 1 way to get a chat agent to declare an "
                    "external-boundary Tool Invocation or a Workspace Update Proposal; either "
                    "one still requires human approval in the existing CraftCore web UI, exactly "
                    "as it already does for a browser-originated chat message. "
                    "role_selection optionally picks the CraftCore execution Role for this Run "
                    "(discover valid names with list_execution_roles): pass "
                    '{"state": "role", "role": "<name>"} for an explicit Role, or '
                    '{"state": "no_role"} for an explicit no-Role Run. Omit role_selection '
                    "entirely to keep the existing legacy behavior (the Role is inferred from "
                    "the message's first line). "
)
_SEND_CHAT_TURN_PUBLIC_TAIL = "The backend remains the authority on which Role names are valid."


def _refuse_managed_machine_destination(mcp: FastMCP, tool_name: str) -> None:
    """Public Core: FastMCP silently drops an argument its function does not declare, so a caller naming the
    excluded `managed_machine_destination` would otherwise get an ORDINARY Run without the destination it asked for.
    The Tool's argument validation therefore refuses the key (even an explicit `null`), before any backend request --
    the same policy the backend `ChatRequest` applies. The generated `inputSchema` is unchanged."""

    tool = mcp._tool_manager.get_tool(tool_name)
    base = tool.fn_metadata.arg_model

    def _refuse(cls: Any, data: Any) -> Any:
        if isinstance(data, dict) and "managed_machine_destination" in data:
            raise ValueError("managed_machine_destination is not supported in this edition.")
        return data

    # Created under the base model's own name, so validation errors read exactly as they do for every other call.
    guarded = type(base.__name__, (base,), {"_refuse": model_validator(mode="before")(classmethod(_refuse))})
    tool.fn_metadata.arg_model = guarded


async def _send_chat_turn(
    client: BackendClient,
    *,
    message: str,
    chat_id: str | None,
    execution_mode: str,
    artifact_ids: list[str] | None,
    role_selection: Any,
    project_id: str | None,
    workspace_id: str | None,
    extra_payload: dict[str, Any],
) -> dict[str, Any]:
    """The one execution of `send_chat_turn`, shared by the Public Core and the private-edition registrations.
    `extra_payload` carries the keys only the private edition can supply (appended last, so the outgoing body is
    byte-for-byte what it was before this seam)."""

    if chat_id is not None and not chat_id.strip():
        raise ValueError("chat_id must not be blank; omit it to use a Workspace's default Chat.")
    if chat_id is None:
        target_project_id, target_workspace_id = _require_explicit_target(
            project_id, workspace_id, tool="send_chat_turn (without chat_id)"
        )
    else:
        # Class C: the Chat's durable owner is the target. An optional
        # project_id/workspace_id pair is only an assertion about it
        # (Phase 15 ADR SS7.2) -- it can never select or redirect.
        asserted_project = _clean_target_value(project_id)
        asserted_workspace = _clean_target_value(workspace_id)
        if bool(asserted_project) != bool(asserted_workspace):
            raise ValueError(
                "send_chat_turn: project_id and workspace_id must be passed together (as an "
                "assertion about the Chat's Workspace) or both omitted."
            )
        target_project_id, target_workspace_id, _chat = await _resolve_chat_owner(client, chat_id)
        if asserted_project and (
            (asserted_project, asserted_workspace) != (target_project_id, target_workspace_id)
        ):
            raise ValueError(
                f"Chat {chat_id!r} does not belong to the asserted Workspace "
                f"(project_id={asserted_project!r}, workspace_id={asserted_workspace!r})."
            )
    payload: dict[str, Any] = {
        "message": message,
        "project_id": target_project_id,
        "workspace_id": target_workspace_id,
        "chat_id": chat_id,
        "execution_mode": execution_mode,
        "artifact_ids": artifact_ids or [],
    }
    # Phase 12 ADR SS4.4/SS4.12: State C (sentinel) omits the
    # `role_selection` key entirely -- the adapter never sends
    # `null`. State A/B forward the validated structure into the
    # existing backend field unchanged (State B -> exactly
    # {"state": "no_role"}). An explicit `null` never reaches this
    # body: Pydantic rejects it at the MCP boundary first.
    if not isinstance(role_selection, _OmittedRoleSelection):
        payload["role_selection"] = role_selection.model_dump()
    payload.update(extra_payload)
    return await client.post_json("/api/chat", json=payload)


def build_server(
    config: AdapterConfig,
    client: BackendClient,
    *,
    include_platform_global_tools: bool = True,
    auth_server_provider: OAuthAuthorizationServerProvider[Any, Any, Any] | None = None,
    auth: AuthSettings | None = None,
) -> FastMCP:
    """Build the full Tool/Resource surface, identically for both transports.

    `include_platform_global_tools` is the one additive parameter docs/
    decisions/craftcore-mcp-integration-phase2-remote-claude-chat-adr.md
    SS5.6/Acceptance Criterion 1 authorizes on this function: it gates
    registration of the four platform-global, non-Workspace-scoped Tool
    categories (Docker/PostgreSQL/WordPress/Telegram). The default (`True`)
    preserves the stdio entry point's exact Phase 1 behavior with zero code
    change to that call site; the remote entry point (`remote.py`) is the
    only caller that passes `False`. Every other Tool/Resource -- including
    `run_git_tool` and all Resources -- is registered identically regardless
    of this parameter, per SS5.6's explicit scope.

    `auth_server_provider`/`auth` are the two additive parameters docs/
    decisions/craftcore-mcp-integration-phase3-oauth-authentication-adr.md
    SS5.4 authorizes: they exist only so `remote.py` can wire the OAuth
    provider at `FastMCP` construction time (the SDK's own
    `auth_server_provider`/`token_verifier` mutual-exclusivity validation,
    `fastmcp/server.py:222-227`, runs inside `__init__`, so it can only be
    satisfied this way, not by the post-construction private-attribute
    assignment Phase 2 used before any provider existed to construct with).
    Both default to `None`, preserving the stdio entry point's exact
    existing behavior with zero code change to that call site; the remote
    entry point is the only caller that passes non-`None` values.
    """
    mcp: FastMCP = FastMCP(
        name="craftcore",
        instructions=(
            "Real CraftCore project work across Projects/Workspaces. Mutations never use a default "
            "Workspace: start_chat, send_chat_turn without chat_id, upload_workspace_memory_document and "
            "approve_pending_external_operation REQUIRE an explicit project_id AND workspace_id (from "
            "get_workspace_snapshot or list_projects); operations on an existing Chat or Run "
            "(send_chat_turn with chat_id, get_chat, list_chat_messages, update_chat_model_selection, "
            "cancel_chat_run, get_chat_run_status) use that Chat's own Workspace. The browser selection "
            "never decides where a mutation runs. After start_chat, check that the returned "
            "project_id/workspace_id are what you asked for. Read-only tools not named here keep their "
            f"existing scope (adapter-configured Workspace: project_id={config.project_id!r}, "
            f"workspace_id={config.workspace_id!r}). "
            "send_chat_turn is the only way to get an external-boundary action "
            "(e.g. a Telegram send) or a Workspace Update Proposal declared -- each still "
            "requires a human's explicit approval before anything happens. A declared, "
            "still-pending external-boundary action can be approved either in the existing "
            "CraftCore web UI or, once a human has explicitly agreed in this conversation, via "
            "approve_pending_external_operation; a Workspace Update Proposal can only be "
            "approved in the CraftCore web UI."
        ),
        auth_server_provider=auth_server_provider,
        auth=auth,
    )

    _register_chat_tools(mcp, config, client)
    _register_internal_tool_actions(mcp, config, client, include_platform_global_tools=include_platform_global_tools)
    _register_workspace_memory_tool(mcp, config, client)
    _register_orchestrator_tool(mcp, config, client)
    _register_workspace_context_tool(mcp, config, client)
    _register_workspace_snapshot_tool(mcp, client)
    _register_chat_run_and_artifact_drilldown_tools(mcp, config, client)
    _register_agent_discovery_tool(mcp, client)
    _register_execution_role_discovery_tool(mcp, client)
    _register_platform_capabilities_tool(mcp, client)
    _register_pending_external_operation_approval_tool(mcp, config, client)
    _register_project_milestone_tools(mcp, client)
    _register_run_preparation_tools(mcp, config, client)
    _register_resources(mcp, config, client)

    return mcp


# ---------------------------------------------------------------------------
# SS5.7.A -- Chat/Chat Run: the only Phase 1 path to real, approval-gated work.
# ---------------------------------------------------------------------------


async def _ensure_chat_in_configured_workspace(
    client: BackendClient, project_id: str, workspace_id: str, chat_id: str
) -> None:
    """Independent Implementation Review, Finding 1: `GET /api/chats/{chat_id}/
    messages` (the endpoint `list_chat_messages` wraps) performs no Workspace
    ownership check of its own -- `ChatStore.list_messages()` looks a message
    up by `chat_id` alone, with no `project_id`/`workspace_id` predicate.
    Live-reproduced by Review: an adapter configured for Workspace A could
    read a Chat's messages from Workspace B given only that Chat's id.

    Chat/Chat Run is explicitly named a Workspace-scoped capability by
    docs/decisions/craftcore-mcp-integration-phase1-adr.md SS5.5/SS5.13, so
    this check restores that guarantee -- entirely adapter-side, using the
    already-existing, already-Workspace-scoped `GET /api/chats` endpoint
    (the same one the browser frontend already uses to populate its own
    Chat list). No new backend endpoint, no backend change.

    `project_id`/`workspace_id` are explicit parameters, not a `config`
    closure (Phase 9 ADR SS5.4 p.1): `list_chat_messages` and the
    `craftcore://chat-runs/{run_id}` Resource still pass
    `config.project_id`/`config.workspace_id` unchanged, while
    `get_chat_run_status` (via `_read_chat_run()`) now passes the current
    Platform Selection instead -- this function's own guard algorithm is
    identical either way.
    """
    chats_payload = await client.get_json("/api/chats", params={"project_id": project_id, "workspace_id": workspace_id})
    chats = chats_payload.get("chats", []) if isinstance(chats_payload, dict) else []
    if not any(chat.get("id") == chat_id for chat in chats):
        raise ValueError(
            f"Chat {chat_id!r} was not found in the configured Workspace "
            f"(project_id={project_id!r}, workspace_id={workspace_id!r})."
        )


# ---------------------------------------------------------------------------
# Phase 15 ADR (docs/decisions/craftcore-mcp-integration-phase15-explicit-
# workspace-targeting-adr.md) -- explicit Workspace targeting.
#
# Class T (`start_chat`, `send_chat_turn` without `chat_id`,
# `upload_workspace_memory_document`, `approve_pending_external_operation`):
# the target is a mandatory, client-supplied `(project_id, workspace_id)`
# pair (`_require_explicit_target`). Neither `AdapterConfig` nor the
# current Platform Selection is ever a target or a fallback for them.
#
# Class C (`send_chat_turn` with `chat_id`, `get_chat`, `list_chat_messages`,
# `update_chat_model_selection`, `cancel_chat_run`, `get_chat_run_status`):
# no target parameter; the target is the Chat's own durable
# `(project_id, workspace_id)` (`_resolve_chat_owner`, and Run -> Chat ->
# owner for the two Run-bound Tools). The one exception is the optional
# assertion on `send_chat_turn(chat_id=...)`, which is only ever compared
# with the owner and never selects anything.
#
# Everything not named above (Class U) is unchanged. The backend remains
# the sole arbiter of whether a pair exists / is consistent
# (`ProjectStore.get_workspace`); the adapter only decides which pair to ask
# about, and never falls back when it cannot decide.
# ---------------------------------------------------------------------------


LIST_CHATS_MAX_LIMIT = 50
LIST_CHAT_RUNS_MAX_TERMINAL_LIMIT = 20
_NON_TERMINAL_RUN_STATUSES = frozenset({"queued", "running", "waiting_for_human_approval"})


def _clean_target_value(value: str | None) -> str:
    return (value or "").strip()


def _require_explicit_target(project_id: str | None, workspace_id: str | None, *, tool: str) -> tuple[str, str]:
    """Phase 15 ADR SS6/SS11 E1: a Class T Tool needs BOTH values. A blank
    or whitespace-only string counts as absent. Raises before any backend
    call, so nothing is created, written, or approved on failure."""
    project = _clean_target_value(project_id)
    workspace = _clean_target_value(workspace_id)
    if not project and not workspace:
        raise ValueError(
            f"{tool} requires an explicit target: pass both project_id and workspace_id. "
            "No default Workspace is applied (not the adapter's configured Workspace and not the "
            "Workspace currently selected in the browser)."
        )
    if not project or not workspace:
        missing = "workspace_id" if project else "project_id"
        raise ValueError(
            f"{tool} requires both project_id and workspace_id; {missing} is missing or empty. "
            "No default Workspace is applied."
        )
    return project, workspace


async def _resolve_chat_owner(client: BackendClient, chat_id: str) -> tuple[str, str, dict[str, Any]]:
    """Phase 15 ADR SS8.1/SS11: `chat_id` -> the Chat's durable
    `(project_id, workspace_id)` and its ChatSummary projection, using only
    the existing `GET /api/projects` and Workspace-scoped `GET /api/chats`
    (the same calls `_ensure_chat_in_configured_workspace` and Phase 13
    already use). A backend failure propagates (E5) -- there is deliberately
    no fallback to `AdapterConfig` or Platform Selection. A Chat that no
    listed Workspace contains (unknown id, or a legacy Chat without
    attribution) is one uniform "not found" (E3); a Chat found in more than
    one Workspace is refused (E6).
    """
    projects_payload = await client.get_json("/api/projects")
    projects_list = projects_payload.get("projects", []) if isinstance(projects_payload, dict) else []
    matches: list[tuple[str, str, dict[str, Any]]] = []
    for project in projects_list:
        project_id = project.get("id")
        for workspace in project.get("workspaces", []) or []:
            workspace_id = workspace.get("id")
            chats_payload = await client.get_json(
                "/api/chats", params={"project_id": project_id, "workspace_id": workspace_id}
            )
            chats = chats_payload.get("chats", []) if isinstance(chats_payload, dict) else []
            for chat in chats:
                if chat.get("id") == chat_id:
                    matches.append((project_id, workspace_id, chat))
    if not matches:
        raise ValueError(f"Chat {chat_id!r} was not found.")
    if len(matches) > 1:
        raise ValueError(f"Chat {chat_id!r} resolves to more than one Workspace; refusing to choose.")
    return matches[0]


async def _resolve_run_owner(client: BackendClient, run_id: str) -> tuple[str, str, dict[str, Any]]:
    """Phase 15 ADR SS8.2: Run -> its `chat_id` (existing `GET /api/chat/
    runs/{run_id}`) -> the Chat's owner. Returns the owner and the run
    payload. An unknown run raises the backend's own error; a run whose
    Chat owner cannot be established fails closed."""
    payload = await client.get_json(f"/api/chat/runs/{run_id}")
    chat_id = payload.get("chat_id") if isinstance(payload, dict) else None
    if not chat_id:
        raise ValueError(f"Chat Run {run_id!r} has no owning Chat; its Workspace cannot be established.")
    project_id, workspace_id, _chat = await _resolve_chat_owner(client, chat_id)
    return project_id, workspace_id, payload


def _register_chat_tools(mcp: FastMCP, config: AdapterConfig, client: BackendClient) -> None:
    with warnings.catch_warnings():
        # Phase 12 ADR SS4.12 / Phase 14 ADR SS7/SS8/SS20: both `role_selection`
        # and the Phase 14 sentinel-defaulted parameters below deliberately
        # default to non-JSON-serializable omission sentinels so "argument
        # omitted" stays distinct from an explicit value/`null`. Pydantic's
        # arg-schema generator warns that it cannot embed such a default in
        # the Tool's inputSchema -- which is the intended outcome (the
        # sentinel must never appear as a client-visible default), so this
        # single, specific warning is suppressed here, for both Tools this
        # function registers, rather than surfaced on every `build_server()`
        # call. The presence/three-state semantics are covered by
        # test_server_tools.py.
        warnings.filterwarnings(
            "ignore",
            message="Default value .* is not JSON serializable",
            category=PydanticJsonSchemaWarning,
        )

        @mcp.tool(
            description=(
                "Create a new Chat in the Workspace you name explicitly, bound to the given agent. "
                "project_id AND workspace_id are both REQUIRED (get them from get_workspace_snapshot "
                "or list_projects); without them the call fails and nothing is created -- no default "
                "Workspace is applied, neither the adapter's configured one nor the one selected in "
                "the browser. The Chat permanently belongs to that Workspace; verify that the returned "
                "project_id/workspace_id equal what you requested. "
                "Returns the created Chat's id, to be passed as chat_id to send_chat_turn. "
                "selected_model/selected_reasoning_effort optionally pick the Chat's initial "
                "Model/Reasoning selection (discover valid values with get_model_catalog); "
                "omit either to keep Provider Default. The backend remains the authority on "
                "model/reasoning validity."
            )
        )
        async def start_chat(
            title: str | None = None,
            selected_agent: str | None = None,
            selected_model: str | None = _OMITTED,
            selected_reasoning_effort: str | None = _OMITTED,
            project_id: str | None = None,
            workspace_id: str | None = None,
        ) -> dict[str, Any]:
            target_project_id, target_workspace_id = _require_explicit_target(
                project_id, workspace_id, tool="start_chat"
            )
            payload: dict[str, Any] = {
                "project_id": target_project_id,
                "workspace_id": target_workspace_id,
                "title": title,
                "selected_agent": selected_agent,
            }
            # Phase 14 ADR SS7 Blocker 1: a pre-Phase-14 call (naming
            # neither new parameter) must produce a payload with exactly
            # the same four keys as before -- so each key is only added
            # when the caller actually supplied it, never as `null` for an
            # omitted parameter.
            if selected_model is not _OMITTED:
                payload["selected_model"] = selected_model
            if selected_reasoning_effort is not _OMITTED:
                payload["selected_reasoning_effort"] = selected_reasoning_effort
            result = await client.post_json("/api/chats", json=payload)
            return result["chat"]

        # Public Distribution ADR §5.7.1 seam S-6: exactly ONE `send_chat_turn` is registered. FastMCP builds the
        # Tool's `inputSchema` from the function signature, so the private-edition function (which carries the
        # `managed_machine_destination` parameter) comes from `managed_machine_mcp`; without that module the Public
        # Core function below -- no such parameter, no such type -- is registered instead. Both delegate to the
        # one shared `_send_chat_turn`.
        async def _send(**kwargs: Any) -> dict[str, Any]:
            return await _send_chat_turn(client, **kwargs)

        if _MANAGED_MACHINE_MCP is not None:
            send_chat_turn_description = _SEND_CHAT_TURN_DESCRIPTION_HEAD + _MANAGED_MACHINE_MCP.SEND_CHAT_TURN_DESCRIPTION_TAIL
            send_chat_turn = _MANAGED_MACHINE_MCP.build_send_chat_turn(
                _send, RoleSelection, _OMITTED_ROLE_SELECTION, _OMITTED
            )
        else:
            send_chat_turn_description = _SEND_CHAT_TURN_DESCRIPTION_HEAD + _SEND_CHAT_TURN_PUBLIC_TAIL

            async def send_chat_turn(
                message: str,
                chat_id: str | None = None,
                execution_mode: str = "Auto",
                artifact_ids: list[str] | None = None,
                role_selection: RoleSelection = _OMITTED_ROLE_SELECTION,
                project_id: str | None = None,
                workspace_id: str | None = None,
            ) -> dict[str, Any]:
                return await _send(
                    message=message,
                    chat_id=chat_id,
                    execution_mode=execution_mode,
                    artifact_ids=artifact_ids,
                    role_selection=role_selection,
                    project_id=project_id,
                    workspace_id=workspace_id,
                    extra_payload={},
                )

        mcp.tool(description=send_chat_turn_description)(send_chat_turn)
        if _MANAGED_MACHINE_MCP is None:
            _refuse_managed_machine_destination(mcp, "send_chat_turn")
    @mcp.tool(
        description=(
            "Cancel a queued or running Chat Run. The Workspace is the one that owns the Run's "
            "Chat (Run -> Chat -> Workspace); no project_id/workspace_id is taken. Fails if that "
            "ownership cannot be established."
        )
    )
    async def cancel_chat_run(run_id: str) -> dict[str, Any]:
        project_id, workspace_id, _run = await _resolve_run_owner(client, run_id)
        return await client.post_json(
            f"/api/chat/runs/{run_id}/cancel",
            params={"project_id": project_id, "workspace_id": workspace_id},
        )

    @mcp.tool(
        description=(
            "List every stored message (including tool invocations and produced artifacts) "
            "of one Chat, in whichever Workspace owns that Chat (no project_id/workspace_id is "
            "taken). Fails if the Chat is not found."
        )
    )
    async def list_chat_messages(chat_id: str) -> dict[str, Any]:
        # The backend messages endpoint does no ownership check of its own;
        # resolving the owner here is the guard (Phase 15 ADR SS8.2).
        await _resolve_chat_owner(client, chat_id)
        return await client.get_json(f"/api/chats/{chat_id}/messages")

    @mcp.tool(
        description=(
            "List the Chats of the Workspace you name explicitly, most recently updated first, so a "
            "Chat can be found by its human-readable title and its chat_id obtained. project_id AND "
            "workspace_id are both REQUIRED (get them from get_workspace_snapshot or list_projects); "
            "without them the call fails -- no default Workspace is applied. limit (1..50, default 20) "
            "bounds the result; total is the Workspace's Chat count and truncated tells whether more "
            "exist. Each element is the full ChatSummary projection (id, title, created_at, "
            "updated_at, selected_agent, title_manually_edited, title_auto_generated, project_id, "
            "workspace_id, selected_model, selected_reasoning_effort). Titles are not unique: "
            "disambiguate by updated_at, created_at and selected_agent, or ask the operator. Read-only."
        )
    )
    async def list_chats(
        project_id: str | None = None,
        workspace_id: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        target_project_id, target_workspace_id = _require_explicit_target(
            project_id, workspace_id, tool="list_chats"
        )
        if isinstance(limit, bool) or not 1 <= limit <= LIST_CHATS_MAX_LIMIT:
            raise ValueError(f"list_chats: limit must be an integer between 1 and {LIST_CHATS_MAX_LIMIT}.")
        payload = await client.get_json(
            "/api/chats", params={"project_id": target_project_id, "workspace_id": target_workspace_id}
        )
        all_chats = payload.get("chats", []) if isinstance(payload, dict) else []
        returned = all_chats[:limit]
        return {
            "project_id": target_project_id,
            "workspace_id": target_workspace_id,
            "chats": returned,
            "total": len(all_chats),
            "returned": len(returned),
            "truncated": len(all_chats) > len(returned),
        }

    @mcp.tool(
        description=(
            "List the Runs of one Chat, in whichever Workspace owns that Chat (no "
            "project_id/workspace_id is taken): ALL non-terminal Runs (queued, running, "
            "waiting_for_human_approval -- a Chat may have several) plus the terminal_limit (1..20, "
            "default 5) most recent terminal Runs (completed, failed; a cancelled Run is failed with "
            "executor_cancelled). Newest first within each group. Each Run carries run_result "
            "(succeeded/awaiting_user/blocked/turn_completed/plan_rejected/failed/...): "
            "status=completed does NOT by itself mean success (plan_rejected is a normal end by "
            "the operator's decision: not a failure, not a success). Use the returned run_id with "
            "get_chat_run_status or cancel_chat_run. No deeper history. Read-only. Fails if the "
            "Chat is not found."
        )
    )
    async def list_chat_runs(chat_id: str, terminal_limit: int = 5) -> dict[str, Any]:
        if not chat_id or not chat_id.strip():
            raise ValueError("list_chat_runs: chat_id must not be blank.")
        if isinstance(terminal_limit, bool) or not 1 <= terminal_limit <= LIST_CHAT_RUNS_MAX_TERMINAL_LIMIT:
            raise ValueError(
                f"list_chat_runs: terminal_limit must be an integer between 1 and "
                f"{LIST_CHAT_RUNS_MAX_TERMINAL_LIMIT}."
            )
        project_id, workspace_id, _chat = await _resolve_chat_owner(client, chat_id)
        payload = await client.get_json(
            f"/api/chats/{chat_id}/runs",
            params={"project_id": project_id, "workspace_id": workspace_id, "terminal_limit": terminal_limit},
        )
        executions = payload.get("executions", []) if isinstance(payload, dict) else []
        non_terminal = [run for run in executions if run.get("status") in _NON_TERMINAL_RUN_STATUSES]
        terminal = [run for run in executions if run.get("status") not in _NON_TERMINAL_RUN_STATUSES]
        return {
            "chat_id": chat_id,
            "project_id": project_id,
            "workspace_id": workspace_id,
            "non_terminal_runs": non_terminal,
            "recent_terminal_runs": terminal,
            "terminal_limit": terminal_limit,
        }


# ---------------------------------------------------------------------------
# SS5.7.B -- Direct internal-boundary Tool actions, read-only, already
# reachable by a human Tools-overlay click.
#
# Scope note (SS5.5/SS5.7/AC9): only Git is Workspace-scoped. Docker,
# PostgreSQL, WordPress, and Telegram's bot_info/webhook_info are
# platform-global by pre-existing design -- their descriptions below must
# not claim or imply Workspace scoping.
#
# Remote-exposure note (Phase 2 ADR SS5.6/AC6): the four platform-global
# categories are excluded from the Streamable HTTP transport -- reachable
# by anyone holding a network-transmitted bearer credential, a materially
# larger population than "already has VPS shell access" -- while stdio
# keeps full Phase 1 parity. `run_git_tool` is Workspace-scoped and is
# never gated by this parameter.
# ---------------------------------------------------------------------------


def _register_internal_tool_actions(
    mcp: FastMCP,
    config: AdapterConfig,
    client: BackendClient,
    *,
    include_platform_global_tools: bool,
) -> None:
    @mcp.tool(
        description=(
            "Run a read-only Git action (status or log) against the configured Workspace's "
            "own repository. Workspace-scoped."
        )
    )
    async def run_git_tool(action: Literal["status", "log"]) -> dict[str, Any]:
        payload = {"project_id": config.project_id, "workspace_id": config.workspace_id, "action": action}
        return await client.post_json("/api/tools/git/run", json=payload)

    if not include_platform_global_tools:
        return

    @mcp.tool(
        description=(
            "Run a read-only Docker Compose action (list containers or images) against this "
            "VPS's own Docker install. Platform-global: not scoped to the configured Workspace "
            "-- every adapter instance on this VPS returns the same result."
        )
    )
    async def run_docker_tool(action: Literal["containers", "images"]) -> dict[str, Any]:
        return await client.post_json("/api/tools/docker/run", json={"action": action})

    @mcp.tool(
        description=(
            "Run a read-only PostgreSQL action (database overview or table list) against "
            "CraftCore's own Postgres database. Platform-global: not scoped to the configured "
            "Workspace -- every adapter instance returns the same result."
        )
    )
    async def run_postgres_tool(action: Literal["overview", "tables"]) -> dict[str, Any]:
        return await client.post_json("/api/tools/postgres/run", json={"action": action})

    @mcp.tool(
        description=(
            "Run a read-only WordPress action (site info or list posts) against the one "
            "operator-configured WordPress site. Platform-global: not scoped to the configured "
            "Workspace -- every adapter instance returns the same result."
        )
    )
    async def run_wordpress_tool(action: Literal["site_info", "list_posts"]) -> dict[str, Any]:
        return await client.post_json("/api/tools/wordpress/run", json={"action": action})

    @mcp.tool(
        description=(
            "Run a read-only Telegram bot action (bot info or webhook info) against the one "
            "operator-configured Telegram bot. Platform-global: not scoped to the configured "
            "Workspace -- every adapter instance returns the same result. Never sends a message "
            "-- Telegram send is an external-boundary action, reachable only through "
            "send_chat_turn and existing human approval."
        )
    )
    async def run_telegram_bot_tool(action: Literal["bot_info", "webhook_info"]) -> dict[str, Any]:
        return await client.post_json("/api/tools/telegram_bot/run", json={"action": action})


# ---------------------------------------------------------------------------
# SS5.7.C -- Workspace Memory upload: additive, not WUP-governed.
# ---------------------------------------------------------------------------


def _register_workspace_memory_tool(mcp: FastMCP, config: AdapterConfig, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "Upload one document into the Workspace Memory of the Workspace you name explicitly: "
            "project_id AND workspace_id are both REQUIRED (get them from get_workspace_snapshot or "
            "list_projects); without them the call fails and nothing is written. The document goes "
            "into that Workspace, never a default one (not the adapter's configured Workspace, not "
            "the browser selection). "
            "content_base64 is the document's raw bytes, base64-encoded. Does not delete "
            "or replace any existing document -- Workspace Memory deletion is excluded from "
            "Phase 1 (docs/decisions/craftcore-mcp-integration-phase1-adr.md SS5.7/SS5.11)."
        )
    )
    async def upload_workspace_memory_document(
        filename: str,
        content_base64: str,
        mime_type: str | None = None,
        kind: Literal["temporary", "persistent"] | None = None,
        expires_at: str | None = None,
        project_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        target_project_id, target_workspace_id = _require_explicit_target(
            project_id, workspace_id, tool="upload_workspace_memory_document"
        )
        try:
            content = base64.b64decode(content_base64, validate=True)
        except binascii.Error as exc:
            raise ValueError(f"content_base64 is not valid base64: {exc}") from exc

        result = await client.post_multipart(
            "/api/workspace-memory/upload",
            data={
                "project_id": target_project_id,
                "workspace_id": target_workspace_id,
                "kind": kind,
                "expires_at": expires_at,
            },
            files={"files": (filename, content, mime_type or "application/octet-stream")},
        )
        return result


# ---------------------------------------------------------------------------
# Phase 5 ADR SS5.3 -- Orchestrator recommendation: the one new Tool this
# phase adds. Modeled as a Tool, not a Resource (Phase 5 ADR SS4 Option F):
# it runs a real agent CLI process on every call, not a cheap idempotent
# read. Inherits, unmodified, the wrapped endpoint's own agent-eligibility
# gate and per-Workspace in-flight guard (main.py) -- this function adds no
# gate of its own.
# ---------------------------------------------------------------------------


def _register_orchestrator_tool(mcp: FastMCP, config: AdapterConfig, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "Request a fresh, read-only, one-shot 'what next' recommendation from the given "
            "(or the Workspace's default) agent, computed from the configured Workspace's real "
            "current state. Never creates, mutates, or persists anything. A concurrent call "
            "against the same Workspace is rejected, not queued or coalesced."
        )
    )
    async def get_orchestrator_recommendation(selected_agent: str | None = None) -> dict[str, Any]:
        payload = {
            "project_id": config.project_id,
            "workspace_id": config.workspace_id,
            "selected_agent": selected_agent,
        }
        return await client.post_json("/api/workspace-orchestrator/recommendation", json=payload)


# ---------------------------------------------------------------------------
# Phase 7 ADR SS5.2 -- Canonical Project Context: the one new Tool this
# Phase adds. A narrow, explicit exception to Phase 5 SS4 Option C's own
# cost-based Tool/Resource convention -- this capability performs no agent
# invocation and costs no more than craftcore://workspace-snapshot already
# does, but is a Tool here only because a Tool-only client (ChatGPT) cannot
# reach a Resource at all (Phase 7 ADR SS2/SS9). Registered unconditionally
# on both transports, never gated by include_platform_global_tools, and
# accepts no arguments -- only the adapter's own configured identity is
# ever used (SS5.5, unchanged). A thin 1-call wrapper of the new
# GET /api/workspace-context endpoint, exactly like every other Tool here.
# ---------------------------------------------------------------------------


def _register_workspace_context_tool(mcp: FastMCP, config: AdapterConfig, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "Get the configured Workspace's canonical, bounded, structured current context in one "
            "call: Project goal/architecture notes/lifecycle/Milestones, Workspace Memory document "
            "count, up to five most recent Artifacts/Chat Runs/Agent Interaction Sessions/Workspace "
            "Update Proposal decisions, and every currently-pending external-boundary operation "
            "awaiting human approval. Always fresh (never cached), never mutates anything. If one "
            "underlying source fails, its own entry appears in source_errors and every other "
            "source's data is still returned."
        )
    )
    async def get_project_context() -> dict[str, Any]:
        return await client.get_json(
            "/api/workspace-context",
            params={"project_id": config.project_id, "workspace_id": config.workspace_id},
        )


# ---------------------------------------------------------------------------
# Phase 9 ADR SS5.1/SS5.2 -- the current Platform Selection: the server-
# resolved projection of the frontend's already-existing Project/Workspace
# selection (`selectedProjectId`/`selectedWorkspaceId`, main.tsx), made
# visible outside the browser tab via `PlatformSelectionStore`/`GET /api/
# platform-selection`. `_resolve_current_platform_selection()` is the one
# shared resolution step `get_workspace_snapshot` and the three Phase 8
# drill-down Tools (SS5.4) all call fresh on every invocation -- it never
# falls back to `config.project_id`/`config.workspace_id` on a 404, since
# that would silently reintroduce the exact staleness this Phase exists to
# remove (SS5.2 step 2).
# ---------------------------------------------------------------------------


async def _resolve_current_platform_selection(client: BackendClient) -> tuple[str, str]:
    try:
        selection = await client.get_json("/api/platform-selection")
    except BackendError as exc:
        if exc.status_code == 404:
            raise ValueError(
                "No CraftCore Project/Workspace is currently selected on the platform. "
                "Open CraftCore in a browser and select a Project first."
            ) from exc
        raise
    return selection["project_id"], selection["workspace_id"]


def _register_workspace_snapshot_tool(mcp: FastMCP, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "Get the current Workspace Snapshot -- the same Project/Workspace an operator has "
            "currently selected in the CraftCore browser UI right now, not a Workspace fixed at "
            "adapter configuration time. Identity (project_id/workspace_id/project_name/"
            "workspace_name), lifecycle (goal/architecture notes/Milestones), Workspace Memory "
            "document count and full list, Artifact count and full list, and active runtime "
            "sessions. Always fresh (never cached). Fails with a clear error if no Project has "
            "been selected on the platform yet."
        )
    )
    async def get_workspace_snapshot() -> dict[str, Any]:
        project_id, workspace_id = await _resolve_current_platform_selection(client)
        return await client.get_json(
            "/api/workspace-snapshot",
            params={"project_id": project_id, "workspace_id": workspace_id},
        )


# ---------------------------------------------------------------------------
# Phase 8 ADR SS5.3 -- Chat Run & Artifact drill-down: the three new Tools
# this Phase adds. Each is a thin wrapper of an already-existing, already-
# Workspace-scoped Resource/backend call (SS2.2), reusing that existing
# logic rather than duplicating it -- `get_chat_run_status` calls
# `_read_chat_run()` directly, the same function `craftcore://chat-runs/
# {run_id}` already uses, so its Workspace-ownership guard sequence is
# never reimplemented. All three are Workspace-scoped, never
# platform-global, so -- like `run_git_tool`/`get_project_context` -- they
# are registered unconditionally on both transports, never gated by
# include_platform_global_tools (SS5.4). None declares a
# `project_id`/`workspace_id` parameter (SS5.5, unchanged).
#
# Phase 9 ADR SS5.4: all three now resolve their Workspace identity from
# the current Platform Selection (`_resolve_current_platform_selection()`),
# fresh on every call, instead of the adapter's static `config` -- the
# guard algorithm, backend endpoints, and response shapes are unchanged.
# ---------------------------------------------------------------------------


def _register_chat_run_and_artifact_drilldown_tools(mcp: FastMCP, config: AdapterConfig, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "Get one Chat Run's live status/outcome by id, in the Workspace that owns the Run's "
            "Chat (Run -> Chat -> Workspace; independent of the browser selection and of the "
            "adapter's configured Workspace) -- richer "
            "than a craftcore://chat-runs/history entry (includes stdout_tail/stderr_tail/"
            "failure_reason and per-run git diff-stat/changed-files). "
            "Read run_result (queued/running/waiting_for_approval/succeeded/awaiting_user/blocked/"
            "turn_completed/plan_rejected/cancelled/timed_out/interrupted/failed) to learn how a Run "
            "ended (plan_rejected: the operator rejected the Plan and the platform stopped the "
            "Run -- a normal end by operator decision, neither failed nor succeeded): "
            "status=completed alone does NOT mean success -- only run_result=succeeded does "
            "(terminal_reason and run_result_legacy explain it; final_report_artifact_id is the "
            "canonical final report, readable with get_artifact/read_artifact). "
            "Fails (returns no field "
            "of the run) if the owning Chat cannot be established."
        )
    )
    async def get_chat_run_status(run_id: str) -> dict[str, Any]:
        _project_id, _workspace_id, payload = await _resolve_run_owner(client, run_id)
        return payload

    @mcp.tool(
        description=(
            "Get one Artifact's metadata (filename, mime_type, size, provenance) by id in the "
            "current Workspace."
        )
    )
    async def get_artifact(artifact_id: str) -> dict[str, Any]:
        project_id, workspace_id = await _resolve_current_platform_selection(client)
        return await client.get_json(
            f"/api/artifacts/{artifact_id}", params={"project_id": project_id, "workspace_id": workspace_id}
        )

    @mcp.tool(
        description=(
            "Get one Artifact's raw content by id in the current Workspace. Returns "
            "content_base64 -- the Artifact's raw bytes, base64-encoded, since a Tool result must "
            "be JSON-serializable -- alongside its mime_type and size in bytes. A large Artifact "
            "(up to the existing 220 MiB storage limit) produces a correspondingly large "
            "content_base64 payload; call get_artifact first if only metadata is needed."
        )
    )
    async def read_artifact(artifact_id: str) -> dict[str, Any]:
        project_id, workspace_id = await _resolve_current_platform_selection(client)
        content, mime_type = await client.get_bytes(
            f"/api/artifacts/{artifact_id}/download", params={"project_id": project_id, "workspace_id": workspace_id}
        )
        return {
            "artifact_id": artifact_id,
            "mime_type": mime_type,
            "size": len(content),
            "content_base64": base64.b64encode(content).decode("ascii"),
        }


# ---------------------------------------------------------------------------
# Phase 10 ADR SS5.1/SS5.2 -- Agent Discovery: the one new Tool this Phase
# adds. A thin, one-call, argument-less wrapper of the same existing
# backend call (`GET /api/agents`) the `craftcore://agents` Resource
# already makes (`server.py:704-706` below) -- reused, not duplicated. A
# narrow, explained exception to Phase 5 SS4 Option C's own cost-based
# Tool/Resource convention, applying the same principle Phase 7 SS5.2
# already established for `get_project_context`: a Tool here only because
# a Tool-only client (ChatGPT) cannot reach a Resource at all (Phase 10
# ADR SS2/SS5.2). Registered unconditionally on both transports, never
# gated by include_platform_global_tools (SS5.4) -- platform-global, not
# Workspace-scoped (SS5.5), so it accepts no arguments and never touches
# `config`. Introduces no second agent registry/model: the response is
# `AgentListResponse` unchanged (`models.py:698-699`), passed through
# byte-for-byte, exactly like `craftcore://agents` already does.
# ---------------------------------------------------------------------------


def _register_agent_discovery_tool(mcp: FastMCP, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "List every CraftCore chat agent and its current status -- the same "
            "platform-global data already exposed by the craftcore://agents Resource, made "
            "reachable here for Tool-only clients that cannot read Resources. Each entry's "
            "id is the only field valid as start_chat's selected_agent -- never name, and "
            "never providers[].id."
        )
    )
    async def list_agents() -> dict[str, Any]:
        return await client.get_json("/api/agents")


# ---------------------------------------------------------------------------
# Phase 12 ADR SS4.3/SS4.11 -- Execution Role discovery: the one new Tool
# this Phase adds. A thin, one-call, argument-less wrapper of the existing
# `GET /api/execution-roles` backend endpoint (main.py) -- the same
# canonical, backend-owned, platform-global Execution Role inventory the
# browser composer's Role selector already reads. Same Tool-vs-Resource and
# platform-global rationale Phase 10's `list_agents` established (ADR
# SS4.3): a Tool because a Tool-only client (ChatGPT) cannot read a
# Resource, argument-less because the inventory has no Workspace dimension,
# and it never touches `config`. Introduces no second Role registry: the
# response is `CanonicalExecutionRoleListResponse` passed through
# byte-for-byte. Read-only -- never reads `platform_roles`, never creates,
# edits, or deletes a Role, never mutates `roles/*.md` or `AGENTS.md`. The
# backend re-validates every submitted Role name at `POST /api/chat` time
# regardless of this endpoint (ADR SS4.5/SS5), so a name discovered here is
# never trusted merely because it came from here.
# ---------------------------------------------------------------------------


def _register_execution_role_discovery_tool(mcp: FastMCP, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "List every canonical CraftCore execution Role by name -- the same "
            "platform-global inventory the CraftCore composer's Role selector uses. Each "
            "returned name is a valid value for send_chat_turn's "
            'role_selection={"state": "role", "role": ...}. Read-only: creates, edits, or '
            "deletes no Role, and never reflects Prompt Builder library roles. The "
            "backend remains the sole authority on Role validity and re-checks every "
            "submitted name when the Chat Run is actually started."
        )
    )
    async def list_execution_roles() -> dict[str, Any]:
        return await client.get_json("/api/execution-roles")


# ---------------------------------------------------------------------------
# Platform Capabilities ADR SS4.6 -- selective read of the canonical catalog
# of what CraftCore can do now: the one new Tool this ADR adds. A thin
# pass-through of the two existing backend GETs
# (`/api/platform-capabilities[/{domain_id}]`) -- no file access, no cache,
# no adapter-side logic; the backend response is returned as-is. Same
# Tool-only-client rationale as `list_agents`/`list_execution_roles`.
# Registered unconditionally on both transports, never gated by
# include_platform_global_tools (it is safe read-only data, not one of the
# four execution categories). Descriptive only: never an authorization.
# ---------------------------------------------------------------------------


def _register_platform_capabilities_tool(mcp: FastMCP, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "Check what CraftCore can currently do and which access path (ui/mcp/agent/api) and Tool "
            "to use. Call it FIRST without `domain` to get the compact domain index, then call it "
            "again with a domain id from that index to get that domain's capabilities, access "
            "identifiers, and significant limits. A capability absent from the catalog is not "
            "currently supported. The data is descriptive only and is not a permission: it never "
            "means a call is allowed in the current Workspace, Role, Run, or approval state -- the "
            "backend's own checks remain authoritative. Tool parameters are not described here; "
            "see tools/list."
        )
    )
    async def get_platform_capabilities(domain: str | None = None) -> dict[str, Any]:
        if domain is None or not domain.strip():
            return await client.get_json("/api/platform-capabilities")
        return await client.get_json(f"/api/platform-capabilities/{quote(domain.strip(), safe='')}")


# ---------------------------------------------------------------------------
# Phase 11 ADR SS5.1-SS5.4 -- Pending External Operation approval: the one
# new Tool this Phase adds. Approve-only, narrowly scoped to an id -- it
# creates, modifies, and rejects nothing. `_approve_pending_external_
# operation_if_owned()` is deliberately one non-separable function (SS5.2's
# "unified, non-separable function" requirement, mirroring
# `_ensure_chat_in_configured_workspace()` above): it always performs the
# Workspace-ownership check (reusing the existing, already Workspace-scoped
# `GET /api/tool-invocations/pending` -- the same list the browser Pending
# Operations UI already reads, per ADR SS4 option D1) before it can ever
# reach the existing, unmodified `POST .../approve` endpoint. There is no
# code path that calls approve without having first confirmed the id is
# present among that Workspace's own non-terminal operations. Registered
# unconditionally on both transports, never gated by
# include_platform_global_tools (SS5.7) -- Workspace-scoped like
# `run_git_tool`/`get_project_context`, not platform-global.
# ---------------------------------------------------------------------------


async def _approve_pending_external_operation_if_owned(
    client: BackendClient, project_id: str, workspace_id: str, operation_id: str
) -> dict[str, Any]:
    pending_payload = await client.get_json(
        "/api/tool-invocations/pending",
        params={"project_id": project_id, "workspace_id": workspace_id},
    )
    operations = pending_payload.get("operations", []) if isinstance(pending_payload, dict) else []
    if not any(operation.get("id") == operation_id for operation in operations):
        raise ValueError(
            f"Pending External Operation {operation_id!r} is not a currently non-terminal "
            f"operation belonging to the targeted Workspace (project_id={project_id!r}, "
            f"workspace_id={workspace_id!r})."
        )
    return await client.post_json(f"/api/tool-invocations/pending/{operation_id}/approve")


def _register_pending_external_operation_approval_tool(
    mcp: FastMCP, config: AdapterConfig, client: BackendClient
) -> None:
    @mcp.tool(
        description=(
            "Approve an already-existing Pending External Operation (PEO), identified by its id, "
            "in the Workspace you name explicitly: project_id AND workspace_id are both REQUIRED "
            "(the Workspace that owns the PEO -- e.g. the project_id/workspace_id of the Run's "
            "Chat); they only locate and guard the PEO and never change its ownership. Without "
            "them, or if the PEO is not pending in that Workspace, the call fails before the "
            "approval endpoint is contacted. This does not create, modify, or select a PEO's "
            "tool, action, params, Artifact, or destination -- those are already fixed and "
            "immutable from when the PEO was prepared. If operation_id does not identify a "
            "currently non-terminal PEO belonging to the named Workspace, this Tool fails "
            "before contacting the approval endpoint and produces no external side effect. To "
            "decline, do not call this Tool -- the PEO remains pending, resolvable only through "
            "the existing CraftCore browser UI's Reject. "
            # PEO Enforcement Foundation (docs/decisions/
            # peo-enforcement-foundation-adr.md SS5.9/SS7/SS13): the shared
            # approve endpoint's semantics changed -- resolving the current
            # approval boundary now also resumes the paused chat run.
            "Once every operation of the agent's current approval boundary is resolved, "
            "CraftCore automatically resumes that same paused chat run in its original "
            "provider-native session; the agent continues its task and the chat run reaches "
            "its final state without any further message."
        )
    )
    async def approve_pending_external_operation(
        operation_id: str,
        project_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        target_project_id, target_workspace_id = _require_explicit_target(
            project_id, workspace_id, tool="approve_pending_external_operation"
        )
        return await _approve_pending_external_operation_if_owned(
            client, target_project_id, target_workspace_id, operation_id
        )


# ---------------------------------------------------------------------------
# Phase 13 ADR SS6/SS6a/SS11/SS12/SS13 -- Project & Milestone Control: the
# six new Tools this Phase adds. `list_projects` is platform-wide discovery,
# argument-less. The other five each address one specific, already-existing
# Project via an explicit, client-supplied `project_id` -- the one narrow,
# named exception to SS5.5 this Phase introduces (SS6a; see this module's
# own docstring above). None of the six declares `workspace_id`.
#
# Every mutation Tool below (`rename_project`, `update_project_lifecycle`,
# `create_milestone`, `update_milestone`) is a thin, 1:1 wrapper of one
# existing backend endpoint -- no MCP-side merge/read-modify-write logic,
# no domain validation duplicated beyond what `_find_project_or_raise()`
# performs (SS12: "update_project_lifecycle does not read current Project
# state before sending" refers to lifecycle *field values* -- this shared
# guard never reads or forwards `goal`/`architecture_notes`/
# `current_stage_milestone_id`/Milestone fields, only the target Project's
# own `id`, purely to fail closed on an unknown `project_id` before any
# write reaches the backend, per SS18's error contract and SS26 Required
# Test 11's uniform-ValueError requirement across all five Project-
# addressing Tools). `update_project_lifecycle` and `update_milestone` are
# both full-replace operations, mirroring the backend's own full-replace
# contract (SS12/SS13) -- their descriptions say so explicitly; the adapter
# never supplies a hidden default for an omitted lifecycle field and never
# fetches/merges the caller's unspecified values.
#
# Registered unconditionally on both transports, never gated by
# include_platform_global_tools (SS13: "real CraftCore project work", the
# same rationale already applied to `get_project_context`/`list_agents`/
# `list_execution_roles`).
# ---------------------------------------------------------------------------


async def _find_project_or_raise(client: BackendClient, project_id: str) -> dict[str, Any]:
    """Phase 13 ADR SS11/SS18/SS26 Required Test 11: the shared "does this
    project_id identify an existing Project" check every one of the five
    Project-addressing Tools performs first -- for `get_project`, this
    check *is* the read; for the four mutation Tools, it is a fail-closed
    guard performed before the Tool's own single write call, so an unknown
    project_id fails with `ValueError` without any write reaching the
    backend (SS18). Reuses the same existing, unfiltered `GET /api/projects`
    the browser frontend and the `craftcore://project` Resource
    (server.py:982-988 above) already call and filter locally -- no new
    backend endpoint. Only the matched Project's `id` is used to decide
    pass/fail; none of its other fields is read into any outgoing request
    body, so this guard never performs the lifecycle/Milestone
    read-modify-write merge SS12/SS13 explicitly prohibit.
    """
    projects_payload = await client.get_json("/api/projects")
    projects_list = projects_payload.get("projects", []) if isinstance(projects_payload, dict) else []
    matching = next((project for project in projects_list if project.get("id") == project_id), None)
    if matching is None:
        raise ValueError(f"Project {project_id!r} was not found.")
    return matching


def _register_project_milestone_tools(mcp: FastMCP, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "List every Project visible on this platform, each with its full lifecycle "
            "(goal, architecture_notes, current_stage_milestone_id, milestones[]) and "
            "workspaces[]. Platform-wide discovery -- takes no project_id and is not limited to "
            "any single configured Workspace."
        )
    )
    async def list_projects() -> dict[str, Any]:
        return await client.get_json("/api/projects")

    @mcp.tool(
        description=(
            "Get one Project by its explicit project_id, including its full lifecycle "
            "(goal, architecture_notes, current_stage_milestone_id, milestones[]) and "
            "workspaces[]. Fails with a clear error if project_id does not identify an "
            "existing Project."
        )
    )
    async def get_project(project_id: str) -> dict[str, Any]:
        return {"project": await _find_project_or_raise(client, project_id)}

    @mcp.tool(
        description=(
            "Rename an existing Project, identified by its explicit project_id. Only the "
            "name changes -- lifecycle and Milestones are untouched. Fails if project_id does "
            "not identify an existing Project, or if name is empty."
        )
    )
    async def rename_project(project_id: str, name: str) -> dict[str, Any]:
        await _find_project_or_raise(client, project_id)
        return await client.patch_json(f"/api/projects/{project_id}", json={"name": name})

    @mcp.tool(
        description=(
            "Replace an existing Project's lifecycle in full, identified by its explicit "
            "project_id. FULL REPLACEMENT: goal, architecture_notes, and "
            "current_stage_milestone_id are all three required on every call and are all "
            "three set to exactly what is passed -- there is no partial update. To change "
            "only one of the three, first read the Project's current lifecycle (get_project "
            "or list_projects) and pass the other two values back unchanged in this same "
            "call; this Tool never reads current Project state or merges partial input "
            "itself, and cannot verify that such a prior read actually happened. "
            "current_stage_milestone_id must be either the id of an existing Milestone of "
            "this same Project, or the empty string to leave the current stage unset -- any "
            "other value fails. Fails if project_id does not identify an existing Project."
        )
    )
    async def update_project_lifecycle(
        project_id: str,
        goal: str,
        architecture_notes: str,
        current_stage_milestone_id: str,
    ) -> dict[str, Any]:
        await _find_project_or_raise(client, project_id)
        payload = {
            "goal": goal,
            "architecture_notes": architecture_notes,
            "current_stage_milestone_id": current_stage_milestone_id,
        }
        return await client.patch_json(f"/api/projects/{project_id}/lifecycle", json=payload)

    @mcp.tool(
        description=(
            "Create a new Milestone under an existing Project, identified by its explicit "
            "project_id. id is backend-generated and returned as part of the updated "
            "Project's lifecycle.milestones[]. description/status/notes default to "
            'empty/"planned"/empty when omitted. Fails if project_id does not identify an '
            "existing Project."
        )
    )
    async def create_milestone(
        project_id: str,
        title: str,
        description: str = "",
        status: Literal["planned", "completed"] = "planned",
        notes: str = "",
    ) -> dict[str, Any]:
        await _find_project_or_raise(client, project_id)
        payload = {"title": title, "description": description, "status": status, "notes": notes}
        return await client.post_json(f"/api/projects/{project_id}/milestones", json=payload)

    @mcp.tool(
        description=(
            "Replace an existing Milestone in full, identified by its explicit project_id "
            "and milestone_id. FULL REPLACEMENT: title, description, status, and notes are "
            "all four set to exactly what is passed -- there is no partial update, and an "
            "omitted description/status/notes resets that field to its default "
            '(empty/"planned"/empty) rather than preserving its current value. To change '
            "only one field, first read the Milestone's current values (get_project or "
            "list_projects, in lifecycle.milestones[]) and pass the others back unchanged. "
            "Fails if project_id does not identify an existing Project, or if milestone_id "
            "does not identify an existing Milestone of that same Project."
        )
    )
    async def update_milestone(
        project_id: str,
        milestone_id: str,
        title: str,
        description: str = "",
        status: Literal["planned", "completed"] = "planned",
        notes: str = "",
    ) -> dict[str, Any]:
        await _find_project_or_raise(client, project_id)
        payload = {"title": title, "description": description, "status": status, "notes": notes}
        return await client.patch_json(
            f"/api/projects/{project_id}/milestones/{milestone_id}", json=payload
        )


# ---------------------------------------------------------------------------
# Phase 14 ADR SS6/SS9/SS10/SS11/SS12 -- Managed Chat Run Preparation: the
# six new Tools this Phase adds. Zero new backend endpoints -- every one of
# the six is a thin wrapper of an already-existing backend call (ADR SS3.2-
# SS3.5), reusing already-existing backend authority rather than
# duplicating it. Registered unconditionally on both transports, never
# gated by include_platform_global_tools -- Workspace-scoped
# (`get_chat`/`update_chat_model_selection`/the managed-machine discovery
# Tools) or platform-wide-but-not-host-infrastructure
# (`get_model_catalog`/`refresh_model_catalog`), the same rationale already
# applied to `get_project_context`/`list_agents`/`list_execution_roles`
# (ADR SS12 remote-transport justification).
# ---------------------------------------------------------------------------


def _project_model_catalog(payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 14 ADR SS11 Blocker 3: the exact safe MCP projection of a
    `ProviderModelCatalogResponse`. `last_refresh_error` is excluded from
    this projection entirely -- never forwarded, never embedded in any
    other field -- because it is independently confirmed to carry raw
    Python exception text and, for some providers, raw provider HTTP
    response bodies (apps/server/app/model_catalog_store.py), neither of
    which passes through any proven redaction boundary. `last_refresh_failed`
    is the only trace of it that crosses the MCP boundary: a derived
    boolean, computed here, that cannot by construction carry the original
    string's content. Every other field is already safe by construction
    (structured, not free-text) and is passed through unchanged.
    """

    models = payload.get("models", []) if isinstance(payload, dict) else []
    return {
        "provider_id": payload.get("provider_id") if isinstance(payload, dict) else None,
        "models": models,
        "refreshed_at": payload.get("refreshed_at") if isinstance(payload, dict) else None,
        "last_refresh_attempted_at": payload.get("last_refresh_attempted_at") if isinstance(payload, dict) else None,
        "last_refresh_succeeded_at": payload.get("last_refresh_succeeded_at") if isinstance(payload, dict) else None,
        "last_refresh_failed": (payload.get("last_refresh_error") is not None) if isinstance(payload, dict) else False,
    }


def _register_run_preparation_tools(mcp: FastMCP, config: AdapterConfig, client: BackendClient) -> None:
    @mcp.tool(
        description=(
            "Get one Chat by its explicit chat_id, in whichever Workspace owns it (no "
            "project_id/workspace_id is taken) -- the exact, "
            "full ChatSummary projection (id, title, created_at, updated_at, selected_agent, "
            "title_manually_edited, title_auto_generated, project_id, workspace_id, "
            "selected_model, selected_reasoning_effort). Fails with a clear error if chat_id "
            "does not identify a Chat."
        )
    )
    async def get_chat(chat_id: str) -> dict[str, Any]:
        _project_id, _workspace_id, chat = await _resolve_chat_owner(client, chat_id)
        return {"chat": chat}

    with warnings.catch_warnings():
        # Phase 14 ADR SS10/SS20: both selected_model and
        # selected_reasoning_effort default to the same non-JSON-
        # serializable `_OMITTED` sentinel (see its own docstring above) --
        # suppressed for the same reason send_chat_turn's role_selection
        # default already is.
        warnings.filterwarnings(
            "ignore",
            message="Default value .* is not JSON serializable",
            category=PydanticJsonSchemaWarning,
        )

        @mcp.tool(
            description=(
                "Update an existing, idle Chat's next-Run Model/Reasoning selection, in whichever "
                "Workspace owns the Chat (no project_id/workspace_id is taken; discover valid "
                "values with get_model_catalog). "
                "selected_model/selected_reasoning_effort are each independently tracked: omit "
                "a parameter entirely to leave that field untouched; pass it as an explicit "
                "null to reset it (null selected_model resets to Provider Default and also "
                "clears selected_reasoning_effort); pass an explicit string to set it. Fails "
                "with a clear error if chat_id does not identify a Chat, if a Run is currently active for this Chat, or if the resulting "
                "selection fails backend model/reasoning validation."
            )
        )
        async def update_chat_model_selection(
            chat_id: str,
            selected_model: str | None = _OMITTED,
            selected_reasoning_effort: str | None = _OMITTED,
        ) -> dict[str, Any]:
            # Phase 14 ADR SS10/SS16 -- independently discovered
            # cross-Workspace mutation gap: PATCH /api/chats/{chat_id}/model
            # performs no Workspace-ownership check of its own, so this
            # guard (identical to list_chat_messages's own use of it above)
            # runs before any PATCH request is sent.
            await _resolve_chat_owner(client, chat_id)
            payload: dict[str, Any] = {}
            if selected_model is not _OMITTED:
                payload["selected_model"] = selected_model
            if selected_reasoning_effort is not _OMITTED:
                payload["selected_reasoning_effort"] = selected_reasoning_effort
            return await client.patch_json(f"/api/chats/{chat_id}/model", json=payload)

    @mcp.tool(
        description=(
            "Get the current Model Catalog for one chat agent (agent_id from list_agents), as "
            "already discovered -- never triggers a fresh provider discovery (use "
            "refresh_model_catalog for that). Each catalog entry carries model_id, "
            "display_name, selectable, availability_status, discovery_source, "
            "supported_reasoning_effort_values, default_reasoning_effort, and last_known_good. "
            "last_refresh_failed is true only when the provider's most recent refresh attempt "
            "failed -- the raw error detail is never exposed here. Fails with a clear error if "
            "agent_id does not support Model/Reasoning selection."
        )
    )
    async def get_model_catalog(agent_id: str) -> dict[str, Any]:
        payload = await client.get_json(f"/api/agents/{agent_id}/models")
        return _project_model_catalog(payload)

    @mcp.tool(
        description=(
            "Trigger a fresh, explicit Model Catalog discovery for one chat agent (agent_id "
            "from list_agents) and return the refreshed catalog, in the same shape as "
            "get_model_catalog. Read-only with respect to Chat state: never changes any Chat's "
            "currently selected model/reasoning, never affects an active Run. Fails with a "
            "clear error if agent_id does not support Model/Reasoning selection."
        )
    )
    async def refresh_model_catalog(agent_id: str) -> dict[str, Any]:
        payload = await client.post_json(f"/api/agents/{agent_id}/models/refresh")
        return _project_model_catalog(payload)

    if _MANAGED_MACHINE_MCP is not None:
        _MANAGED_MACHINE_MCP.register_discovery_tools(mcp, config, client)


# ---------------------------------------------------------------------------
# SS5.8 -- Resources (read-only context).
#
# Implemented against the low-level `mcp._mcp_server` handlers, not the
# FastMCP `@mcp.resource()` decorator: FastMCP's decorator fixes one
# `mime_type` per registered resource/template at registration time, which
# cannot represent an Artifact's real, per-file `mime_type` (image/png vs.
# application/pdf vs. text/plain, ...) for the `.../download` Resource
# below. The low-level `read_resource` handler natively returns a
# `mime_type` per call, so it is used directly for all Resources
# (registered once, overriding the FastMCP defaults `FastMCP.__init__`
# already installed on the same `mcp._mcp_server`) rather than splitting
# Resource handling across two different registration mechanisms.
# ---------------------------------------------------------------------------


def _register_resources(mcp: FastMCP, config: AdapterConfig, client: BackendClient) -> None:
    workspace_params = {"project_id": config.project_id, "workspace_id": config.workspace_id}

    static_resources: list[types.Resource] = [
        types.Resource(
            uri=AnyUrl("craftcore://workspace-snapshot"),
            name="workspace-snapshot",
            description="The configured Workspace's current Workspace Snapshot (read-only, computed).",
            mimeType="application/json",
        ),
        types.Resource(
            uri=AnyUrl("craftcore://project"),
            name="project",
            description="The configured Project's goal, architecture notes, lifecycle, and Milestones.",
            mimeType="application/json",
        ),
        types.Resource(
            uri=AnyUrl("craftcore://chat-runs/history"),
            name="chat-runs-history",
            description="The configured Workspace's Chat Run history and Outcomes, newest first.",
            mimeType="application/json",
        ),
        types.Resource(
            uri=AnyUrl("craftcore://artifacts"),
            name="artifacts",
            description="The configured Workspace's full Artifact inventory (listing/metadata only).",
            mimeType="application/json",
        ),
        types.Resource(
            uri=AnyUrl("craftcore://tool-invocations/pending"),
            name="tool-invocations-pending",
            description=(
                "Pending External Operations currently awaiting human approval in the "
                "configured Workspace. Read-only: grants no ability to approve/reject/create one."
            ),
            mimeType="application/json",
        ),
        types.Resource(
            uri=AnyUrl("craftcore://agents"),
            name="agents",
            description="Every CraftCore chat agent id and its current status. Platform-global.",
            mimeType="application/json",
        ),
        types.Resource(
            uri=AnyUrl("craftcore://chats"),
            name="chats",
            description="Every Chat that exists in the configured Workspace.",
            mimeType="application/json",
        ),
        types.Resource(
            uri=AnyUrl("craftcore://workspace-update-proposal-decisions"),
            name="workspace-update-proposal-decisions",
            description=(
                "The configured Workspace's most recent Workspace Update Proposal decisions "
                "(already approved or rejected by a human), newest first. A bounded, "
                "most-recent-first view, not a full or unbounded decision history."
            ),
            mimeType="application/json",
        ),
        types.Resource(
            uri=AnyUrl("craftcore://workspace-timeline"),
            name="workspace-timeline",
            description=(
                "The configured Workspace's aggregated Work History (Chat, Terminal/Git "
                "Execution History, Artifacts, Workspace Memory), computed read-only."
            ),
            mimeType="application/json",
        ),
    ]

    resource_templates: list[types.ResourceTemplate] = [
        types.ResourceTemplate(
            uriTemplate="craftcore://artifacts/{artifact_id}",
            name="artifact-metadata",
            description="One Artifact's metadata (filename, mime_type, size, provenance) by id.",
            mimeType="application/json",
        ),
        types.ResourceTemplate(
            uriTemplate="craftcore://artifacts/{artifact_id}/download",
            name="artifact-download",
            description="One Artifact's raw content by id, with its own real mime type.",
        ),
        types.ResourceTemplate(
            uriTemplate="craftcore://chat-runs/{run_id}",
            name="chat-run",
            description=(
                "One Chat Run's live status/outcome by id (richer than craftcore://"
                "chat-runs/history: includes stdout/stderr tails, failure_reason, and "
                "per-run git diff-stat/changed-files; run_result says how the Run ended -- "
                "status=completed alone is not success). Rejects a run_id whose owning Chat "
                "does not belong to the configured Workspace."
            ),
            mimeType="application/json",
        ),
    ]

    @mcp._mcp_server.list_resources()  # noqa: SLF001 -- documented low-level extension point, see module docstring
    async def list_resources() -> list[types.Resource]:
        return static_resources

    @mcp._mcp_server.list_resource_templates()  # noqa: SLF001
    async def list_resource_templates() -> list[types.ResourceTemplate]:
        return resource_templates

    @mcp._mcp_server.read_resource()  # noqa: SLF001
    async def read_resource(uri: AnyUrl) -> list[ReadResourceContents]:
        uri_str = str(uri)

        download_match = _ARTIFACT_DOWNLOAD_URI_RE.match(uri_str)
        if download_match:
            artifact_id = download_match.group("artifact_id")
            content, mime_type = await client.get_bytes(
                f"/api/artifacts/{artifact_id}/download", params=workspace_params
            )
            return [ReadResourceContents(content=content, mime_type=mime_type)]

        metadata_match = _ARTIFACT_METADATA_URI_RE.match(uri_str)
        if metadata_match:
            artifact_id = metadata_match.group("artifact_id")
            payload = await client.get_json(f"/api/artifacts/{artifact_id}", params=workspace_params)
            return [_json_contents(payload)]

        if uri_str == "craftcore://chat-runs/history":
            payload = await client.get_json("/api/chat-runs/history", params=workspace_params)
            return [_json_contents(payload)]

        chat_run_match = _CHAT_RUN_URI_RE.match(uri_str)
        if chat_run_match:
            payload = await _read_chat_run(
                client, config.project_id, config.workspace_id, chat_run_match.group("run_id")
            )
            return [_json_contents(payload)]

        if uri_str == "craftcore://workspace-snapshot":
            payload = await client.get_json("/api/workspace-snapshot", params=workspace_params)
            return [_json_contents(payload)]

        if uri_str == "craftcore://project":
            projects_payload = await client.get_json("/api/projects")
            projects = projects_payload.get("projects", []) if isinstance(projects_payload, dict) else []
            matching = next((project for project in projects if project.get("id") == config.project_id), None)
            if matching is None:
                raise ValueError(f"Configured project_id {config.project_id!r} was not found in GET /api/projects.")
            return [_json_contents(matching)]

        if uri_str == "craftcore://artifacts":
            payload = await client.get_json("/api/artifacts", params=workspace_params)
            return [_json_contents(payload)]

        if uri_str == "craftcore://tool-invocations/pending":
            payload = await client.get_json("/api/tool-invocations/pending", params=workspace_params)
            return [_json_contents(payload)]

        if uri_str == "craftcore://agents":
            payload = await client.get_json("/api/agents")
            return [_json_contents(payload)]

        if uri_str == "craftcore://chats":
            payload = await client.get_json("/api/chats", params=workspace_params)
            return [_json_contents(payload)]

        if uri_str == "craftcore://workspace-update-proposal-decisions":
            payload = await client.get_json("/api/workspace-update-proposal-decisions", params=workspace_params)
            return [_json_contents(payload)]

        if uri_str == "craftcore://workspace-timeline":
            payload = await client.get_json("/api/workspace-timeline", params=workspace_params)
            return [_json_contents(payload)]

        raise ValueError(f"Unknown resource: {uri_str}")


async def _read_chat_run(client: BackendClient, project_id: str, workspace_id: str, run_id: str) -> Any:
    """Phase 5 ADR SS5.3/AC2/AC3: at most two backend calls, branching on
    whether the run is found.

    Call 1 (`GET /api/chat/runs/{run_id}`) is always the first and always
    the only mandatory call. If it does not find the run (an unparseable
    `run_id` raises 400, an unknown one raises 404), `client.get_json`
    itself raises `BackendError` here, which propagates unchanged to the
    caller -- processing correctly stops after this single call; there is
    no `chat_id` to extract yet and nothing to guard.

    If call 1 finds the run, its `chat_id` is checked against
    `project_id`/`workspace_id`'s own Chat list via the same
    `_ensure_chat_in_configured_workspace` guard `list_chat_messages`
    already uses (call 2, mandatory). Only if that guard succeeds is the
    run's data returned; a `run_id` whose owning `chat_id` fails it is
    rejected -- no field of that run is returned in that case either.

    `project_id`/`workspace_id` are explicit parameters, not a `config`
    closure (Phase 9 ADR SS5.4 p.2): the `craftcore://chat-runs/{run_id}`
    Resource still passes `config.project_id`/`config.workspace_id`
    unchanged, while `get_chat_run_status` now passes the current Platform
    Selection instead -- this function's own guard sequence is identical
    either way.
    """
    payload = await client.get_json(f"/api/chat/runs/{run_id}")
    chat_id = payload.get("chat_id") if isinstance(payload, dict) else None
    await _ensure_chat_in_configured_workspace(client, project_id, workspace_id, chat_id)
    return payload


def _json_contents(payload: Any) -> ReadResourceContents:
    return ReadResourceContents(content=json.dumps(payload, indent=2), mime_type="application/json")
