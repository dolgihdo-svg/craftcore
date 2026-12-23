"""Tool Invocation Registry: the second, action-level validation layer.

docs/decisions/agent-tool-invocation-foundation-adr.md SS5.2 requires a
declared invocation's `tool_id`/`action` to be validated "against
tool_registry.py's static TOOLS table and that Tool's existing action
enum, exactly as the human Tools-overlay path already validates them", and
`params` to "validate against that same existing per-action request
schema". This module is that closed enumeration: one
ToolInvocationActionSpec per (tool_id, action) pair already reachable from
the human Tools-overlay (main.py SS1825-1896), each pointing at the exact
same backend-owned Tool Execution service function SS5.6 already names.

Every real spec's params model is a closed, `extra="forbid"` Pydantic
model. Through Agent Tool Invocation Foundation Phase 1, that meant plain
and empty for every real action, because none of the five Phase 1 Tools'
existing action schemas carried any field beyond `action` itself and (git
only) workspace context -- and workspace context is always injected from
the current Chat Run, never taken from agent-declared `params`, so a
declared invocation can never target a project/workspace other than the
one the current Chat Run already belongs to. Telegram Outbound Delivery
Phase 1 (docs/decisions/telegram-outbound-delivery-phase1-adr.md SS5.2/
SS5.3) adds the first two real, non-empty ones -- `SendArtifactParams`
(one field, `artifact_id`) and `SendTextParams` (one field, `text`,
length-bounded to Telegram's own `sendMessage` ceiling) -- still no new
schema *system*: each remains a single, closed, `extra="forbid"` model,
exactly the shape ADR SS5.2 already required of a bounded Tool Action.

`register`/`unregister` exist only so acceptance tests can exercise the
generic internal/external/PEO mechanism against a test-only action "not a
real Tool" (ADR SS13 criterion 7) without adding one to tool_registry.py's
production TOOLS table. No HTTP route exposes them; they are not reachable
from any agent-facing surface.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from .artifact_store import ArtifactNotFoundError, ArtifactStore
from .browser_media_tool_execution import (
    run_capture_screenshot,
    run_capture_video,
    run_transcode_video,
)
from .docker_tool_execution import DockerToolAction, run_docker_tool_action
from .apk_tool_execution import APK_BUILD_ACTION, APK_MIME_TYPE, APK_TOOL_ID, run_apk_build
from .msi_tool_execution import MSI_BUILD_ACTION, MSI_MIME_TYPE, MSI_TOOL_ID, run_msi_build
from .git_execution_service import git_execution_service
from .git_tool_execution import GitToolAction
from .adr_review_evidence import ADR_REVIEW_ROLE, AdrReviewEvidence
from .project_adr_promotion import (
    ACCEPTED_BUT_UNPROMOTED_NOTICE,
    MAX_ADR_BYTES,
    ProjectAdrPromotionError,
    PromotionRequest,
    audit_json,
    extract_candidate_revision,
    promote_project_adr,
)
from .chat_store import AdrReviewEvidenceConflictError, chat_store
from .path_safety import sanitize_filename
from .models import (
    ArtifactMetadata,
    ToolArtifactProvenance,
    PendingExternalOperationFailureReason,
    ToolExecutionResult,
)
from .postgres_execution_service import postgres_execution_service
from .postgres_tool_execution import PostgresToolAction
from .telegram_bot_tool_execution import (
    TelegramBotToolAction,
    resolve_telegram_destination,
    run_telegram_bot_action,
    run_telegram_send_artifact,
    run_telegram_send_text,
)
from .telegram_mtproto_outbound_tool_execution import (
    resolve_telegram_mtproto_destination,
    run_telegram_mtproto_lookup_recipient,
    run_telegram_mtproto_send_artifact,
    run_telegram_mtproto_send_text,
)
from .tool_registry import ToolBoundary, get_tool
from .wordpress_execution_service import wordpress_execution_service
from .wordpress_tool_execution import WordPressToolAction


class NoParams(BaseModel):
    """Params schema for an action that declares no agent-supplied field
    beyond `tool_id`/`action` themselves -- every real Phase 1 action.
    """

    model_config = ConfigDict(extra="forbid")


class GitAddParams(BaseModel):
    """Project Build Source Foundation ADR SS6.5: `git add` takes ONLY an
    explicit Workspace-relative file list (no `.`/`-A`, no repository path,
    no cwd). Deeper validation (platform dirs, pathspec magic, traversal)
    lives in `git_tool_execution.validate_scope_paths`.
    """

    model_config = ConfigDict(extra="forbid")

    paths: list[str] = Field(min_length=1, max_length=200)


class GitCommitParams(BaseModel):
    """`git commit` commits ONLY the declared paths (`--only`), so the Commit
    task's authorized scope is explicit and fail-closed."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=2000)
    paths: list[str] = Field(min_length=1, max_length=200)


class ProjectAdrPromoteParams(BaseModel):
    """Project-local canonical ADR lifecycle ADR SS5.4: the typed, fixed
    input of the promotion capability. `project_id`/`workspace_id` must
    equal the governed Run's own; there is no path, root or destination
    field of any kind.
    """

    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1)
    workspace_id: str = Field(min_length=1)
    source_artifact_id: str = Field(min_length=1)
    expected_revision: str = Field(min_length=1)
    expected_source_sha256: str = Field(min_length=64, max_length=64)
    canonical_basename: str = Field(min_length=1, max_length=100)
    closing_adr_review_reference: str = Field(min_length=1)
    operator_acceptance_reference: str = Field(min_length=1)
    operator_accepted_at: str = Field(min_length=1)


class AdrReviewRecordParams(BaseModel):
    """Project-local canonical ADR lifecycle ADR Revision 4 SS5.2a: the
    typed, fixed input of the Review Evidence capability. The agent supplies
    only the candidate id, its own verdict and the human-readable report;
    Project/Workspace/Run/message/invocation, the candidate revision and
    bytes hash and the Review Artifact id/hash are all derived by the
    server. No path, no role, no revision, no hash, no artifact-id field."""

    model_config = ConfigDict(extra="forbid")

    candidate_artifact_id: str = Field(min_length=1)
    verdict: Literal["PASS", "APPROVED WITH REQUIRED CHANGES", "REJECTED", "BLOCKED BY MISSING EVIDENCE"]
    report: str = Field(min_length=1, max_length=200_000)


class SendArtifactParams(BaseModel):
    """Telegram Outbound Delivery Phase 1 ADR SS5.2: exactly one field, no
    caption, no method, no chat override, no free-text field of any kind.
    """

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(min_length=1)


class SendTextParams(BaseModel):
    """Telegram Outbound Delivery Phase 1 ADR SS5.3: exactly one field,
    length-bounded to Telegram's own confirmed `sendMessage` ceiling
    (1-4096 characters after entities parsing). No `parse_mode`, no entity
    formatting parameter.
    """

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4096)


class TelegramMtprotoLookupRecipientParams(BaseModel):
    """Telegram MTProto Outbound Delivery Phase 1 ADR SS5.3: exactly one
    field, the same one-field minimalism already established for
    SendArtifactParams.
    """

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)


class TelegramMtprotoSendTextParams(BaseModel):
    """ADR SS5.5: `recipient_user_id` is agent-declarable but never trusted
    by value alone -- resolve_telegram_mtproto_destination (SS5.6) live-
    revalidates it against current Telegram contacts before any PEO is
    created. `text` reuses the same 4096-character bound as telegram_bot's
    own SendTextParams, independently reconfirmed for MTProto by SS5.9.
    """

    model_config = ConfigDict(extra="forbid")

    recipient_user_id: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=4096)


class TelegramMtprotoSendArtifactParams(BaseModel):
    """ADR SS5.5: same recipient_user_id contract as
    TelegramMtprotoSendTextParams above."""

    model_config = ConfigDict(extra="forbid")

    recipient_user_id: int = Field(gt=0)
    artifact_id: str = Field(min_length=1)


class CaptureScreenshotParams(BaseModel):
    """Agent Media Production Foundation Phase 1 ADR SS5.3: `target` is a
    bounded, validated relative in-app path (checked at execution time by
    browser_media_tool_execution.resolve_capture_url against the
    operator-configured MEDIA_CAPTURE_BASE_URL) -- no selector, coordinate,
    wait/interaction instruction, arbitrary URL, or scheme/host field of any
    kind. `full_page` controls only Playwright's own fullPage screenshot
    option.
    """

    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1)
    full_page: bool = False


class CaptureVideoParams(BaseModel):
    """ADR SS5.4: `target` only -- no duration_seconds or any other
    agent-suppliable timing/interaction field. Recording duration is the
    fixed backend constant MAX_CAPTURE_VIDEO_SECONDS, never read from here.
    """

    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1)


class TranscodeVideoParams(BaseModel):
    """ADR SS5.6: the same one-field shape as SendArtifactParams -- no
    codec, bitrate, filter, or any other ffmpeg-facing field.
    """

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(min_length=1)


class MsiBuildParams(BaseModel):
    """Agent-Driven Project Build Execution ADR §6.3/§6.4: exactly two
    fields -- `root` (a directory inside this Chat Run's Workspace holding
    the WiX sources) and `output` (a relative path, under `root`, of the
    `.msi` the build creates). No command, argv, flag, environment, image,
    network, mount, response file or absolute path exists here; both values
    are validated lexically by the runner before any file-system access.
    """

    model_config = ConfigDict(extra="forbid")

    root: str = Field(min_length=1)
    output: str = Field(min_length=1)


class ApkBuildParams(BaseModel):
    """Agent-Driven Project Build Execution ADR Revision 6 §6.5: exactly two
    fields, the same as `msi` -- `root` (a directory inside this Chat Run's
    Workspace holding the Android/Gradle project) and `output` (a relative
    path, under `root`, of the `.apk` the build creates). No command, argv,
    Gradle task, environment variable, image, network, URL, repository, host,
    dependency-material path, signing path or absolute path exists here; both
    values are validated lexically by the runner before any file-system access.
    """

    model_config = ConfigDict(extra="forbid")

    root: str = Field(min_length=1)
    output: str = Field(min_length=1)




@dataclass(frozen=True)
class ToolInvocationContext:
    """Chat Run-derived, backend-trusted execution context. Never built
    from agent-declared `params` -- this is what keeps a declared
    invocation mechanically scoped to the Chat Run that made it (ADR
    SS5.1/SS5.3), for the one existing action (git) whose schema needs a
    project/workspace at all.

    `resolved_destination` (Telegram Outbound Delivery Phase 1 ADR SS5.4):
    additive, optional. Populated only by `_context_for_execution()`
    (tool_invocation_execution.py) for `external`-boundary PEO execution,
    from the PEO's own already-stored `resolved_destination` -- a value
    that always exists by construction for an `external` spec
    (`ToolInvocationRegistry.register()` requires it). For `internal`
    execution it is never populated and stays None -- zero behavior change
    for any existing internal action. An `external` executor that needs a
    machine-usable destination reads this field directly; it must never
    call its Tool's own `resolve_destination()` a second time at execution
    (that would be exactly the TOCTOU re-resolution SS5.8 already forbids).
    """

    project_id: str
    workspace_id: str
    workspace_path: str
    chat_id: str
    message_id: str
    run_id: str
    agent_id: str
    resolved_destination: str | None = None
    # Managed-Machine Governance and Device Connections
    # (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
    # SS5.21a: the current Run's immutable managed-machine identity, copied
    # straight from its GovernanceSnapshot at the batch call site. All three
    # stay None for an ordinary Run. They exist ONLY so
    # process_tool_invocation_batch's SS5.21a fail-closed authority backstop
    # can reject a `device_ops/*` declaration before any effect when this
    # Run has no managed-machine policy hash, when its destination is not a
    # Device, or when the declared device_id does not match the Run's
    # immutable Device destination.
    #
    # Increment 6 (ADR SS13 item 6): the `device_ops` plan-PEO prepare hook
    # (`_prepare_device_ops_plan`) also reads them at BATCH time to build the
    # SS5.28 plan approval binding. At APPROVE time `_context_for_execution`
    # does not repopulate them (the record has no such columns) -- the plan
    # executors re-load the immutable values straight from `chat_runs` by
    # `run_id`, which is where the SS5.28 recheck must read them anyway.
    managed_machine_policy_hash: str | None = None
    managed_machine_destination_kind: str | None = None
    managed_machine_destination_id: str | None = None
    # Increment 6 (ADR SS13 item 6): the PEO's own `operation_id`, populated
    # ONLY by `_context_for_execution()` at Approve time (it is
    # `record.id`). The approved `device_ops/propose_plan` /
    # `device_ops/revise_plan` executor records it as
    # `chat_runs.active_managed_machine_plan_operation_id` -- the "plan
    # identity = the PEO's operation_id" rule (SS5.22/SS5.27). None during
    # the declaration batch (no row exists yet) and for every other
    # executor.
    operation_id: str | None = None
    # Agent Tool Continuation Lifecycle
    # (docs/decisions/agent-tool-continuation-lifecycle-adr.md SS5.4.1a):
    # the 1-based declaration index of the entry being executed within its
    # batch. Populated by `process_tool_invocation_batch` immediately
    # before it enters an `internal` / `within_approved_plan` executor, so
    # a `device_ops` dispatch can persist the immutable
    # `(source_run_id, source_assistant_message_id, source_declaration_index)`
    # linkage on its `device_operations` row. None for every executor that
    # does not need it and at PEO Approve time.
    declaration_index: int | None = None
    # Server Connections / Target Registry Phase 2 ADR §5.20.6: additive,
    # optional. Populated only by `_context_for_execution()` from the PEO's
    # own stored `approval_binding` (tolerant `JsonValue | None`). Only
    # `environment_ops/execute`'s executor reads it; every other executor
    # ignores it -- zero behavior change.
    approval_binding: JsonValue | None = None
    # Plan Reject Terminalization ADR SS9.5 A2(d)(1) (replaces the former
    # fail-open `server_step_is_fresh: bool = True`): the TRUSTED outcome of
    # the atomic within-plan allocation, set ONLY by
    # `process_tool_invocation_batch` from
    # `WithinApprovedPlanAllocation.status` for a `device_ops` /
    # `server_ops` within-approved-plan step -- `"allocated"` (a new logical
    # step) or `"reused"` (retry / crash-replay of the same persisted
    # declaration). It is never derived from agent `params`. Deliberately NO
    # default that means "fresh": `None` (unset) makes every within-plan
    # executor refuse before any record, state change or transport. For
    # `server_ops`, a `reused` non-terminal row is resolved to
    # `unknown_outcome` and NEVER re-executed.
    within_plan_allocation_outcome: str | None = None
    # Project-local canonical ADR lifecycle ADR SS5.4: the Run's resolved
    # canonical role (GovernanceSnapshot.effective_role), additive and
    # defaulted. Read only by `project_adr/promote`, whose gate requires
    # `"ADR"`; every other executor ignores it.
    effective_role: str | None = None


@dataclass(frozen=True)
class ProducedArtifactSpec:
    """A file an internal action's own execution produces, to be
    registered as a real Artifact exactly like any other ProducedArtifact
    (ADR SS5.7). No Phase 1 action populates this -- it exists so a future
    internal action (e.g. Screenshot) can "build on step 2 without
    modifying it" (ADR SS14 step 3), and so this Foundation's own
    correlation mechanism (SS5.2 `"$<n>.artifact_id"`) is exercisable by
    acceptance tests today.
    """

    filename: str
    mime_type: str
    content: bytes
    # Agent-Driven Project Build Execution ADR §6.10: additive, `None` for
    # every existing producer. Set only by an Instrument Tool executor; the
    # generic registration step forwards it to `register_artifact()`.
    tool_provenance: ToolArtifactProvenance | None = None


@dataclass(frozen=True)
class ToolInvocationExecutionOutcome:
    result: ToolExecutionResult
    produced_artifact: ProducedArtifactSpec | None = None
    # Telegram MTProto Outbound Delivery Phase 1 ADR SS5.6 (same-batch
    # chaining): the exact same generic-correlation mechanism
    # produced_artifact already provides for "$<n>.artifact_id", now for
    # "$<n>.telegram_user_id". Set only by lookup_recipient's own executor,
    # only on a "found_unique" result; every existing internal action that
    # never sets this field is unaffected (default None).
    produced_recipient_user_id: int | None = None
    # Telegram MTProto Outbound Delivery Phase 1 ADR SS5.8.1 (Revision 1,
    # closes Finding 2): new, optional, tool-agnostic field. None for every
    # existing executor that does not set it -- zero behavior change.
    # Validated against the single closed PendingExternalOperationFailureReason
    # set at its one existing call site (_execute_claimed_operation,
    # tool_invocation_execution.py), never trusted verbatim from an
    # executor.
    failure_reason: PendingExternalOperationFailureReason | None = None
    # Plan Reject Terminalization ADR SS9.5 A2(d)(4): additive, optional. Set
    # only by a within-approved-plan executor that did NOT send/replay anything
    # (`blocked_run_not_running` | `allocation_outcome_unavailable`). Distinct
    # from `result.status` (which is `error` in that case and from which the
    # disposition must never be inferred). None for every other tool.
    not_dispatched_reason: str | None = None
    # Project-local canonical ADR lifecycle ADR Revision 4 SS5.2a: additive,
    # optional, tool-agnostic. When set together with `produced_artifact`, the
    # generic registration step calls it ONLY after the Artifact registered
    # successfully, handing it the server-assigned metadata; the returned
    # result replaces the pre-registration one. If registration fails, the
    # hook is never called and the invocation reports failure. None for every
    # other executor -- zero behavior change.
    after_artifact_registered: Callable[[ArtifactMetadata], Awaitable[ToolExecutionResult]] | None = None


ActionExecutor = Callable[[BaseModel, ToolInvocationContext], Awaitable[ToolInvocationExecutionOutcome]]
DestinationResolver = Callable[[], str]
# Telegram MTProto Outbound Delivery Phase 1 ADR SS5.4: narrow, additive
# Foundation extension -- a Tool-specific alternative to DestinationResolver
# for actions whose destination must be resolved from that action's own
# already-schema-validated params (a per-invocation recipient) rather than
# from a single Tool-wide, operator-configured value. Never used together
# with resolve_destination on the same spec (ToolInvocationRegistry.register()
# enforces exactly one of the two for every external spec).
#
# Environment Operation Pilot Foundation Phase 1 Implementation Review fix:
# widened from `Callable[[BaseModel], Awaitable[str]]` to also receive the
# calling ToolInvocationContext. environment_ops/execute's own resolver
# (below) must resolve its declared target_id through a Workspace-scoped
# TargetStore lookup on its own, using context.project_id/workspace_id --
# not merely rely on process_tool_invocation_batch's separate generic
# target_id pre-check running first, which was an implicit, order-dependent
# trust assumption, not a self-contained scoping guarantee. This is
# additive at the type level; telegram_mtproto's own resolver (also below)
# simply ignores the added parameter, since its resolution is not
# Workspace-scoped.
ParamsDestinationResolver = Callable[[BaseModel, ToolInvocationContext], Awaitable[str]]


@dataclass(frozen=True)
class PreparedInvocationContext:
    """Server Connections / Target Registry Phase 2 ADR §5.20.3/§5.20.6:
    the single, immutable result of an action-specific prepare hook. Both
    values are derived from ONE Target read -- the display-only
    `resolved_destination` and the durable `approval_binding` can never
    come from different Target states.
    """

    resolved_destination: str
    approval_binding: JsonValue | None = None


# ADR §5.20.6: the one action-specific prepare hook -- mutually exclusive
# with resolve_destination / resolve_destination_from_params on the same
# external spec. When set, the generic `target_id` pre-check
# (tool_invocation_execution.py) is skipped for that action and the hook
# owns the single Workspace-scoped Target read plus all Stage 3
# precondition validation.
PreparedExternalOperationHook = Callable[
    [BaseModel, ToolInvocationContext], Awaitable[PreparedInvocationContext]
]


@dataclass(frozen=True)
class ToolInvocationActionSpec:
    """`execute` is required for both boundaries -- ADR SS5.6: the exact
    same backend-owned Tool Execution service function family is called
    either immediately (`internal`, from the declaring Chat Run's own
    post-processing pass) or later (`external`, from the Approve endpoint,
    with exactly the PEO's own bound fields). `resolve_destination` is
    required only for `external`: it resolves that Tool's own fixed,
    operator-configured destination server-side, never from agent/request
    input (ADR SS5.8).
    """

    tool_id: str
    action: str
    boundary: ToolBoundary
    params_model: type[BaseModel]
    execute: ActionExecutor
    resolve_destination: DestinationResolver | None = None
    # Telegram MTProto Outbound Delivery Phase 1 ADR SS5.4: mutually
    # exclusive with resolve_destination above -- register() requires
    # exactly one of the two set for every "external" spec.
    resolve_destination_from_params: ParamsDestinationResolver | None = None
    # Server Connections / Target Registry Phase 2 ADR §5.20.6: the single
    # action-specific prepare hook. Mutually exclusive with the two
    # resolvers above -- register() requires exactly one of the three for
    # an "external" spec. Provided only for environment_ops/execute.
    prepare_external_operation_from_params: PreparedExternalOperationHook | None = None
    # Telegram Bot Completion Notification -- Trusted Operator-Notification
    # Path (docs/decisions/
    # telegram-bot-completion-notification-trusted-path-adr.md SS5.3):
    # the approval policy for this action, a second dimension orthogonal
    # to `boundary`. `boundary` still answers "is the effect externally
    # observable" (unchanged); `approval` answers "does each invocation
    # need a separate per-message human PEO Approve". The default
    # preserves the exact current behaviour for every existing and future
    # action. Only meaningful for boundary="external" (an internal action
    # never creates a PEO regardless). `register()` (SS5.4) fails closed
    # for any (tool_id, action) other than the exact pair
    # ("telegram_bot", "send_text") that carries the non-default value.
    #
    # Managed-Machine Governance and Device Connections
    # (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
    # SS5.34/SS9.4: `within_approved_plan` is the third, narrow value --
    # `register()` fails closed for any tool_id other than `device_ops`. It
    # is a new `approval` value, NOT a new `boundary` (the effect stays
    # truthfully `external`); it means "executes inline through the Run's
    # Device destination within the approved plan's semantic scope, with no
    # separate per-step PEO", the `trusted_operator_notification` precedent
    # applied to the Device surface.
    approval: Literal[
        "human_peo", "trusted_operator_notification", "within_approved_plan"
    ] = "human_peo"


# Telegram Bot Completion Notification ADR SS4/SS5.4: the ONE, exact,
# source-level (tool_id, action) pair permitted to carry the
# "trusted_operator_notification" approval policy. This literal pair is
# the primary and decisive scope gate -- not an allowlist, not a set, not
# a configuration value, not a destination-shape heuristic.
TRUSTED_OPERATOR_NOTIFICATION_ACTION: tuple[str, str] = ("telegram_bot", "send_text")

# Public Distribution ADR §5.7.1 seam S-3: the EXACT, CLOSED set of (tool_id, action)
# pairs permitted to carry the "within_approved_plan" approval policy is private-edition
# data (managed-machine ADR SS5.34/SS9.4, Governed Server Target Execution Foundation ADR
# §6.7, Governed Remote Cleanup Foundation ADR §4.4) and lives in the pure-data leaf module
# `managed_machine_tool_definitions`. `register()` fails closed for any other pair. Where
# that module is absent (a source tree without the private edition) the set is EMPTY, so
# `register()` refuses EVERY `within_approved_plan` spec -- there is no inline,
# no-per-step-PEO execution policy left to register.
try:
    from .managed_machine_tool_definitions import WITHIN_APPROVED_PLAN_ACTIONS
except ModuleNotFoundError as _managed_machine_definitions_error:
    if _managed_machine_definitions_error.name != f"{__package__}.managed_machine_tool_definitions":
        raise
    WITHIN_APPROVED_PLAN_ACTIONS: frozenset[tuple[str, str]] = frozenset()


class ToolInvocationRegistry:
    def __init__(self) -> None:
        self._specs: dict[tuple[str, str], ToolInvocationActionSpec] = {}

    def register(self, spec: ToolInvocationActionSpec) -> None:
        if spec.boundary == "external" and spec.approval != "within_approved_plan":
            # Server Connections / Target Registry Phase 2 ADR §5.20.6:
            # exactly one of the three destination-preparation mechanisms.
            # Managed-Machine Governance and Device Connections ADR SS5.22:
            # `device_ops/propose_plan` and `device_ops/revise_plan` are
            # ordinary `human_peo` external actions and are subject to this
            # rule exactly like every other external action -- each
            # registers `resolve_destination_from_params` to produce the
            # ADR SS5.22 "<device_name> · <plan name>" label. Only a
            # `within_approved_plan` spec (checked below) is exempt: its
            # destination is never an operator-configured Tool value or an
            # agent-declared param -- it is the Run's own immutable
            # managed-machine destination (ADR SS5.21b/SS5.28).
            mechanism_count = sum(
                1
                for mechanism in (
                    spec.resolve_destination,
                    spec.resolve_destination_from_params,
                    spec.prepare_external_operation_from_params,
                )
                if mechanism is not None
            )
            if mechanism_count != 1:
                raise ValueError(
                    f"external spec {spec.tool_id}/{spec.action} requires exactly one of "
                    "resolve_destination/resolve_destination_from_params/"
                    "prepare_external_operation_from_params"
                )

        if spec.approval == "within_approved_plan":
            # Managed-Machine Governance and Device Connections
            # (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
            # SS5.34/SS9.4, Implementation Review Blocker 2 (closes it):
            # `within_approved_plan` is legal ONLY for the ADR-authorized
            # execution action `device_ops/execute_step` -- the exact same
            # single-pair primary gate `trusted_operator_notification`
            # already uses below, NOT a broad "any device_ops external
            # action" exception. Any other (tool_id, action) --
            # device_ops/propose_plan, device_ops/revise_plan,
            # device_ops/read_diagnose, any non-device_ops action, any
            # synthetic/test pair -- fails closed here, at registry
            # construction, before the registry is usable.
            if (spec.tool_id, spec.action) not in WITHIN_APPROVED_PLAN_ACTIONS:
                raise ValueError(
                    "the within_approved_plan approval policy is valid only for "
                    + (
                        ", ".join(f"{t}/{a}" for t, a in sorted(WITHIN_APPROVED_PLAN_ACTIONS))
                        or "no registered action"
                    )
                )
            # Retained as DEFENCE-IN-DEPTH (checked in addition to, never
            # instead of, the exact-pair check above): unreachable given
            # the exact-pair check and the real execute_step spec, but
            # asserted so the invariant stays honest if that spec is ever
            # edited.
            if spec.boundary != "external":
                raise ValueError('a within_approved_plan action must have boundary="external"')
            if (
                spec.resolve_destination is not None
                or spec.resolve_destination_from_params is not None
                or spec.prepare_external_operation_from_params is not None
            ):
                raise ValueError(
                    "a within_approved_plan action must not carry a destination-resolution "
                    "mechanism; its destination is the Run's immutable managed-machine "
                    "destination (ADR SS5.21b/SS5.28)"
                )

        if spec.approval == "trusted_operator_notification":
            # Telegram Bot Completion Notification ADR SS5.4 (closes
            # Blocker 1): the trusted operator-notification approval policy
            # is structurally restricted to exactly one (tool_id, action)
            # pair. Any other pair -- telegram_bot/send_artifact,
            # telegram_mtproto/*, environment_ops/*, any future
            # fixed-destination external action, any synthetic/test pair --
            # fails closed here, at registry construction, before the
            # registry is usable. This is the PRIMARY and DECISIVE gate.
            if (spec.tool_id, spec.action) != TRUSTED_OPERATOR_NOTIFICATION_ACTION:
                raise ValueError(
                    "the trusted_operator_notification approval policy is valid only for "
                    "telegram_bot/send_text"
                )
            # Retained as DEFENCE-IN-DEPTH (checked in addition to, never
            # instead of, the exact-pair check above): a trusted-notification
            # action MUST have a genuinely external effect, MUST resolve its
            # destination server-side from a single fixed operator-configured
            # value, and MUST NOT derive its destination from agent-declared
            # params. Unreachable given the exact-pair check and the real
            # send_text spec, but asserted so the invariant stays honest if
            # that spec is ever edited.
            if spec.boundary != "external":
                raise ValueError(
                    "a trusted_operator_notification action must have boundary=\"external\""
                )
            if spec.resolve_destination is None:
                raise ValueError(
                    "a trusted_operator_notification action must have a fixed server-side "
                    "resolve_destination"
                )
            if spec.resolve_destination_from_params is not None:
                raise ValueError(
                    "a trusted_operator_notification action must not resolve its destination "
                    "from agent-declared params"
                )

        self._specs[(spec.tool_id, spec.action)] = spec

    def unregister(self, tool_id: str, action: str) -> None:
        self._specs.pop((tool_id, action), None)

    def get(self, tool_id: str, action: str) -> ToolInvocationActionSpec | None:
        return self._specs.get((tool_id, action))

    def list_specs(self) -> list[ToolInvocationActionSpec]:
        """All currently registered specs, sorted by `(tool_id, action)` for
        deterministic output -- read-only enumeration used by
        tool_invocation_catalog.py to describe what is declarable, never by
        any validation/execution path, which continues to use `get()`
        exclusively.
        """
        return sorted(self._specs.values(), key=lambda spec: (spec.tool_id, spec.action))


tool_invocation_registry = ToolInvocationRegistry()

# Stateless (every ArtifactStore method takes workspace_path explicitly,
# artifact_store.py's own docstring), so a fresh module-level instance here
# needs no coordination with main.py's own `artifacts = ArtifactStore()`.
# Used only by the send_artifact executor below to re-read Artifact bytes
# at execution time (ADR SS5.2) -- the same containment/read path
# `_execute_claimed_operation`'s own revalidation already uses.
_artifact_store = ArtifactStore()


def _git_executor(action: GitToolAction) -> ActionExecutor:
    async def _execute(params: BaseModel, context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
        paths: list[str] | None = None
        message: str | None = None
        if isinstance(params, (GitAddParams, GitCommitParams)):
            paths = list(params.paths)
        if isinstance(params, GitCommitParams):
            message = params.message
        result = await git_execution_service.run(
            action=action,
            project_id=context.project_id,
            workspace_id=context.workspace_id,
            workspace_path=context.workspace_path,
            paths=paths,
            message=message,
        )
        return ToolInvocationExecutionOutcome(result=result)

    return _execute


async def _project_adr_promote_execute(
    params: BaseModel, context: ToolInvocationContext
) -> ToolInvocationExecutionOutcome:
    """Project-local canonical ADR lifecycle ADR SS5.4: `internal`, no PEO.
    Gate = governed Run + resolved role `ADR` (`context.effective_role`,
    copied from the Run's GovernanceSnapshot); the operator acceptance
    evidence travels in `params` and is only recorded, never inferred."""
    assert isinstance(params, ProjectAdrPromoteParams)
    started_at = datetime.now(UTC).isoformat()
    base = dict(
        tool_id="project_adr",
        action="promote",
        project_id=context.project_id,
        workspace_id=context.workspace_id,
        exit_code=None,
        truncated=False,
        started_at=started_at,
    )
    request = PromotionRequest(
        project_id=params.project_id,
        workspace_id=params.workspace_id,
        source_artifact_id=params.source_artifact_id,
        expected_revision=params.expected_revision,
        expected_source_sha256=params.expected_source_sha256,
        canonical_basename=params.canonical_basename,
        closing_adr_review_reference=params.closing_adr_review_reference,
        operator_acceptance_reference=params.operator_acceptance_reference,
        operator_accepted_at=params.operator_accepted_at,
    )
    try:
        # ADR Revision 4 SS5.2a: the closing Review `PASS` is proven only by
        # the authoritative server-owned record (and the persisted Run
        # authority it names), looked up here from PostgreSQL by the
        # referenced Review Artifact id -- never from the Workspace manifest.
        review_evidence = await chat_store.get_adr_review_evidence(params.closing_adr_review_reference)
        review_run = None
        if review_evidence is not None:
            review_run = await chat_store.get_review_run_authority(UUID(review_evidence.run_id))
        outcome = await asyncio.to_thread(
            promote_project_adr,
            request,
            effective_role=context.effective_role,
            context_project_id=context.project_id,
            context_workspace_id=context.workspace_id,
            run_id=context.run_id,
            workspace_path=context.workspace_path,
            artifact_store=_artifact_store,
            review_evidence=review_evidence,
            review_run=review_run,
        )
    except ProjectAdrPromotionError as exc:
        return ToolInvocationExecutionOutcome(
            result=ToolExecutionResult(
                **base,
                status="error",
                stdout="",
                stderr=f"promotion_failed:{exc.code}: {exc.message} {ACCEPTED_BUT_UNPROMOTED_NOTICE}",
                finished_at=datetime.now(UTC).isoformat(),
            )
        )
    return ToolInvocationExecutionOutcome(
        result=ToolExecutionResult(
            **base,
            status="ok",
            stdout=audit_json(outcome.audit),
            stderr="",
            finished_at=datetime.now(UTC).isoformat(),
        )
    )


def _adr_review_failure(
    base: dict[str, object], code: str, message: str
) -> ToolInvocationExecutionOutcome:
    return ToolInvocationExecutionOutcome(
        result=ToolExecutionResult(
            **base,
            status="error",
            stdout="",
            stderr=f"review_record_failed:{code}: {message}",
            finished_at=datetime.now(UTC).isoformat(),
        )
    )


async def _adr_review_record_execute(
    params: BaseModel, context: ToolInvocationContext
) -> ToolInvocationExecutionOutcome:
    """Project-local canonical ADR lifecycle ADR Revision 4 SS5.2a:
    `internal`, no PEO. Gate = governed Run whose resolved role AND whose
    persisted `chat_runs.effective_role` are `ADR Review` (the params carry
    no role). The candidate is resolved and hashed server-side; the Review
    Artifact is registered by the generic registration step, and ONLY after
    that succeeds does `after_artifact_registered` persist the authoritative
    record binding the server-assigned Review Artifact id and bytes hash.
    The backend records the agent's verdict; it never judges the review."""
    assert isinstance(params, AdrReviewRecordParams)
    started_at = datetime.now(UTC).isoformat()
    base = dict(
        tool_id="adr_review",
        action="record_review",
        project_id=context.project_id,
        workspace_id=context.workspace_id,
        exit_code=None,
        truncated=False,
        started_at=started_at,
    )
    if context.effective_role != ADR_REVIEW_ROLE:
        return _adr_review_failure(
            base, "role_not_authorized", "Review Evidence can be recorded only by a governed Run whose resolved role is `ADR Review`."
        )
    try:
        run_uuid = UUID(context.run_id)
        message_uuid = UUID(context.message_id)
    except ValueError:
        return _adr_review_failure(base, "context_invalid", "The governed Run/message identity is not resolvable.")
    declaration_index = context.declaration_index
    if declaration_index is None or declaration_index < 1:
        return _adr_review_failure(base, "context_invalid", "The invocation index is not resolvable.")
    authority = await chat_store.get_review_run_authority(run_uuid)
    if (
        authority is None
        or authority.effective_role != ADR_REVIEW_ROLE
        or authority.project_id != context.project_id
        or authority.workspace_id != context.workspace_id
    ):
        return _adr_review_failure(
            base, "role_not_authorized", "The persisted Run authority is not a governed `ADR Review` Run of this Project/Workspace."
        )

    candidate = _artifact_store.get_artifact(context.workspace_path, params.candidate_artifact_id)
    produced_by = getattr(candidate, "produced_by", None)
    if candidate is None or any(
        declared is not None and declared != expected
        for declared, expected in (
            (getattr(produced_by, "project_id", None), context.project_id),
            (getattr(produced_by, "workspace_id", None), context.workspace_id),
        )
    ):
        return _adr_review_failure(base, "candidate_not_found", "The candidate Artifact does not exist in this Workspace.")
    try:
        _metadata, candidate_bytes = _artifact_store.read_bytes(context.workspace_path, params.candidate_artifact_id)
        if len(candidate_bytes) > MAX_ADR_BYTES:
            raise ProjectAdrPromotionError("source_invalid", "The candidate exceeds the ADR size limit.")
        candidate_revision = extract_candidate_revision(candidate_bytes.decode("utf-8"))
    except (ArtifactNotFoundError, UnicodeDecodeError):
        return _adr_review_failure(base, "candidate_invalid", "The candidate Artifact is not readable ADR text.")
    except ProjectAdrPromotionError as exc:
        return _adr_review_failure(base, "candidate_invalid", exc.message)
    candidate_sha256 = hashlib.sha256(candidate_bytes).hexdigest()

    report_bytes = params.report.encode("utf-8")
    expected_review_sha256 = hashlib.sha256(report_bytes).hexdigest()

    async def _persist(artifact: ArtifactMetadata) -> ToolExecutionResult:
        # Verify the REGISTERED bytes, not the bytes we meant to register.
        _registered, registered_bytes = _artifact_store.read_bytes(context.workspace_path, artifact.id)
        review_sha256 = hashlib.sha256(registered_bytes).hexdigest()
        if review_sha256 != expected_review_sha256:
            raise RuntimeError("registered Review Artifact bytes differ from the report")
        evidence = AdrReviewEvidence(
            review_artifact_id=artifact.id,
            review_artifact_sha256=review_sha256,
            run_id=str(run_uuid),
            message_id=str(message_uuid),
            invocation_index=declaration_index,
            project_id=context.project_id,
            workspace_id=context.workspace_id,
            candidate_artifact_id=params.candidate_artifact_id,
            candidate_revision=candidate_revision,
            candidate_sha256=candidate_sha256,
            verdict=params.verdict,
        )
        try:
            recorded = await chat_store.record_adr_review_evidence(evidence)
        except AdrReviewEvidenceConflictError:
            return ToolExecutionResult(
                **base,
                status="error",
                stdout="",
                stderr="review_record_failed:evidence_conflict: a different Review Evidence record is already bound to this Review Artifact.",
                finished_at=datetime.now(UTC).isoformat(),
            )
        return ToolExecutionResult(
            **base,
            status="ok",
            stdout=audit_json(
                {
                    "capability": "adr_review/record_review",
                    "outcome": recorded,
                    "review_artifact_id": artifact.id,
                    "review_artifact_sha256": review_sha256,
                    "candidate_artifact_id": params.candidate_artifact_id,
                    "candidate_revision": candidate_revision,
                    "candidate_sha256": candidate_sha256,
                    "verdict": params.verdict,
                    "run_id": str(run_uuid),
                    "message_id": str(message_uuid),
                    "invocation_index": declaration_index,
                }
            ),
            stderr="",
            finished_at=datetime.now(UTC).isoformat(),
        )

    return ToolInvocationExecutionOutcome(
        result=ToolExecutionResult(
            **base,
            status="ok",
            stdout="",
            stderr="",
            finished_at=datetime.now(UTC).isoformat(),
        ),
        produced_artifact=ProducedArtifactSpec(
            filename="adr-review.md", mime_type="text/markdown", content=report_bytes
        ),
        after_artifact_registered=_persist,
    )


def _docker_executor(action: DockerToolAction) -> ActionExecutor:
    async def _execute(_params: BaseModel, _context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
        result = await run_docker_tool_action(action=action)
        return ToolInvocationExecutionOutcome(result=result)

    return _execute


def _postgres_executor(action: PostgresToolAction) -> ActionExecutor:
    async def _execute(_params: BaseModel, _context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
        result = await postgres_execution_service.run(action=action)
        return ToolInvocationExecutionOutcome(result=result)

    return _execute


def _wordpress_executor(action: WordPressToolAction) -> ActionExecutor:
    async def _execute(_params: BaseModel, _context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
        result = await wordpress_execution_service.run(action=action)
        return ToolInvocationExecutionOutcome(result=result)

    return _execute




def _telegram_bot_executor(action: TelegramBotToolAction) -> ActionExecutor:
    async def _execute(_params: BaseModel, _context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
        result = await run_telegram_bot_action(action=action)
        return ToolInvocationExecutionOutcome(result=result)

    return _execute


async def _telegram_send_text_execute(params: BaseModel, context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, SendTextParams)
    # Guaranteed non-None here. Reached either via Approve against an
    # external-boundary PEO (whose resolved_destination
    # _context_for_execution() always populates), or -- Telegram Bot
    # Completion Notification ADR SS5.5.1 -- via the trusted inline path in
    # process_tool_invocation_batch(), which resolves the destination
    # server-side (spec.resolve_destination()) and passes it on the
    # execution context exactly the same way, never from agent params.
    assert context.resolved_destination is not None
    result = await run_telegram_send_text(text=params.text, chat_id=context.resolved_destination)
    return ToolInvocationExecutionOutcome(result=result)


async def _telegram_send_artifact_execute(params: BaseModel, context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, SendArtifactParams)
    assert context.resolved_destination is not None
    # ADR SS5.2: re-read the Artifact's bytes a second time here, purely to
    # obtain them -- no new read path. Foundation's own execution-time
    # revalidation (_execute_claimed_operation) already confirmed the
    # Artifact is available immediately before calling this executor; any
    # failure here (e.g. a race against a delete in that narrow window)
    # surfaces through the same generic exception handling that call site
    # already applies to every executor.
    artifact, content = _artifact_store.read_bytes(context.workspace_path, params.artifact_id)
    result = await run_telegram_send_artifact(
        chat_id=context.resolved_destination,
        filename=artifact.filename,
        mime_type=artifact.mime_type,
        content=content,
    )
    return ToolInvocationExecutionOutcome(result=result)


async def _telegram_mtproto_lookup_recipient_execute(
    params: BaseModel, _context: ToolInvocationContext
) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, TelegramMtprotoLookupRecipientParams)
    # telegram_mtproto_outbound_tool_execution.py returns a plain
    # ToolExecutionResult (+ side info), never ToolInvocationExecutionOutcome
    # itself -- that dataclass is defined in this module, and this module
    # is what that one imports from, so building it stays here (the same
    # boundary telegram_bot_tool_execution.py's run_telegram_bot_action
    # already establishes).
    outcome = await run_telegram_mtproto_lookup_recipient(query=params.query)
    return ToolInvocationExecutionOutcome(
        result=outcome.result, produced_recipient_user_id=outcome.found_unique_recipient_user_id
    )


async def resolve_telegram_mtproto_destination_from_params(
    params: BaseModel, _context: ToolInvocationContext
) -> str:
    """ADR SS5.4/SS5.6: the `resolve_destination_from_params` for both
    telegram_mtproto send_text/send_artifact. Live-revalidates
    `params.recipient_user_id` against current Telegram private contacts
    -- never trusts the agent-declared value by itself. Raises (caught
    generically by process_tool_invocation_batch's existing except
    Exception, SS5.4) when the id is not a current contact; no PEO is
    created in that case. `_context` is unused: resolution here is a
    single personal Telegram account, not Workspace-scoped -- accepted
    only to satisfy the shared ParamsDestinationResolver signature
    (Environment Operation Pilot Foundation Phase 1 Implementation Review
    fix, tool_invocation_registry.py's own ParamsDestinationResolver
    docstring).
    """
    assert isinstance(params, (TelegramMtprotoSendTextParams, TelegramMtprotoSendArtifactParams))
    return await resolve_telegram_mtproto_destination(params.recipient_user_id)


async def _telegram_mtproto_send_text_execute(
    params: BaseModel, context: ToolInvocationContext
) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, TelegramMtprotoSendTextParams)
    # ADR SS5.8: execution reads only the immutable params.recipient_user_id
    # -- never context.resolved_destination (display-only, never parsed
    # back), and never re-resolves by name/username.
    outcome = await run_telegram_mtproto_send_text(recipient_user_id=params.recipient_user_id, text=params.text)
    return ToolInvocationExecutionOutcome(result=outcome.result, failure_reason=outcome.failure_reason)


async def _telegram_mtproto_send_artifact_execute(
    params: BaseModel, context: ToolInvocationContext
) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, TelegramMtprotoSendArtifactParams)
    # ADR SS5.10: re-read the Artifact's bytes a second time here, purely to
    # obtain them -- no new read path, same pattern as
    # _telegram_send_artifact_execute above. Foundation's own
    # execution-time revalidation (_execute_claimed_operation) already
    # confirmed the Artifact is available immediately before this executor
    # runs.
    artifact, content = _artifact_store.read_bytes(context.workspace_path, params.artifact_id)
    outcome = await run_telegram_mtproto_send_artifact(
        recipient_user_id=params.recipient_user_id,
        filename=artifact.filename,
        mime_type=artifact.mime_type,
        content=content,
    )
    return ToolInvocationExecutionOutcome(result=outcome.result, failure_reason=outcome.failure_reason)


async def _capture_screenshot_execute(params: BaseModel, _context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, CaptureScreenshotParams)
    result, content = await run_capture_screenshot(target=params.target, full_page=params.full_page)
    produced = (
        ProducedArtifactSpec(filename="screenshot.png", mime_type="image/png", content=content)
        if content is not None
        else None
    )
    return ToolInvocationExecutionOutcome(result=result, produced_artifact=produced)


async def _capture_video_execute(params: BaseModel, _context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, CaptureVideoParams)
    result, content = await run_capture_video(target=params.target)
    produced = (
        ProducedArtifactSpec(filename="capture.webm", mime_type="video/webm", content=content)
        if content is not None
        else None
    )
    return ToolInvocationExecutionOutcome(result=result, produced_artifact=produced)


async def _transcode_video_execute(params: BaseModel, context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
    """ADR SS5.6: the referenced Artifact's bytes must already be
    video/webm (checked against the Artifact's own authoritative mime_type
    field) -- anything else is a controlled execution error, never a crash.
    A same-batch "$<n>.artifact_id" correlation reference (Foundation
    SS5.2) is already resolved generically by process_tool_invocation_batch
    before this executor ever runs; a plain agent-supplied artifact_id that
    does not resolve inside the current Workspace is caught here, by the
    same ArtifactStore.read_bytes() containment check every other
    Artifact-reading executor already relies on (see
    _telegram_send_artifact_execute above).
    """
    assert isinstance(params, TranscodeVideoParams)
    try:
        artifact, content = _artifact_store.read_bytes(context.workspace_path, params.artifact_id)
    except ArtifactNotFoundError:
        return ToolInvocationExecutionOutcome(
            result=_transcode_error_result("Referenced artifact_id does not exist in this Workspace.")
        )

    if artifact.mime_type != "video/webm":
        return ToolInvocationExecutionOutcome(
            result=_transcode_error_result(f"Referenced artifact_id is {artifact.mime_type!r}, not video/webm.")
        )

    result, content_out = await run_transcode_video(content=content)
    produced = (
        ProducedArtifactSpec(filename="video.mp4", mime_type="video/mp4", content=content_out)
        if content_out is not None
        else None
    )
    return ToolInvocationExecutionOutcome(result=result, produced_artifact=produced)


def _transcode_error_result(message: str) -> ToolExecutionResult:
    now = datetime.now(UTC).isoformat()
    return ToolExecutionResult(
        tool_id="browser_media",
        action="transcode_video",
        project_id="",
        workspace_id="",
        status="error",
        exit_code=None,
        stdout="",
        stderr=message,
        truncated=False,
        started_at=now,
        finished_at=now,
    )


# ---------------------------------------------------------------------------
# Agent-Driven Project Build Execution
# (docs/decisions/agent-driven-project-build-execution-adr.md, Accepted --
# Revision 4): the first-class `msi` Instrument Tool. `boundary="internal"`
# (§6.8): the effect is a new Artifact inside this Workspace, observed by no
# outside party, so no PEO is created. The container run, snapshot, limits and
# cleanup all live in `isolated_tool_runner.py`; the WiX policy in
# `msi_tool_execution.py`. This executor only maps the outcome onto the
# existing `ToolExecutionResult` / `ProducedArtifactSpec` shapes.
# ---------------------------------------------------------------------------


async def _msi_build_execute(params: BaseModel, context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, MsiBuildParams)
    return await _instrument_build_execute(
        params,
        context,
        tool_id=MSI_TOOL_ID,
        action=MSI_BUILD_ACTION,
        mime_type=MSI_MIME_TYPE,
        run_build=run_msi_build,
        sanitize_name=False,
    )


# Revision 6 §6.5: the first-class `apk` Instrument Tool, registered exactly as
# `msi` is -- `internal`, no PEO in any outcome (no network exists, so there is
# no effect observed by an outside party, §6.8). Same shared mapping of the
# runner outcome onto `ToolExecutionResult` / `ProducedArtifactSpec`.
async def _apk_build_execute(params: BaseModel, context: ToolInvocationContext) -> ToolInvocationExecutionOutcome:
    assert isinstance(params, ApkBuildParams)
    return await _instrument_build_execute(
        params,
        context,
        tool_id=APK_TOOL_ID,
        action=APK_BUILD_ACTION,
        mime_type=APK_MIME_TYPE,
        run_build=run_apk_build,
        sanitize_name=True,
    )


async def _instrument_build_execute(
    params: BaseModel,
    context: ToolInvocationContext,
    *,
    tool_id: str,
    action: str,
    mime_type: str,
    run_build,
    sanitize_name: bool,
) -> ToolInvocationExecutionOutcome:
    started_at = datetime.now(UTC).isoformat()
    if context.declaration_index is None:
        # §6.10: the provenance back-reference needs the declaration's index
        # in `tool_invocations`. `process_tool_invocation_batch` always sets
        # it for an internal entry; refuse before any effect if it is absent
        # rather than produce an Artifact that cannot carry its provenance.
        return ToolInvocationExecutionOutcome(
            result=_instrument_refusal(
                context,
                tool_id,
                action,
                f"{tool_id} build refused: the invocation index is not available.",
                started_at=started_at,
            )
        )

    outcome = await run_build(workspace_path=context.workspace_path, root=params.root, output=params.output)
    result = ToolExecutionResult(
        tool_id=tool_id,
        action=action,
        project_id=context.project_id,
        workspace_id=context.workspace_id,
        status=outcome.status,
        exit_code=outcome.exit_code,
        stdout=_instrument_stdout(outcome.message, outcome.stdout_tail),
        stderr=outcome.stderr_tail,
        truncated=outcome.truncated,
        started_at=outcome.started_at,
        finished_at=outcome.finished_at,
    )
    if (
        outcome.status != "ok"
        or outcome.content is None
        or outcome.output is None
        or outcome.input_snapshot_sha256 is None
        or outcome.result_sha256 is None
    ):
        return ToolInvocationExecutionOutcome(result=result)
    provenance = ToolArtifactProvenance(
        tool_id=tool_id,
        action=action,
        invocation_index=context.declaration_index,
        image=outcome.image,
        input_snapshot_sha256=outcome.input_snapshot_sha256,
        result_sha256=outcome.result_sha256,
    )
    basename = outcome.output.rsplit("/", 1)[-1]
    produced = ProducedArtifactSpec(
        filename=sanitize_filename(basename) if sanitize_name else basename,
        mime_type=mime_type,
        content=outcome.content,
        tool_provenance=provenance,
    )
    return ToolInvocationExecutionOutcome(result=result, produced_artifact=produced)


def _instrument_stdout(message: str, stdout_tail: str) -> str:
    """The ok/error message first, then the bounded tool stdout tail (WiX
    warnings on success, the explanation on failure)."""
    if not stdout_tail:
        return message
    return f"{message}\n--- tool stdout (tail) ---\n{stdout_tail}"


def _instrument_refusal(
    context: ToolInvocationContext, tool_id: str, action: str, message: str, *, started_at: str
) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_id=tool_id,
        action=action,
        project_id=context.project_id,
        workspace_id=context.workspace_id,
        status="error",
        exit_code=None,
        stdout="",
        stderr=message,
        truncated=False,
        started_at=started_at,
        finished_at=datetime.now(UTC).isoformat(),
    )



def _register_defaults(registry: ToolInvocationRegistry) -> None:
    git_boundary = get_tool("git").boundary
    for git_action in ("status", "log"):
        registry.register(
            ToolInvocationActionSpec(
                tool_id="git",
                action=git_action,
                boundary=git_boundary,
                params_model=NoParams,
                execute=_git_executor(git_action),
            )
        )
    # Project Build Source Foundation ADR SS6.5: the only two forward-only
    # mutating Git actions -- a local write inside the selected Workspace's
    # own repository, so `internal` (same boundary as status/log).
    for git_action, git_params in (("add", GitAddParams), ("commit", GitCommitParams)):
        registry.register(
            ToolInvocationActionSpec(
                tool_id="git",
                action=git_action,
                boundary=git_boundary,
                params_model=git_params,
                execute=_git_executor(git_action),
            )
        )

    # Project-local canonical ADR lifecycle ADR SS5.4: narrow server-owned
    # promotion, explicit `internal` boundary, no PEO (no tool_registry.py
    # TOOLS row, like `msi`/`apk`).
    registry.register(
        ToolInvocationActionSpec(
            tool_id="project_adr",
            action="promote",
            boundary="internal",
            params_model=ProjectAdrPromoteParams,
            execute=_project_adr_promote_execute,
        )
    )

    # Project-local canonical ADR lifecycle ADR Revision 4 SS5.2a: narrow
    # server-owned Review Evidence recording, `internal`, no PEO (no
    # tool_registry.py TOOLS row, like `project_adr`/`msi`/`apk`).
    registry.register(
        ToolInvocationActionSpec(
            tool_id="adr_review",
            action="record_review",
            boundary="internal",
            params_model=AdrReviewRecordParams,
            execute=_adr_review_record_execute,
        )
    )

    docker_boundary = get_tool("docker").boundary
    for docker_action in ("containers", "images"):
        registry.register(
            ToolInvocationActionSpec(
                tool_id="docker",
                action=docker_action,
                boundary=docker_boundary,
                params_model=NoParams,
                execute=_docker_executor(docker_action),
            )
        )

    postgres_boundary = get_tool("postgres").boundary
    for postgres_action in ("overview", "tables"):
        registry.register(
            ToolInvocationActionSpec(
                tool_id="postgres",
                action=postgres_action,
                boundary=postgres_boundary,
                params_model=NoParams,
                execute=_postgres_executor(postgres_action),
            )
        )

    wordpress_boundary = get_tool("wordpress").boundary
    for wordpress_action in ("site_info", "list_posts"):
        registry.register(
            ToolInvocationActionSpec(
                tool_id="wordpress",
                action=wordpress_action,
                boundary=wordpress_boundary,
                params_model=NoParams,
                execute=_wordpress_executor(wordpress_action),
            )
        )


    # Telegram Outbound Delivery Phase 1 ADR SS5.9/SS5.12: `telegram_bot`
    # is the first Tool with mixed action-level boundaries. Once that
    # record's revision to tool_registry.py's telegram_bot row takes
    # boundary/risk to the Tool's *highest*-sensitivity action
    # ("external"/"write"), `get_tool("telegram_bot").boundary` no longer
    # describes bot_info/webhook_info -- so, unlike every other Tool
    # above, both are registered with an explicit, literal "internal"
    # here rather than derived from Tool-level metadata. This is what
    # keeps their registration, schema, executor, and readiness check
    # completely unchanged (ADR Acceptance Criterion 11): the
    # authoritative, mechanically-enforced boundary was always
    # ToolInvocationActionSpec.boundary, never the Tool-level field (ADR
    # SS5.12).
    for telegram_action in ("bot_info", "webhook_info"):
        registry.register(
            ToolInvocationActionSpec(
                tool_id="telegram_bot",
                action=telegram_action,
                boundary="internal",
                params_model=NoParams,
                execute=_telegram_bot_executor(telegram_action),
            )
        )
    registry.register(
        ToolInvocationActionSpec(
            tool_id="telegram_bot",
            action="send_artifact",
            boundary="external",
            params_model=SendArtifactParams,
            execute=_telegram_send_artifact_execute,
            resolve_destination=resolve_telegram_destination,
        )
    )
    registry.register(
        ToolInvocationActionSpec(
            tool_id="telegram_bot",
            action="send_text",
            boundary="external",
            params_model=SendTextParams,
            execute=_telegram_send_text_execute,
            resolve_destination=resolve_telegram_destination,
            # Telegram Bot Completion Notification ADR SS5.3: the ONLY
            # action that carries the non-default approval policy. Its
            # effect stays truthfully `external` (a real Telegram message
            # is delivered); it simply no longer requires a per-message
            # human PEO Approve. Every other external action -- including
            # telegram_bot/send_artifact just above -- keeps the default
            # "human_peo" policy.
            approval="trusted_operator_notification",
        )
    )

    # Telegram MTProto Outbound Delivery Phase 1 ADR SS5.2/SS5.3/SS5.5:
    # three new actions under the separate tool_id "telegram_mtproto" --
    # (tool_id, action) is the registry's composite key, so send_text/
    # send_artifact reusing telegram_bot's own action names is not a
    # collision (ADR SS5.5/SS5.14). Explicit literal boundaries, the same
    # precedent telegram_bot's own mixed-boundary registration above
    # already established, rather than deriving from
    # get_tool("telegram_mtproto").boundary (that Tool-level value already
    # describes interactive login, the Tool's maximum-sensitivity action,
    # not any one of these three).
    registry.register(
        ToolInvocationActionSpec(
            tool_id="telegram_mtproto",
            action="lookup_recipient",
            boundary="internal",
            params_model=TelegramMtprotoLookupRecipientParams,
            execute=_telegram_mtproto_lookup_recipient_execute,
        )
    )
    registry.register(
        ToolInvocationActionSpec(
            tool_id="telegram_mtproto",
            action="send_artifact",
            boundary="external",
            params_model=TelegramMtprotoSendArtifactParams,
            execute=_telegram_mtproto_send_artifact_execute,
            resolve_destination_from_params=resolve_telegram_mtproto_destination_from_params,
        )
    )
    registry.register(
        ToolInvocationActionSpec(
            tool_id="telegram_mtproto",
            action="send_text",
            boundary="external",
            params_model=TelegramMtprotoSendTextParams,
            execute=_telegram_mtproto_send_text_execute,
            resolve_destination_from_params=resolve_telegram_mtproto_destination_from_params,
        )
    )

    # Agent Media Production Foundation Phase 1 ADR SS5.2: `browser_media`
    # is registered only here -- deliberately no tool_registry.py TOOLS row,
    # so there is no `get_tool("browser_media")` to derive a boundary from
    # (unlike every Tool above except telegram_bot's own mixed-boundary
    # actions). All three actions are explicitly `boundary="internal"`
    # literals, exactly as the ADR requires.
    # Managed-Machine Governance and Device Connections

    registry.register(
        ToolInvocationActionSpec(
            tool_id="browser_media",
            action="capture_screenshot",
            boundary="internal",
            params_model=CaptureScreenshotParams,
            execute=_capture_screenshot_execute,
        )
    )
    registry.register(
        ToolInvocationActionSpec(
            tool_id="browser_media",
            action="capture_video",
            boundary="internal",
            params_model=CaptureVideoParams,
            execute=_capture_video_execute,
        )
    )
    registry.register(
        ToolInvocationActionSpec(
            tool_id="browser_media",
            action="transcode_video",
            boundary="internal",
            params_model=TranscodeVideoParams,
            execute=_transcode_video_execute,
        )
    )

    # Agent-Driven Project Build Execution ADR §6.8: `msi` is registered only
    # here (no tool_registry.py TOOLS row -- optional per the ADR), with an
    # explicit `internal` boundary and exactly two params.
    registry.register(
        ToolInvocationActionSpec(
            tool_id=MSI_TOOL_ID,
            action=MSI_BUILD_ACTION,
            boundary="internal",
            params_model=MsiBuildParams,
            execute=_msi_build_execute,
        )
    )

    # Agent-Driven Project Build Execution ADR Revision 6 §6.5/§6.8: `apk`,
    # registered the same way -- explicit `internal` boundary, exactly two
    # params, no PEO.
    registry.register(
        ToolInvocationActionSpec(
            tool_id=APK_TOOL_ID,
            action=APK_BUILD_ACTION,
            boundary="internal",
            params_model=ApkBuildParams,
            execute=_apk_build_execute,
        )
    )


_register_defaults(tool_invocation_registry)

# Public Distribution ADR §5.7.1 seam S-3: the `environment_ops` / `device_ops` / `server_ops`
# registrations are private-edition code. `managed_machine_tools` registers them into
# `tool_invocation_registry` when it is imported; it is loaded here, AFTER the shared defaults,
# by an explicit, name-checked `except ModuleNotFoundError` -- where the module is absent those
# pairs are simply not registered, and a missing dependency of ANY OTHER module is re-raised.
# `import_module` (not `from .managed_machine_tools import <name>`) is deliberate: when that
# module was imported FIRST it is already in `sys.modules` (still initializing) and is returned
# as is, then registers itself at its own end -- the import order between the two cannot matter.
try:
    importlib.import_module(f"{__package__}.managed_machine_tools")
except ModuleNotFoundError as _managed_machine_tools_error:
    if _managed_machine_tools_error.name != f"{__package__}.managed_machine_tools":
        raise
