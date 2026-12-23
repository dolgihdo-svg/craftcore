import json
from importlib import import_module
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    computed_field,
    field_validator,
    model_serializer,
    model_validator,
)


# Public Distribution ADR §5.7.1 seam S-5 / §8.9 (operator decision O-1): the managed-machine wire models and the private
# API-contract extensions live in `managed_machine_models`, a pure leaf. It contributes (a) the private Workspace Activity
# Timeline enum values and (b) the private `ChatRunStatus` managed-machine projection fields. Loaded by an explicit,
# name-checked `except ModuleNotFoundError` (a missing dependency of ANY OTHER module is re-raised). Where it is absent the
# public contract simply has neither: no fallback value is invented.
try:
    _managed_machine_models = import_module(f"{__package__}.managed_machine_models")
except ModuleNotFoundError as _managed_machine_models_error:
    if _managed_machine_models_error.name != f"{__package__}.managed_machine_models":
        raise
    _managed_machine_models = None
_PRIVATE_TIMELINE_SOURCE_TYPES: tuple[str, ...] = (
    _managed_machine_models.TIMELINE_SOURCE_TYPES if _managed_machine_models is not None else ()
)
_PRIVATE_TIMELINE_ACTIVITY_TYPES: tuple[str, ...] = (
    _managed_machine_models.TIMELINE_ACTIVITY_TYPES if _managed_machine_models is not None else ()
)


class Workspace(BaseModel):
    id: str
    name: str
    path: str


class StandardSecretStatus(BaseModel):
    """Secure Credentials Vault Foundation Phase 1 ADR §5.6/§7.2: metadata
    only for one code-registered Standard Secret. Never carries the
    plaintext value, the ciphertext, or the master key (§9 items 1-4).
    """

    standard_key: str
    label: str
    configured: bool
    migration_ready: bool
    secret_version: int | None = None
    updated_at: str | None = None


class StandardSecretListResponse(BaseModel):
    secrets: list[StandardSecretStatus] = Field(default_factory=list)


class CustomSecretMetadata(BaseModel):
    """Secure Credentials Vault Foundation Phase 1 ADR §5.4/§5.6: metadata
    only for one operator-named Custom Secret (`id` is the stable
    identity, §5.4)."""

    id: str
    name: str
    secret_version: int
    updated_at: str


class CustomSecretListResponse(BaseModel):
    secrets: list[CustomSecretMetadata] = Field(default_factory=list)


class WorkspacePromptResponse(BaseModel):
    """The saved Prompt editor value for one Workspace (workspace_prompt_store.py).

    A singleton Supporting Entity, at most one per (project_id,
    workspace_id) pair, per
    docs/decisions/project-workflow-product-model-clarification-adr.md
    §5.9/§5.10. Row-absence and a saved empty string are both represented
    as `text=""` -- there is no distinct "not found" case for the value
    itself.
    """

    text: str = ""


class UpdateWorkspacePromptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    workspace_id: str
    text: str = ""


class PlatformRole(BaseModel):
    """Platform Roles Library -- Product Capability Foundation Phase 2
    (docs/decisions/role-aware-prompt-builder-product-capability-
    foundation-phase2-adr.md SS5.1/SS5.3): a platform-scoped Supporting
    Entity (platform_role_store.py) -- never Workspace-scoped, never tied
    to any particular Project. List shape only, no `contract_text`; used
    by both the Settings role list and the Prompt Builder role selector.
    `is_builtin` distinguishes a role seeded from this repository's own
    `roles/*.md` (SS5.4) from one added later via `/import` (SS5.8).
    """

    id: str
    name: str
    is_builtin: bool


class PlatformRoleDetail(PlatformRole):
    """`PlatformRole` plus its full `contract_text`. Used only by the
    Settings role viewer (SS5.5/SS5.7) and by the response of a successful
    import (SS5.8) -- Prompt Builder's own generation call never requests
    this separately; it reads `contract_text` server-side inside
    `build_prompt_generation_prompt()` (SS5.6).
    """

    contract_text: str


class PlatformRoleListResponse(BaseModel):
    roles: list[PlatformRole] = Field(default_factory=list)


class CanonicalExecutionRole(BaseModel):
    """Role Execution Foundation (docs/decisions/
    role-execution-foundation-adr.md SS3.5): one entry of the read-only
    Canonical Execution Role API's response -- the composer Role
    selector's only source. Never carries a filesystem path; never
    includes a `platform_roles`-only row (Product Strategist, by name)
    regardless of what Settings' Prompt-Builder-facing Roles surface
    shows.
    """

    name: str


class CanonicalExecutionRoleListResponse(BaseModel):
    roles: list[CanonicalExecutionRole] = Field(default_factory=list)


class WorkspacePromptGenerationRequest(BaseModel):
    """SS5.6: user intent is mandatory; target_role is optional at the
    schema level but Phase 1 authorizes role-backed generation only
    (SS5.4), so an absent target_role is itself a missing-prerequisite
    refusal, not a generic-generation fallback. `selected_agent` mirrors
    OrchestratorRecommendationRequest's own optional-with-server-side-
    default shape (SS5.9).
    """

    model_config = ConfigDict(extra="forbid")

    project_id: str
    workspace_id: str
    target_role: str | None = None
    user_intent: str = ""
    selected_agent: str | None = None


class WorkspacePromptGenerationResponse(BaseModel):
    """Read-only, never persisted (SS5.3: Prompt Generation Request is an
    Execution (Run) in kind but deliberately unpersisted). `status`
    distinguishes a successful draft, a deterministic or role-contract-
    interpreted missing-prerequisite refusal (SS5.6/SS5.7), and the same
    two technical-failure categories OrchestratorRecommendationResponse
    already uses -- never a partial or hedged draft alongside a refusal.
    """

    status: Literal["ok", "missing_prerequisite", "agent_error", "timeout"]
    draft_text: str | None = None
    missing_prerequisite: str | None = None
    error: str | None = None
    agent_id: str = ""


# Project Plan Consistency Foundation Phase 1
# (docs/decisions/project-plan-consistency-foundation-phase1-adr.md SS5.1):
# the closed vocabulary for every Milestone status *write* path. Read paths
# (`ProjectMilestone.status` itself) deliberately stay `str`, not this type
# -- see the docstring on `ProjectMilestone` below for why.
MilestoneStatus = Literal["planned", "completed"]


def _is_completed_status(status: str) -> bool:
    """The single normalization rule for legacy-tolerant completion checks
    (ADR SS7.3): only the exact literal `"completed"` counts as completed.
    Any other stored value -- including a legacy free-text value that
    predates the closed vocabulary -- is treated as not-completed. Used by
    both `ProjectLifecycle.progress` and `ProjectLifecycle.status` below so
    the two derived fields can never disagree about what counts.
    """

    return status == "completed"


class ProjectMilestone(BaseModel):
    id: str
    title: str
    description: str = ""
    # Deliberately `str`, not `MilestoneStatus` (ADR SS5.1): storage/
    # projects.json can already contain a non-conforming legacy value (e.g.
    # a Milestone manually set to Russian free text). Typing this field
    # `Literal["planned", "completed"]` would make `Project.model_validate()`
    # raise on every read of such a Project. Every *write* path
    # (`CreateMilestoneRequest`, `UpdateMilestoneRequest` below) is typed
    # `MilestoneStatus` instead, so new/edited data can only ever be
    # conforming -- the system converges lazily, one Milestone at a time,
    # as each is actually touched (ADR SS7.3), never via a bulk migration.
    status: str = "planned"
    notes: str = ""


class ProjectLifecycle(BaseModel):
    goal: str = ""
    architecture_notes: str = ""
    # Project Plan Consistency Foundation Phase 1 (ADR SS5.3): a reference
    # to one of this same Project's own `milestones[].id`, not free text.
    # Empty string means "unset", the same sentinel convention already used
    # by `goal`/`architecture_notes` above. Never denormalized into a
    # stored title -- always resolved fresh against `milestones` by every
    # reader (frontend `composeProjectPlanPrompt()`/Quick Overview/
    # Orchestrator context, ADR SS5.7).
    current_stage_milestone_id: str = ""
    milestones: list[ProjectMilestone] = Field(default_factory=list)

    # ADR SS5.4/SS5.5: `progress` and `status` are derived, read-only
    # values -- never persisted as independent input, never accepted from
    # a client (removed from `UpdateProjectLifecycleRequest` below). Both
    # are computed fresh from `milestones` on every serialization, so
    # neither can ever disagree with the Milestones they summarize. A
    # `computed_field` is included in `model_dump()` by default, so an
    # incidental copy may end up written into `storage/projects.json` on
    # save -- explicitly accepted, not a defect, because neither field is
    # ever read back from storage as its source of truth (ADR SS5.4).

    @computed_field  # type: ignore[prop-decorator]
    @property
    def progress(self) -> str:
        total = len(self.milestones)
        if total == 0:
            # ADR SS5.4 zero-Milestone boundary: never "0/0" -- genuinely
            # ambiguous between "already done" and "nothing planned yet".
            return "No milestones yet"
        completed = sum(1 for milestone in self.milestones if _is_completed_status(milestone.status))
        return f"{completed}/{total}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status(self) -> Literal["active", "completed"]:
        # ADR SS5.5, Product Owner rule verbatim: completed only when at
        # least one Milestone exists and every Milestone is completed; a
        # Project with zero Milestones is always active.
        if not self.milestones:
            return "active"
        if all(_is_completed_status(milestone.status) for milestone in self.milestones):
            return "completed"
        return "active"


class Project(BaseModel):
    id: str
    name: str
    workspaces: list[Workspace] = Field(default_factory=list)
    lifecycle: ProjectLifecycle = Field(default_factory=ProjectLifecycle)


class CreateProjectRequest(BaseModel):
    name: str
    path: str | None = None
    workspace_name: str | None = None


class RenameProjectRequest(BaseModel):
    name: str


class UpdateProjectLifecycleRequest(BaseModel):
    # ADR SS5.4: `extra="forbid"` makes submitting a now-removed `progress`/
    # `status`/`current_stage` key an observable `4xx`, not a silent no-op
    # -- the same convention `CreateTargetRequest` already uses.
    model_config = ConfigDict(extra="forbid")

    goal: str = ""
    architecture_notes: str = ""
    current_stage_milestone_id: str = ""


class CreateMilestoneRequest(BaseModel):
    title: str
    description: str = ""
    status: MilestoneStatus = "planned"
    notes: str = ""


class UpdateMilestoneRequest(BaseModel):
    title: str
    description: str = ""
    status: MilestoneStatus = "planned"
    notes: str = ""


class AttachmentMetadata(BaseModel):
    id: str
    original_filename: str
    stored_filename: str
    mime_type: str
    size: int
    uploaded_at: str
    local_path: str


class UploadAttachmentsResponse(BaseModel):
    attachments: list[AttachmentMetadata] = Field(default_factory=list)


class WorkspaceMemoryDocument(BaseModel):
    """A document in a workspace's Workspace Memory (workspace_memory_store.py).

    Deliberately has no local_path/absolute-path field: unlike
    AttachmentMetadata, this model is safe to return to the client as-is —
    stored_filename is always a plain basename (never a path), and the
    actual on-disk location is always re-derived server-side from
    (workspace_path, stored_filename), never trusted from the client.

    `kind`/`expires_at` were added by Workspace Memory Foundation Phase 2
    (docs/decisions/workspace-memory-foundation-phase2-adr.md SS4.2), as a
    pure additive schema change, not a migration: a manifest entry written
    before Phase 2 has neither key and parses with the defaults below
    (kind="persistent", expires_at=None), exactly as Phase 1's own
    tolerant-parsing design already anticipated. `expires_at` is populated
    only when kind == "temporary"; it is an absolute UTC ISO-8601
    timestamp, never a relative duration.
    """

    id: str
    original_filename: str
    stored_filename: str
    mime_type: str
    size: int
    uploaded_at: str
    kind: Literal["temporary", "persistent"] = "persistent"
    expires_at: str | None = None


class WorkspaceMemoryListResponse(BaseModel):
    documents: list[WorkspaceMemoryDocument] = Field(default_factory=list)


class UploadWorkspaceMemoryResponse(BaseModel):
    documents: list[WorkspaceMemoryDocument] = Field(default_factory=list)


# Build Infrastructure — Foundation (docs/decisions/
# build-infrastructure-foundation-adr.md, Accepted). Phase 1 domain
# contract only: these types describe the Build domain model on which
# later phases build; no build/vendor/Docker/Wine/WiX/MSI execution
# happens anywhere in this module. "Build Output Type" (never "Build
# Target" — §4: `Target` is already Server Target/Device in this
# repository) is the fixed, platform-owned, non-extensible-by-caller
# catalog of what a Build Job can produce.
BuildOutputType = Literal["windows_exe", "windows_msi"]

# §6.3: server-owned, allow-listed Build Executor identities. Not
# caller-extensible -- a caller never supplies an executor id, only an
# `output_type`; the server maps `output_type` to the executor(s) via
# BUILD_OUTPUT_TYPE_STEP_PLAN below.
BuildExecutorId = Literal["linux_native_go", "craftcore_wine_wix"]

# §6.16: single `status`, active set followed by exactly one terminal
# outcome. `registering` is the cancellation linearization point (§6.16.1):
# it is entered only once, atomically, and is the boundary after which a
# Job's outcome is exclusively `succeeded` or `artifact_registration_failed`.
BuildJobStatus = Literal[
    "queued",
    "building",
    "validating",
    "registering",
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "resource_precondition_failed",
    "cleanup_failed",
    "artifact_registration_failed",
]

BUILD_JOB_ACTIVE_STATUSES: tuple[BuildJobStatus, ...] = (
    "queued",
    "building",
    "validating",
    "registering",
)

# The active statuses a Job can still be in BEFORE the §6.16.1
# linearization point (entry into `registering`) -- the only statuses from
# which cancellation, a generic `failed`, `cleanup_failed`, or `timed_out`
# outcome may still be reached. Once a Job is in `registering`, the only
# reachable terminal outcomes are `succeeded` and
# `artifact_registration_failed` (§6.16.1).
BUILD_JOB_PRE_REGISTERING_ACTIVE_STATUSES: tuple[BuildJobStatus, ...] = (
    "queued",
    "building",
    "validating",
)

BUILD_JOB_TERMINAL_STATUSES: tuple[BuildJobStatus, ...] = (
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "resource_precondition_failed",
    "cleanup_failed",
    "artifact_registration_failed",
)

# §6.16: `failure_stage` is populated only when `status == "failed"`.
# "recovery" is the crash/startup-reconciliation outcome (§6.17); Phase 1
# defines the value but implements no reconciliation worker.
BuildFailureStage = Literal["build", "validation", "provenance", "recovery"]

# §6.4a: one Build Step Record = one concrete application of
# (Build Executor + Build Environment) within a Job. Ordered, immutable
# once appended. `result` is None until the step actually finishes.
BuildStepResult = Literal["ok", "failed"]


class BuildStepRecord(BaseModel):
    """One ordered, immutable Build Step Record (§6.4a) -- NOT a "Build
    Stage" (that word is already taken by AGENTS.md workflow stages and by
    Project's own `current_stage_milestone_id`, §6.4a). `windows_exe` has
    exactly one; `windows_msi` has at least two (`go_exe_build`,
    `wine_wix_msi_package`) because it runs through two different Build
    Environments within one self-contained Build Job (§6.10.5) -- this is
    the authoritative multi-environment provenance record BIF-06 required;
    a single top-level `environment_id` cannot describe it.
    """

    step_name: str
    executor_id: BuildExecutorId
    environment_id: str
    environment_digest: str
    toolchain_versions: dict[str, JsonValue] = Field(default_factory=dict)
    started_at: str | None = None
    finished_at: str | None = None
    result: BuildStepResult | None = None
    checksums: dict[str, JsonValue] = Field(default_factory=dict)


# §6.2/§6.3: the server-owned recipe mapping a Build Output Type to its
# ordered Build Step plan -- never caller-supplied. `windows_msi` is
# self-contained (Option A, §6.10.5): it reuses the same `go_exe_build`
# step `windows_exe` uses, plus its own `wine_wix_msi_package` step, both
# inside one Build Job -- no predecessor-Job dependency (Option B was
# rejected).
BUILD_OUTPUT_TYPE_STEP_PLAN: dict[BuildOutputType, tuple[tuple[str, BuildExecutorId], ...]] = {
    "windows_exe": (("go_exe_build", "linux_native_go"),),
    "windows_msi": (
        ("go_exe_build", "linux_native_go"),
        ("wine_wix_msi_package", "craftcore_wine_wix"),
    ),
}


class StaticValidationEvidence(BaseModel):
    """§6.12/§6.13.2 (BIF-09): a structured, immutable block -- never the
    scalar `verification_state` Revision 1 used. This is Build-time static
    evidence (e.g. `msitools` table/structure checks) and is explicitly
    NOT Windows Runtime Verification (§6.12: `Build PASS != Windows
    Runtime Verification PASS`) -- that remains a separate future entity
    (`Verification Result -> Artifact + Verification Target`, §6.20), not
    a field on this model.
    """

    validator: str
    result: Literal["pass", "fail"]
    timestamp: str
    evidence: dict[str, JsonValue] = Field(default_factory=dict)


class BuildArtifactProvenance(BaseModel):
    """§6.13.2/§6.14: the additive provenance block a Build-produced
    Artifact carries. Absent (`None`) for every non-build Artifact --
    strictly additive, no existing Artifact is affected (§10).

    `steps` is the authoritative, ordered multi-environment provenance
    (§6.4a) -- a convenience "last environment" projection may exist
    elsewhere for UI/indexing, but is never authoritative; this list is.
    """

    sha256: str
    build_job_id: str
    output_type: BuildOutputType
    source_ref: str
    steps: list[BuildStepRecord]
    static_validation: StaticValidationEvidence


class ToolArtifactProvenance(BaseModel):
    """Agent-Driven Project Build Execution ADR §6.10: the additive,
    nested value object an Instrument Tool (`msi`, later `apk`) Artifact
    carries on `ArtifactMetadata.tool_provenance`. Not an entity and not a
    store. Only facts that are NOT already durable elsewhere:

    - `invocation_index`: the index of the Tool Invocation entry inside the
      `tool_invocations` of the message `produced_by.message_id` -- the
      back-reference to the mechanical `ToolExecutionResult`, so no new
      field is needed on the Tool Invocation side;
    - `image`: `reference@sha256:digest` of the environment image that ran;
    - `input_snapshot_sha256`: identity of the consumed input snapshot (the
      canonical digest of `isolated_tool_runner.py`). It does NOT make the
      deleted snapshot reconstructable and does NOT claim a reproducible
      build;
    - `result_sha256`: SHA-256 of exactly the bytes registered as the
      Artifact.

    Deliberately absent: commit SHA, source_ref, clean-tree flag, build_job_id
    (the Tool path has no Git/Commit or Build Job semantics).
    """

    model_config = ConfigDict(extra="forbid")

    tool_id: str = Field(min_length=1)
    action: str = Field(min_length=1)
    invocation_index: int = Field(ge=1)
    image: str = Field(pattern=r"^\S+@sha256:[0-9a-f]{64}$")
    input_snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RunReportProvenance(BaseModel):
    """Run Completion Contract ADR SS11.1/SS11.4: the additive, nested
    provenance a Run's canonical final report Artifact carries on
    `ArtifactMetadata.run_report_provenance`. `None` for every other
    Artifact. It is only evidence for register-or-adopt (SS11.3) and for UI
    grouping -- canonical status is decided by PostgreSQL
    (`chat_runs.final_report_artifact_id`), never by this block or the
    Artifact's name.
    """

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ArtifactProducedBy(BaseModel):
    """Immutable provenance for an Artifact: what produced it.

    All fields are the same logical ids already used across the rest of the
    API (ProjectStore.get_workspace()'s project_id/workspace_id, ChatStore's
    chat_id/message_id/run_id, and the chat's selected_agent) — never a
    filesystem path. message_id/run_id/agent_id are optional because a
    future producer path might not always have all three at registration
    time; project_id/workspace_id/chat_id are always known, since an
    artifact cannot be registered without first resolving a workspace.

    `producer_kind` (Build Infrastructure — Foundation ADR §6.13.1,
    BIF-03) is the ONLY change this ADR makes to this existing type: an
    additive field with a safe default, so every existing caller that
    constructs `ArtifactProducedBy(...)` without it keeps working
    unchanged, and every existing on-disk Artifact manifest remains valid
    without a data migration. It is the discriminator of the
    `ArtifactProducer` union below.
    """

    project_id: str
    workspace_id: str
    chat_id: str
    message_id: str | None = None
    run_id: str | None = None
    agent_id: str | None = None
    producer_kind: Literal["chat"] = "chat"


class BuildProducedBy(BaseModel):
    """Build Infrastructure — Foundation ADR §6.13.1 (BIF-03): the new,
    parallel producer variant for a Build-produced Artifact. Additive --
    does not change `ArtifactProducedBy` above. `chat_id`/`run_id` are
    nullable/optional (never a fake `chat_id`) because an operator-
    triggered build with no active Chat/Run is the common V1 case (§6.1);
    `build_job_id` is always required, so provenance is never lost.
    """

    project_id: str
    workspace_id: str
    build_job_id: str
    chat_id: str | None = None
    run_id: str | None = None
    agent_id: str | None = None
    producer_kind: Literal["build"] = "build"


# §6.13.1: discriminated union by `producer_kind`. A payload with an
# unrecognized `producer_kind` value fails typed validation here
# (fail-closed, BIF-03) -- ArtifactStore's existing tolerant
# `except ValueError: continue` read loop (artifact_store.py) then simply
# excludes it from projections, the same posture already applied to any
# other malformed manifest entry; it is never silently coerced into a
# Chat producer. A LEGACY manifest entry that has no `producer_kind` key
# at all never reaches this union directly -- ArtifactStore normalizes it
# to an explicit `producer_kind="chat"` first, ONLY when its shape already
# matches the pre-ADR `ArtifactProducedBy` (§6.13.1's normalization-on-read
# rule; see artifact_store.py `_normalize_legacy_produced_by`).
ArtifactProducer = Annotated[
    ArtifactProducedBy | BuildProducedBy,
    Field(discriminator="producer_kind"),
]


class ArtifactMetadata(BaseModel):
    """A single Artifact (artifact_store.py): a workspace-scoped output an
    agent explicitly declared it produced during a chat run.

    Deliberately has no local_path/absolute-path field, the same posture as
    WorkspaceMemoryDocument: stored_filename is always a plain, sanitized
    basename, and the real on-disk location is always re-derived
    server-side from (workspace_path, stored_filename), never trusted from
    the client. Artifacts are a separate Supporting Entity from Workspace
    Memory — see docs/decisions/artifacts-foundation-adr.md. The only
    transition to Workspace Memory is the explicit Save to Memory action.

    `produced_by` is now a discriminated union (Build Infrastructure —
    Foundation ADR §6.13.1): `ArtifactProducedBy` (`producer_kind="chat"`,
    unchanged existing shape) or the new `BuildProducedBy`
    (`producer_kind="build"`). `build_provenance` is additive and `None`
    for every existing/non-build Artifact (§6.13.2, §10).

    Implementation Review finding IR-03: `produced_by` and
    `build_provenance` are validated together (see
    `_producer_and_provenance_are_consistent` below) so they cannot
    disagree. This only checks what is available from THIS Artifact's own
    supplied typed metadata (`producer_kind`, both `build_job_id` values)
    — it never looks up `BuildJobStore` (Phase 1 deliberately keeps
    `ArtifactStore` independent of that Postgres store, see
    `build_job_store.py`'s own module docstring); authoritative Build Job
    existence/ownership verification belongs to the future server-owned
    finalization path the ADR places it in (§6.16, Phase 5).
    """

    id: str
    filename: str
    stored_filename: str
    mime_type: str
    size: int
    created_at: str
    produced_by: ArtifactProducer
    build_provenance: BuildArtifactProvenance | None = None
    # Agent-Driven Project Build Execution ADR §6.10: additive, `None` for
    # every existing/non-Tool Artifact, no data migration. Valid only for a
    # `producer_kind="chat"` Artifact and never together with
    # `build_provenance`.
    tool_provenance: ToolArtifactProvenance | None = None
    # Run Completion Contract ADR SS11.1/SS11.4: additive, `None` for every
    # existing Artifact, no data migration. Valid only for a chat-produced
    # Artifact and mutually exclusive with build/tool provenance.
    run_report_provenance: RunReportProvenance | None = None

    @model_validator(mode="after")
    def _producer_and_provenance_are_consistent(self) -> "ArtifactMetadata":
        """IR-03: `BuildArtifactProvenance.build_job_id` is documented
        (§6.13.2) as duplicate/convenience information for a Build
        Artifact, never an independent authority — but it must still
        agree with `produced_by.build_job_id`, the actual authority. A
        Build producer (`producer_kind="build"`) always carries
        `build_provenance` — it is what makes an Artifact a genuine,
        fully-finalized Build Artifact (§6.13.2) rather than a bare
        producer tag — and a non-Build producer never carries it (§10:
        "для остальных (не-build) producer этот provenance-блок
        отсутствует"), so the two states are mutually exclusive.
        """
        if isinstance(self.produced_by, BuildProducedBy):
            if self.build_provenance is None:
                raise ValueError(
                    "A Build-produced Artifact (producer_kind='build') requires build_provenance."
                )
            if self.produced_by.build_job_id != self.build_provenance.build_job_id:
                raise ValueError(
                    "produced_by.build_job_id and build_provenance.build_job_id must match "
                    f"({self.produced_by.build_job_id!r} != {self.build_provenance.build_job_id!r})."
                )
            # No further project_id/workspace_id cross-check is possible
            # here: BuildArtifactProvenance (§6.13.2) intentionally carries
            # no project_id/workspace_id fields of its own (only
            # produced_by does) -- there is no second copy in this
            # Artifact's own typed metadata to compare against, and this
            # validator does not invent one via a BuildJobStore lookup.
        elif self.build_provenance is not None:
            raise ValueError(
                "build_provenance is only valid for a Build-produced Artifact (producer_kind='build')."
            )
        if self.tool_provenance is not None:
            # ADR §6.10: a Tool-produced Artifact is a chat-produced one and
            # never a Build Package Artifact -- the two provenance blocks are
            # mutually exclusive.
            if not isinstance(self.produced_by, ArtifactProducedBy):
                raise ValueError("tool_provenance is only valid for a chat-produced Artifact (producer_kind='chat').")
            if self.build_provenance is not None:
                raise ValueError("tool_provenance and build_provenance are mutually exclusive.")
        if self.run_report_provenance is not None:
            if not isinstance(self.produced_by, ArtifactProducedBy):
                raise ValueError(
                    "run_report_provenance is only valid for a chat-produced Artifact (producer_kind='chat')."
                )
            if self.build_provenance is not None or self.tool_provenance is not None:
                raise ValueError(
                    "run_report_provenance is mutually exclusive with build_provenance and tool_provenance."
                )
        return self


class ArtifactListResponse(BaseModel):
    artifacts: list[ArtifactMetadata] = Field(default_factory=list)


ProjectFileKind = Literal["file", "directory", "symlink", "other"]


class ProjectFileEntry(BaseModel):
    """One row of the Project Files listing (docs/decisions/project-files-adr.md SS5.3)."""

    name: str
    kind: ProjectFileKind
    size: int | None = None
    modified: str
    identity: str


class ProjectFilesListResponse(BaseModel):
    path: str
    entries: list[ProjectFileEntry] = Field(default_factory=list)
    omitted_entries: int = 0
    truncated: bool = False


class ProjectFilesDeleteResponse(BaseModel):
    deleted_kind: ProjectFileKind
    deleted_entries: int


class ArtifactReference(BaseModel):
    """Minimal, denormalized pointer to an Artifact, embedded on a
    StoredMessage. Never the full ArtifactMetadata (no produced_by, no
    stored_filename) and never a path — only what message rendering needs
    to draw a card and call the Artifact API by id. Mirrors how
    AttachmentMetadata's own id/filename/mime_type/size fields are already
    what a message needs to render an attachment, without re-fetching it.
    """

    id: str
    filename: str
    mime_type: str
    size: int


class ArtifactMilestoneLink(BaseModel):
    """A single Artifact <-> Milestone link
    (artifact_milestone_link_store.py).

    See docs/decisions/milestone-activity-linkage-foundation-phase1-adr.md.
    Project-owned (keyed by `project_id`, never `workspace_path`) so it
    cannot leak across Project identities that share a physical Workspace
    path, unlike `ArtifactMetadata` itself (SS3/SS6.2 of that ADR).
    `artifact_id`/`milestone_id` are soft references — Artifact lives in a
    filesystem manifest and Milestone lives inside `storage/projects.json`,
    so neither is a Postgres foreign key (SS7).
    """

    project_id: str
    workspace_id: str
    artifact_id: str
    milestone_id: str
    created_at: str
    updated_at: str


class ArtifactMilestoneLinkRequest(BaseModel):
    """PUT /api/artifacts/{artifact_id}/milestone request body."""

    model_config = ConfigDict(extra="forbid")

    project_id: str
    workspace_id: str
    milestone_id: str


class ArtifactMilestoneLinkListResponse(BaseModel):
    links: list[ArtifactMilestoneLink] = Field(default_factory=list)


class RoleSelectionRequest(BaseModel):
    """Role Execution Foundation (docs/decisions/
    role-execution-foundation-adr.md SS3.3): the explicit, discriminated
    role-selection wire contract. Presence/absence of this field on
    ChatRequest itself is the state C discriminator (absent entirely); when
    present, `state` distinguishes state A ("role", `role` required) from
    state B ("no_role", `role` forbidden). A `state` value outside this
    Literal, or a `role`/`state` combination this validator rejects, fails
    the request synchronously (422) rather than being silently
    reinterpreted as state B or C -- Pydantic's own Literal/validator
    rejection is exactly the "malformed discriminator fails closed"
    behavior SS3.3 requires; no field-presence (`model_fields_set`)
    inference is used anywhere in this model (SS3.3, SS6.6).
    """

    model_config = ConfigDict(extra="forbid")

    state: Literal["role", "no_role"]
    role: str | None = None

    @model_validator(mode="after")
    def _role_matches_state(self) -> "RoleSelectionRequest":
        if self.state == "role" and not (self.role and self.role.strip()):
            raise ValueError('role_selection.role is required when state="role".')
        if self.state == "no_role" and self.role is not None:
            raise ValueError('role_selection.role must be omitted when state="no_role".')
        return self


# Public Distribution ADR §5.7.1 seam S-4 / §8.9 / R-18: the managed-machine destination wire
# model is private-edition (`managed_machine_destination_request`, a leaf module that imports
# nothing from the application). Loaded by an explicit, name-checked `except
# ModuleNotFoundError`; a missing dependency of ANY OTHER module is re-raised. Where it is absent
# the name is `None`, `ChatRequest` declares no such field and rejects the key.
try:
    from .managed_machine_destination_request import ManagedMachineDestinationRequest
except ModuleNotFoundError as _managed_machine_destination_error:
    if _managed_machine_destination_error.name != f"{__package__}.managed_machine_destination_request":
        raise
    ManagedMachineDestinationRequest = None


class ChatRequest(BaseModel):
    message: str
    project_id: str
    workspace_id: str
    chat_id: str | None = None
    execution_mode: str = "Auto"
    # Managed-Machine Governance and Device Connections
    # (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
    # SS5.21b/SS5.21b.1: per-ChatRequest only. `None` means this request
    # submitted no managed-machine destination -- the server never infers,
    # inherits, or defaults one. UI may visually remember a prior selection,
    # but backend authority exists ONLY when the current ChatRequest
    # explicitly carries the destination. Resolved synchronously (422 on any
    # invalid/unavailable destination) before the ChatRun is created.
    if ManagedMachineDestinationRequest is not None:
        managed_machine_destination: ManagedMachineDestinationRequest | None = None
    # Role Execution Foundation (docs/decisions/
    # role-execution-foundation-adr.md SS3.2/SS3.3), Implementation Review
    # correction (closing blocker, Pydantic-safe three-state wire contract):
    # per-Run, never a server-side Chat default. `None` here means one
    # thing only -- the field genuinely never appeared in the request
    # (state C, legacy first-line fallback applies) -- because the
    # `_reject_explicit_null_role_selection` validator below intercepts
    # every path (Python kwarg, `model_validate`, `model_validate_json`)
    # that would otherwise let an explicit JSON `null` collapse into that
    # same `None` value. An explicit RoleSelectionRequest is state A or B,
    # both of which unconditionally suppress first-line parsing.
    #
    # An earlier revision of this fix used a non-`RoleSelectionRequest`
    # sentinel default instead of plain `None`, to get the same inbound
    # rejection of `null`. That sentinel leaked into standard Pydantic
    # serialization: `model_dump()`/`model_dump_json()` could not represent
    # it as a valid `RoleSelectionRequest` and fell back to producing `{}`,
    # which does not round-trip (`model_validate({"role_selection": {}})`
    # fails: `state` is required) and which `model_json_schema()` could not
    # represent as a serializable default (`PydanticJsonSchemaWarning`).
    # This revision's `None`-based representation is a real, ordinary,
    # JSON-serializable value for the field's own declared type
    # (`RoleSelectionRequest | None`), so every standard Pydantic path --
    # `model_dump`, `model_dump_json`, `model_json_schema`, and the
    # `model_validate(...)`/`model_validate_json(...)` round-trip of
    # either -- works without special-casing.
    role_selection: RoleSelectionRequest | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_unavailable_managed_machine_destination(cls, data: object) -> object:
        """Where the managed-machine edition is absent the field does not exist; Pydantic's
        default would silently IGNORE the unknown key, so a supplied
        `managed_machine_destination` (even an explicit `null`) is rejected here, at request
        validation, i.e. before any ChatRun is created. A no-op in the private edition."""
        if (
            ManagedMachineDestinationRequest is None
            and isinstance(data, dict)
            and "managed_machine_destination" in data
        ):
            raise ValueError("managed_machine_destination is not supported in this edition.")
        return data

    @field_validator("role_selection", mode="before")
    @classmethod
    def _reject_explicit_null_role_selection(cls, value: object) -> object:
        """A `field_validator(mode="before")` runs only when the request
        actually supplies a value for this field -- Pydantic never invokes
        it for a field the caller omitted entirely, where the plain `None`
        default is used untouched (verified live against this project's
        installed Pydantic version before choosing this design). An
        explicit `null` is therefore the only way this validator ever
        observes `value is None`, and rejecting it here is what keeps
        state C (genuinely absent) from ever being confused with an
        explicit-but-empty decision -- without relying on
        `model_fields_set`/field-presence inference anywhere: the rejection
        is a value check inside an ordinary field validator, triggered
        deterministically by Pydantic's own "was this field's key present
        in the input" mechanism, the same mechanism every default value in
        this codebase's models already relies on (ADR SS3.3, SS6.6).
        """

        if value is None:
            raise ValueError(
                'role_selection must not be null; omit the field entirely for legacy state C, '
                'or supply {"state": "no_role"} for an explicit "No role" decision.'
            )
        return value

    @model_serializer(mode="wrap")
    def _serialize_omitting_absent_role_selection(self, handler: object) -> dict[str, object]:
        """Requirement G (Implementation Review closing correction): the
        genuinely-absent state must serialize by omitting `role_selection`
        entirely -- never as `null`, `{}`, or any other invented value.
        Standard Pydantic serialization would otherwise include
        `"role_selection": null` for every dump by default (Optional
        fields are not omitted unless the caller passes
        `exclude_none=True`), so this wrap-mode model serializer pops the
        key only when the field is genuinely unset, leaving every other
        field's own serialization (including other `None`-valued fields
        such as `chat_id`) completely unaffected.
        """

        data = handler(self)  # type: ignore[operator]
        if self.role_selection is None:
            data.pop("role_selection", None)
        return data
    attachments: list[AttachmentMetadata] = Field(default_factory=list)
    # Artifact Inputs Foundation Phase 1 (Codex): the client supplies only
    # opaque Artifact ids selected via "Use in next prompt" -- never a path,
    # filename, MIME type, or Workspace id (see
    # docs/decisions/artifact-inputs-foundation-phase1-codex-adr.md).
    # Bounded to 10 raw entries; malformed (non-UUID-shaped) ids fail request
    # validation here. Deterministic first-occurrence deduplication and
    # Workspace-scoped resolution happen server-side in
    # codex_artifact_input.py, not in this model.
    artifact_ids: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("artifact_ids")
    @classmethod
    def _artifact_ids_are_uuid_shaped(cls, value: list[str]) -> list[str]:
        for item in value:
            try:
                UUID(item)
            except ValueError as exc:
                raise ValueError(f"Invalid Artifact id: {item!r}.") from exc
        return value


class ChatResponse(BaseModel):
    run_id: str
    request_id: str
    chat_id: str
    status: str
    # Non-persistent, immediate feedback only -- currently used solely for
    # the fixed Artifact Input warnings defined by the ADR above (e.g. "all
    # selected Artifacts failed to materialize" or "Artifact Inputs are
    # Codex-only"). Never stored as a StoredMessage, chat-run error, or
    # EventBus event.
    warnings: list[str] = Field(default_factory=list)


class ChatRunConsoleInfo(BaseModel):
    """Chat Console ADR SS10.4 / SS21: the minimal, additive Console state of
    a Run. A VIEW projection only -- it carries no provider internals (no
    tokens, ports, session ids) and owns nothing."""

    state: Literal["unavailable", "live", "paused", "retained"]
    reason: str | None = None


class ChatRunStatusResponse(BaseModel):
    run_id: str
    request_id: str
    chat_id: str
    execution_mode: str = "Auto"
    status: str
    assistant_message_id: str | None = None
    error: str | None = None
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    executor_started_at: str | None = None
    executor_completed_at: str | None = None
    executor_duration_ms: int | None = None
    executor_timeout_seconds: int | None = None
    executor_timed_out: bool | None = None
    # Chat Run Cancellation Foundation Phase 1 (state model only): mirrors
    # executor_timed_out's own shape. Always None/absent-equivalent today --
    # no code path writes this field yet, since there is no cancellation
    # trigger yet (see docs/decisions/chat-run-cancellation-foundation-phase1-adr.md).
    executor_cancelled: bool | None = None
    executor_exit_code: int | None = None
    executor_error: str | None = None
    stdout_tail: str | None = None
    stderr_tail: str | None = None
    git_status_before: str | None = None
    git_diff_stat_before: str | None = None
    git_changed_files_before: list[str] = Field(default_factory=list)
    git_status_after: str | None = None
    git_diff_stat_after: str | None = None
    git_changed_files_after: list[str] = Field(default_factory=list)
    working_tree_changed: bool | None = None
    changed_after_failure: bool | None = None
    # Chat Run Executor Failure Lifecycle Consistency Foundation Phase 1
    # (independent-review correction): narrow, additive projection of the
    # same stable reason string already published on the EventBus "failed"
    # event. Only ever "executor_error" today (Path A/B); None for every
    # other failed run (timeout/cancellation already have their own
    # dedicated boolean fields above; UnsupportedChatAgentError and other
    # outer exceptions have no reason at all). Deliberately scoped to this
    # live-run status response only -- ChatRunHistoryRecord is unchanged.
    failure_reason: str | None = None
    # Managed-Machine Governance and Device Connections
    # (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
    # SS13 item 11 (frontend Devices surface): a narrow, additive, READ-ONLY
    # projection of the managed-machine Run provenance already persisted,
    # immutably, on the authoritative `chat_runs` row (SS5.20/SS5.21b/SS5.34).
    # No new store, no new write, no migration, no semantic change: an
    # ordinary Run leaves every field below null exactly as its `chat_runs`
    # row already does. `managed_machine_destination_*` mirror the resolved
    # Run-scoped destination; `active_managed_machine_plan_*` mirror the
    # currently-approved managed-machine plan pointer (SS5.22/SS5.27). The
    # frontend uses these to render a truthful Run-level managed-machine
    # indicator that survives reload -- never a Device-level "operating now"
    # state, which is not derivable from this data.
    # Operator decision O-1: these four fields are part of the response contract ONLY where the
    # managed-machine contract module is present (the same class-body conditional `ChatRequest` uses for
    # its destination field, in the same position, so the private field order is unchanged). The public
    # edition neither declares, serializes nor advertises them; the persisted `chat_runs` columns are
    # untouched and an unknown keyword is ignored by this model (no `extra`).
    if _managed_machine_models is not None:
        managed_machine_destination_kind: str | None = None
        managed_machine_destination_id: str | None = None
        active_managed_machine_plan_operation_id: str | None = None
        active_managed_machine_plan_revision: int | None = None
    # Managed Chat Agent Model + Reasoning Selection ADR
    # (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    # section 8): the three-level Run evidence model, read-only. `None`
    # is the truthful value for every historical Run and for any level
    # this Run's own lifecycle never reached -- never backfilled, never
    # inferred from a sibling level.
    requested_model: str | None = None
    requested_reasoning_effort: str | None = None
    invoked_model: str | None = None
    invoked_reasoning_effort: str | None = None
    provider_confirmed_model: str | None = None
    provider_confirmed_reasoning_effort: str | None = None
    # Run Completion Contract ADR SS20.1 (additive; every prior field is
    # unchanged): the typed authoritative terminal reason, the single
    # backend-computed `run_result` projection (consumers must use it rather
    # than guess success from `status == "completed"`), and the canonical
    # final report / notification evidence. `run_result_legacy` marks a row
    # created before the contract (completion_contract_version NULL), whose
    # `run_result` is computed from its historical fields (SS21.2).
    # `outcome`/`outcome_summary` are the provider's claim, now also
    # exposed here (SS20.1).
    terminal_reason: str | None = None
    run_result: str | None = None
    run_result_legacy: bool = False
    final_report_artifact_id: str | None = None
    completion_notification_state: str | None = None
    completion_contract_version: int | None = None
    outcome: str | None = None
    outcome_summary: str | None = None
    # Chat Console ADR SS21: additive, backward compatible. `execution_path`
    # is the Run's immutable path (`headless` for every historical Run);
    # `console` is the minimal Chat Console state.
    execution_path: str = "headless"
    console: ChatRunConsoleInfo | None = None


class ChatRunHistoryRecord(BaseModel):
    """Execution History Foundation Phase 1E: one durable Chat Run outcome
    snapshot, read from the existing `chat_runs` table joined with `chats`
    for ownership/agent_id -- no new table, no denormalized ownership
    columns (see
    docs/decisions/execution-history-foundation-phase1e-chat-run-adr.md).
    """

    run_id: str
    chat_id: str
    agent_id: str
    # PEO Enforcement Foundation (docs/decisions/
    # peo-enforcement-foundation-adr.md SS5.2, SS7): `waiting_for_human_approval`
    # is a non-terminal interlude within one logical execution -- a run
    # paused at a human-approval boundary. Never treated as completed or
    # failed by any consumer.
    status: Literal["queued", "running", "waiting_for_human_approval", "completed", "failed"]
    executor_cancelled: bool | None = None
    executor_timed_out: bool | None = None
    error: str | None = None
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    executor_duration_ms: int | None = None
    # Chat Run Outcome Foundation Phase 1
    # (docs/decisions/chat-run-outcome-foundation-phase1-adr.md): nullable,
    # Codex-only self-declared project Outcome. Null for every non-Codex
    # agent, every non-completed run, and every row predating this phase --
    # never inferred, never backfilled.
    outcome: Literal[
        "resolved",
        "no_changes_required",
        "clarification_required",
        "confirmation_required",
        "blocked",
    ] | None = None
    outcome_summary: str | None = None
    # Agent Health Durable History Foundation Phase 1 (docs/decisions/
    # agent-health-durable-history-foundation-phase1-adr.md section 4.3):
    # additive, nullable projection of the already-existing
    # chat_runs.executor_interrupted_by_restart column (added by Diagnostics
    # and Execution Event Persistence Foundation Phase 1). A consumer
    # deriving a failure/timeout count from this record must exclude any row
    # with this set true, exactly as it must already exclude
    # executor_cancelled -- see that ADR section 4.4.
    executor_interrupted_by_restart: bool | None = None
    # Run Completion Contract ADR SS20.1: see ChatRunStatusResponse.
    terminal_reason: str | None = None
    run_result: str | None = None
    run_result_legacy: bool = False
    final_report_artifact_id: str | None = None
    completion_notification_state: str | None = None
    completion_contract_version: int | None = None


class ChatRunHistoryListResponse(BaseModel):
    executions: list[ChatRunHistoryRecord] = Field(default_factory=list)


class ChatSummary(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str
    selected_agent: str = "codex"
    title_manually_edited: bool = False
    title_auto_generated: bool = False
    # Chat Workspace Attribution Foundation Phase 1: null for a chat created
    # before this phase (never backfilled -- see
    # docs/decisions/chat-workspace-attribution-foundation-phase1-adr.md
    # section 6). Always set for a chat created from this phase on.
    project_id: str | None = None
    workspace_id: str | None = None
    # Managed Chat Agent Model + Reasoning Selection ADR section 7: `None`
    # means Provider Default -- never a concrete model identity. `None`
    # on every Chat this ADR's mechanism never touched (legacy, section
    # 27).
    selected_model: str | None = None
    selected_reasoning_effort: str | None = None


class CreateChatRequest(BaseModel):
    # Chat Workspace Attribution Foundation Phase 1: required, resolved
    # server-side through ProjectStore.get_workspace() before a chat is ever
    # created -- the same pattern every other Workspace-scoped creation path
    # already uses (create_terminal_session_metadata, create_target). Never
    # trusted beyond using it to look up the real Workspace row.
    project_id: str
    workspace_id: str
    title: str | None = None
    selected_agent: str | None = None
    # Managed Chat Agent Model + Reasoning Selection ADR section 28: "New
    # Chat: select Agent -> ... select Model or truthful Provider Default
    # -> ... -> start Chat". Both default to None (Provider Default);
    # validated against the Model Catalog the same way a later mutation
    # is (section 20) before the Chat is created.
    selected_model: str | None = None
    selected_reasoning_effort: str | None = None


class UpdateChatRequest(BaseModel):
    title: str


class ChatListResponse(BaseModel):
    chats: list[ChatSummary] = Field(default_factory=list)


class ToolExecutionResult(BaseModel):
    # Agent Tool Invocation Foundation SS5.7/SS13.7: widened from the
    # original five-tool-id/ten-action closed Literal to `str` so this same,
    # otherwise-unchanged shape can also carry the result of a test-only
    # Tool Invocation Action (ADR SS13 criterion 7-9's "not a real Tool")
    # without a second, parallel result model. Real callers are unaffected:
    # every existing producer still only ever sets one of the original five
    # tool_id values.
    tool_id: str
    action: str
    project_id: str
    workspace_id: str
    status: Literal["ok", "error", "timeout"]
    exit_code: int | None
    stdout: str
    stderr: str
    truncated: bool
    started_at: str
    finished_at: str


class ToolInvocationReference(BaseModel):
    """Minimal display/audit projection embedded on a StoredMessage -- the
    same non-canonical-copy role ArtifactReference already has (ADR SS6).
    For an `external` entry this points at the created Pending External
    Operation's id rather than at an execution result, since none exists
    yet at declaration time.
    """

    index: int
    tool_id: str
    action: str
    boundary: Literal["internal", "external"] | None = None
    status: Literal["executed", "pending_approval", "rejected", "not_reached"]
    detail: str | None = None
    result: ToolExecutionResult | None = None
    pending_operation_id: str | None = None
    # Agent Tool Continuation Lifecycle
    # (docs/decisions/agent-tool-continuation-lifecycle-adr.md SS5.15.1
    # item 3b): true when this result-bearing tool executed and its result
    # was persisted/shown, but the run's provider does not yet support
    # in-run tool-result continuation, so the agent did NOT reason over it
    # in this run. The product surface renders this distinction explicitly.
    # Default false for every historical row and every fed-back result.
    result_not_fed_back: bool = False


class PreparedExternalOperationSpec(BaseModel):
    """PEO Enforcement Foundation (docs/decisions/
    peo-enforcement-foundation-adr.md SS5.4a): a fully-validated,
    fully-resolved external Pending External Operation that is *not yet a
    row*. `process_tool_invocation_batch()` builds one of these per
    surviving `external` batch entry -- schema validation, artifact/target
    revalidation, and destination resolution all still happen there,
    exactly as before -- and returns it. The row INSERT then happens only
    inside `ChatStore.publish_approval_boundary()`'s single transaction,
    together with the assistant message, the boundary pointer, and the
    `running -> waiting_for_human_approval` transition. `operation_id` is
    pre-allocated here so the assistant message's ToolInvocationReference
    can carry it before the row exists.
    """

    operation_id: str
    project_id: str
    workspace_id: str
    chat_id: str
    message_id: str
    local_seq: int
    run_id: str
    agent_id: str
    tool_id: str
    action: str
    params: dict[str, object] = Field(default_factory=dict)
    artifact_id: str | None = None
    resolved_destination: str
    # Server Connections / Target Registry Phase 2 ADR §5.20.6/§5.20.14:
    # generic, tolerant durable field -- any JSON value or NULL. Only the
    # single `environment_ops/execute` prepare hook ever populates it (with
    # None or an exact valid v1 object); the strict v1 schema (§5.20.10) is
    # an action-specific invariant checked at that action's execution
    # boundary, never here. Typed `JsonValue | None`, never `dict | None`.
    approval_binding: JsonValue | None = None


class StoredMessage(BaseModel):
    id: str
    role: str
    content: str
    created_at: str
    attachments: list[AttachmentMetadata] = Field(default_factory=list)
    actionable: bool = False
    artifacts: list[ArtifactReference] = Field(default_factory=list)
    tool_invocations: list[ToolInvocationReference] = Field(default_factory=list)


class ChatMessagesResponse(BaseModel):
    messages: list[StoredMessage] = Field(default_factory=list)


class AgentProviderReadinessInfo(BaseModel):
    state: str
    label: str
    description: str


class AgentProviderAuthInfo(BaseModel):
    required: bool
    configured: bool
    authenticated: bool
    state: str


class AgentProviderRuntimeInfo(BaseModel):
    type: str
    connected: bool
    execution_supported: bool
    terminal_supported: bool
    runtime_available: bool = False


class AgentProviderSurfacesInfo(BaseModel):
    selectable_chat: bool
    selectable_terminal: bool


class AgentProviderInfo(BaseModel):
    id: str
    name: str
    auth_required: bool
    configured: bool
    authenticated: bool
    runtime_type: str
    execution_supported: bool
    terminal_supported: bool
    supported_models: list[str] = Field(default_factory=list)
    endpoint: str | None = None
    notes: str = ""
    auth_method: str = "cli_login"
    install_instructions: list[str] = Field(default_factory=list)
    auth_instructions: list[str] = Field(default_factory=list)
    runtime_available: bool = False
    readiness: AgentProviderReadinessInfo
    auth: AgentProviderAuthInfo
    runtime: AgentProviderRuntimeInfo
    surfaces: AgentProviderSurfacesInfo


class AgentInfo(BaseModel):
    id: str
    name: str
    status: str
    installed: bool
    authenticated: bool
    auth_type: str
    default_model: str
    is_default: bool
    last_check: str | None = None
    discovery_supported: bool = False
    selectable: bool = False
    runtime_available: bool = False
    providers: list[AgentProviderInfo] = Field(default_factory=list)


class AgentListResponse(BaseModel):
    agents: list[AgentInfo] = Field(default_factory=list)


# Managed Chat Agent Model + Reasoning Selection ADR
# (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
# section 14, section 34): the canonical, backend-owned Model Catalog
# contract -- identical shape for Browser UI and future MCP.
class ModelCatalogEntryResponse(BaseModel):
    model_id: str
    display_name: str
    selectable: bool
    supported_reasoning_effort_values: list[str] = Field(default_factory=list)
    default_reasoning_effort: str | None = None
    availability_status: Literal["available", "unavailable", "deprecated", "unknown"]
    discovery_source: Literal[
        "runtime_native",
        "authenticated_provider_account",
        "provider_managed_refreshable_metadata",
        "unknown",
    ]
    # section 14/16 item 8: true only while served from a prior successful
    # refresh because the provider's most recent refresh attempt failed.
    last_known_good: bool = False


class ProviderModelCatalogResponse(BaseModel):
    provider_id: str
    models: list[ModelCatalogEntryResponse] = Field(default_factory=list)
    refreshed_at: str | None = None
    last_refresh_attempted_at: str | None = None
    last_refresh_succeeded_at: str | None = None
    last_refresh_error: str | None = None


class ChatContextResetResponse(BaseModel):
    """Execution Continuity Foundation Amendment 1 SS15: returned by the
    Reset Context endpoint -- the Chat's new context epoch and the id of the
    visible reset marker message."""

    native_context_epoch: int
    message_id: str


class ChatModelSelectionResponse(BaseModel):
    """Returned by both the mutation endpoint and embedded nowhere else --
    the Chat's own selected_model/selected_reasoning_effort are already
    part of ChatSummary. `reset_effort` is true only when section 24's
    automatic clear/incompatible-effort-reset rule fired for this exact
    mutation -- surfaced honestly so the caller never has to infer it.
    """

    selected_model: str | None = None
    selected_reasoning_effort: str | None = None
    reset_effort: bool = False


class ChatModelSelectionUpdateRequest(BaseModel):
    """Managed Chat Agent Model + Reasoning Selection ADR section 9.1.A,
    section 24: a PARTIAL update -- `selected_model`/`selected_reasoning_effort`
    are each independently "touched or not", never inferred from mere
    presence of a JSON key with value `null` versus complete absence.
    main.py distinguishes the two using `model_fields_set` (the caller's
    handler reads `request.model_fields_set`, never these attributes'
    plain `None`-ness alone) -- omitting a field entirely means "leave it
    exactly as it is"; sending `null` explicitly means "set it to
    Provider Default / no explicit effort".
    """

    selected_model: str | None = None
    selected_reasoning_effort: str | None = None


class ToolInfo(BaseModel):
    id: str
    name: str
    category: str
    description: str
    capabilities: list[str] = Field(default_factory=list)
    risk: Literal["read", "write"]
    status: Literal["available", "not_configured", "not_implemented"]
    boundary: Literal["internal", "external"]
    auth_method: str
    install_instructions: list[str] = Field(default_factory=list)
    auth_instructions: list[str] = Field(default_factory=list)
    notes: str = ""


class ToolListResponse(BaseModel):
    tools: list[ToolInfo] = Field(default_factory=list)


class GitToolActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    workspace_id: str
    action: Literal["status", "log"]


class GitExecutionHistoryRecord(BaseModel):
    execution_id: str
    tool_id: Literal["git"] = "git"
    action: Literal["status", "log"]
    project_id: str
    workspace_id: str
    status: Literal["ok", "error", "timeout"]
    started_at: str
    finished_at: str
    duration_ms: int
    exit_code: int | None
    output_truncated: bool


class GitExecutionHistoryListResponse(BaseModel):
    executions: list[GitExecutionHistoryRecord] = Field(default_factory=list)


class DockerToolActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["containers", "images"]


class PostgresToolActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["overview", "tables"]


class PostgresExecutionHistoryRecord(BaseModel):
    execution_id: str
    tool_id: Literal["postgres"] = "postgres"
    action: Literal["overview", "tables"]
    status: Literal["ok", "error", "timeout"]
    started_at: str
    finished_at: str
    duration_ms: int
    output_truncated: bool
    error_category: Literal["timeout", "unavailable"] | None


class PostgresExecutionHistoryListResponse(BaseModel):
    executions: list[PostgresExecutionHistoryRecord] = Field(default_factory=list)


class WordPressToolActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["site_info", "list_posts"]


class WordPressExecutionHistoryRecord(BaseModel):
    execution_id: str
    tool_id: Literal["wordpress"] = "wordpress"
    action: Literal["site_info", "list_posts"]
    status: Literal["ok", "error", "timeout"]
    started_at: str
    finished_at: str
    duration_ms: int
    output_truncated: bool
    error_category: Literal["configuration", "timeout", "tls", "unavailable"] | None


class WordPressExecutionHistoryListResponse(BaseModel):
    executions: list[WordPressExecutionHistoryRecord] = Field(default_factory=list)


class WordPressReadinessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WordPressReadinessResult(BaseModel):
    state: Literal["configured", "reachable", "authenticated", "authorized", "ready"]
    status: Literal[
        "not_configured",
        "unreachable",
        "authentication_failed",
        "operation_unavailable",
        "timeout",
        "tls_failed",
        "ready",
    ]
    message: str


class TelegramBotActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["bot_info", "webhook_info"]


class TelegramBotReadinessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TelegramBotReadinessResult(BaseModel):
    state: Literal["configured", "authenticated", "ready"]
    status: Literal["not_configured", "authentication_failed", "unreachable", "timeout", "tls_failed", "ready"]
    message: str


# Telegram MTProto Tool Execution Phase 1 (docs/decisions/
# telegram-mtproto-tool-execution-phase1-adr.md SS5.5): the closed, linear
# lifecycle -- a computed View/UI-only State (SS5.5/SS6), never a durable
# entity. Deliberately its own Literal, not a reuse/widening of
# TelegramBotReadinessResult's state/status pair, since this lifecycle is
# qualitatively wider (interactive multi-step login vs. one static token).
TelegramMtprotoState = Literal[
    "not_configured",
    "authentication_required",
    "code_required",
    "password_required",
    "authenticated",
    "ready",
]


class TelegramMtprotoIdentity(BaseModel):
    """ADR SS5.7's fixed allowlist -- Telegram user id, username (if any),
    first/last display name. Never api_id/api_hash/code/password/raw
    session data; only ever populated when state == "ready".
    """

    telegram_user_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None


class TelegramMtprotoStatusResult(BaseModel):
    """ADR SS5.7's bounded self-identity/readiness result -- the only
    response shape returned by every telegram_mtproto endpoint (status and
    every login step), so a client never has to distinguish a "status"
    payload from a "login step" payload.
    """

    state: TelegramMtprotoState
    identity: TelegramMtprotoIdentity | None = None
    message: str


class TelegramMtprotoStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TelegramMtprotoPhoneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: str


class TelegramMtprotoCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str


class TelegramMtprotoPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str


class TelegramMtprotoCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Telegram MTProto Outbound Delivery Phase 1 (docs/decisions/
# telegram-mtproto-outbound-delivery-phase1-adr.md SS5.3): the bounded,
# three-state `lookup_recipient` result shape. Not a durable entity and not
# an HTTP response model (no new endpoint exposes it directly) -- it is
# serialized into a Tool Invocation's own ToolExecutionResult.stdout, the
# same bounded-JSON path _bot_info_payload already uses. Kept here, next to
# TelegramMtprotoIdentity/TelegramMtprotoStatusResult, for the same reason
# those live here: one Telegram MTProto result-shape family.
TelegramMtprotoLookupRecipientStatus = Literal["found_unique", "ambiguous", "not_found"]


class TelegramMtprotoRecipientCandidate(BaseModel):
    """SS5.3's fixed allowlist -- never access_hash/phone/raw Telethon User
    object, never any other internal peer field."""

    telegram_user_id: int
    display_name: str
    username: str | None = None


class TelegramMtprotoLookupRecipientResult(BaseModel):
    """`candidates` is empty for `not_found`, and for `ambiguous` when the
    match count exceeds the bounded limit -- the exact count is never
    disclosed in that case (SS5.3)."""

    status: TelegramMtprotoLookupRecipientStatus
    candidates: list[TelegramMtprotoRecipientCandidate] = Field(default_factory=list)


# Agent Tool Invocation Foundation (docs/decisions/
# agent-tool-invocation-foundation-adr.md SS5.8): the closed, linear,
# non-branching Pending External Operation state machine.
PendingExternalOperationState = Literal[
    "prepared",
    "approved",
    "executing",
    "executed_ok",
    "executed_error",
    "executed_timeout",
    "rejected",
    # PEO Enforcement Foundation (docs/decisions/
    # peo-enforcement-foundation-adr.md SS5.3, SS5.7, SS20 item 11):
    # additive terminal state, reachable only as `prepared -> cancelled` /
    # `approved -> cancelled`, written only by the operator Cancel
    # transaction on a `waiting_for_human_approval` run. Never from
    # `executing`.
    "cancelled",
]


# Telegram MTProto Outbound Delivery Phase 1 (docs/decisions/
# telegram-mtproto-outbound-delivery-phase1-adr.md SS5.7/SS5.8.1, Revision
# 1, closes Finding 2): the closed set of `failure_reason` values, now
# named as a public, reusable type instead of an inline Literal on
# PendingExternalOperationRecord alone -- the same set is also the closed
# validation target for ToolInvocationExecutionOutcome.failure_reason
# (tool_invocation_registry.py), so there is exactly one point of truth for
# which values are legal, never two independently maintained Literals.
# "target_unavailable" (Environment Operation Pilot Foundation Phase 1,
# docs/decisions/environment-operation-pilot-foundation-phase1-adr.md
# SS5.2): the same execution-time revalidation concept as
# "artifact_unavailable", applied to environment_ops/execute's bound
# Target instead of a bound Artifact.
# "approval_context_changed" (Server Connections / Target Registry Phase 2,
# docs/decisions/server-connections-target-registry-phase2-adr.md §5.20.12):
# additive value in the same closed set (precedent: "governance_context_changed"
# in peo-enforcement-foundation-adr.md). Used only by
# `environment_ops/execute` when its stored approval_binding is missing,
# malformed, an unsupported version, or a valid binding that no longer
# matches the current Target -- fail-closed before any SSH effect.
PendingExternalOperationFailureReason = Literal[
    "artifact_unavailable", "recipient_unavailable", "target_unavailable", "approval_context_changed"
]


class PendingExternalOperationRecord(BaseModel):
    """SS5.8's immutable binding plus lifecycle/audit fields. Every field
    below except `state`/`decision`/`decided_at`/`executed_at`/`result`/
    `failure_reason` is fixed at creation time and never mutated by any
    actor, including the agent -- there is no update path for tool_id,
    action, params, artifact_id, or resolved_destination.
    """

    id: str
    project_id: str
    workspace_id: str
    chat_id: str
    message_id: str
    run_id: str
    agent_id: str
    tool_id: str
    action: str
    params: dict[str, JsonValue] = Field(default_factory=dict)
    artifact_id: str | None = None
    resolved_destination: str
    state: PendingExternalOperationState
    created_at: str
    decision: Literal["approved", "rejected"] | None = None
    decided_at: str | None = None
    executed_at: str | None = None
    result: ToolExecutionResult | None = None
    # Distinguishes "bound Artifact no longer available at execution time"/
    # "recipient no longer a current private Telegram contact at execution
    # time" (SS5.8 execution-time revalidation) from an ordinary Tool
    # Execution failure already visible via `result.status`/`result.stderr`.
    failure_reason: PendingExternalOperationFailureReason | None = None
    # Server Connections / Target Registry Phase 2 ADR §5.20.14: tolerant
    # generic durable field. `_record_from_row` assigns the jsonb driver's
    # value as-is; a corrupt/legacy value must still load so that
    # list/get/approve keep working and `environment_ops/execute` can turn
    # it into `approval_context_changed` rather than a generic parse error.
    approval_binding: JsonValue | None = None


class PendingExternalOperationListResponse(BaseModel):
    operations: list[PendingExternalOperationRecord] = Field(default_factory=list)


class AgentDiscoveryResponse(BaseModel):
    agent_id: str
    status: str
    installed: bool
    discovery_supported: bool
    executable: str | None = None
    version: str | None = None
    checked_at: str
    message: str
    error: str | None = None


class TerminalAuthCapability(BaseModel):
    required: bool
    state: str


class TerminalCapability(BaseModel):
    supported: bool
    start_supported: bool = False
    websocket_supported: bool = False
    pty_supported: bool = False
    session_supported: bool = False


class TerminalProviderCapability(BaseModel):
    agent_id: str
    provider_id: str
    runtime_type: str
    configured: bool
    auth: TerminalAuthCapability
    terminal: TerminalCapability
    reason: str


class TerminalCapabilitiesResponse(BaseModel):
    providers: list[TerminalProviderCapability] = Field(default_factory=list)


class TerminalSessionCreateRequest(BaseModel):
    project_id: str
    workspace_id: str
    agent_id: str
    provider_id: str


class TerminalSessionStartAcknowledgement(BaseModel):
    acknowledged: bool = False
    notice: str | None = None


class TerminalSessionStartRequest(BaseModel):
    acknowledgement: TerminalSessionStartAcknowledgement | None = None


class TerminalSession(BaseModel):
    session_id: str
    project_id: str
    workspace_id: str
    agent_id: str
    provider_id: str
    status: str
    created_at: str
    updated_at: str


class TerminalSessionResponse(TerminalSession):
    pass


class TerminalSessionListResponse(BaseModel):
    sessions: list[TerminalSession] = Field(default_factory=list)


class TerminalExecutionHistoryRecord(BaseModel):
    execution_id: str
    session_id: str
    project_id: str
    workspace_id: str
    agent_id: str
    provider_id: str
    started_at: str
    completed_at: str
    duration_ms: int
    completion_reason: str
    exit_code: int | None = None
    peak_rss_bytes: int | None = None
    peak_cpu_core_basis_points: int | None = None
    cpu_capacity_basis_points: int | None = None
    triggered_metric: str | None = None
    triggered_value: int | None = None
    configured_threshold: int | None = None
    sigterm_sent: bool | None = None
    group_was_absent: bool | None = None
    sigkill_attempted: bool | None = None
    final_group_alive: bool | None = None
    cleanup_confirmed: bool | None = None
    termination_error_category: str | None = None


class TerminalExecutionHistoryListResponse(BaseModel):
    executions: list[TerminalExecutionHistoryRecord] = Field(default_factory=list)


class AgentInteractionSessionHistoryRecord(BaseModel):
    """Execution History Foundation Phase 1F: one final lifecycle snapshot
    per completed Codex Agent Interaction Session -- see
    docs/decisions/execution-history-foundation-phase1f-agent-interaction-session-adr.md
    SS4.2.
    """

    execution_id: str
    session_id: str
    project_id: str
    workspace_id: str
    agent_id: str
    status: Literal["completed", "failed", "cancelled"]
    stop_reason: str | None = None
    error: str | None = None
    started_at: str
    completed_at: str
    duration_ms: int


class AgentInteractionSessionHistoryListResponse(BaseModel):
    executions: list[AgentInteractionSessionHistoryRecord] = Field(default_factory=list)


class AgentInteractionDecisionHistoryRecord(BaseModel):
    """Execution History Foundation Phase 1F: one durable row per resolved
    Agent Interaction approval decision, written independently of session
    finalization -- see
    docs/decisions/execution-history-foundation-phase1f-agent-interaction-session-adr.md
    SS4.2/SS4.6.
    """

    decision_id: str
    session_id: str
    request_id: str
    project_id: str
    workspace_id: str
    agent_id: str
    command: str | None = None
    cwd: str | None = None
    reason: str | None = None
    decision: Literal["allowed_once", "allowed_for_session", "rejected"]
    decided_at: str


class AgentInteractionDecisionHistoryListResponse(BaseModel):
    decisions: list[AgentInteractionDecisionHistoryRecord] = Field(default_factory=list)


WORKSPACE_UPDATE_PROPOSAL_IDENTIFIER_MAX_LENGTH = 255
WORKSPACE_UPDATE_PROPOSAL_REASON_MAX_LENGTH = 4_000
WORKSPACE_UPDATE_PROPOSAL_VALUE_MAX_BYTES = 16_384
WORKSPACE_UPDATE_PROPOSAL_VALUE_STRING_MAX_LENGTH = 8_000


class WorkspaceUpdateProposalDecisionRequest(BaseModel):
    """A human's decision (approved or rejected) about a Workspace Update
    Proposal. See
    docs/decisions/workspace-update-proposal-decision-episode-completion-phase1-adr.md.

    Identity and ownership are resolved again by the endpoint. In
    particular, agent_id is intentionally absent: the persisted Chat is
    authoritative for source-agent attribution.

    `decision` defaults to "approved" when omitted, so every caller shape
    this endpoint accepted before Decision Episode Completion Phase 1
    remains valid without modification (ADR SS7.1/SS9).
    """

    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=WORKSPACE_UPDATE_PROPOSAL_IDENTIFIER_MAX_LENGTH)
    workspace_id: str = Field(min_length=1, max_length=WORKSPACE_UPDATE_PROPOSAL_IDENTIFIER_MAX_LENGTH)
    proposal_type: Literal[
        "lifecycle_field_update",
        "milestone_status_update",
        "artifact_milestone_link",
    ]
    target_type: Literal["lifecycle_field", "milestone", "artifact_milestone_link"]
    target_id: str | None = Field(default=None, max_length=WORKSPACE_UPDATE_PROPOSAL_IDENTIFIER_MAX_LENGTH)
    target_field: str | None = Field(default=None, max_length=WORKSPACE_UPDATE_PROPOSAL_IDENTIFIER_MAX_LENGTH)
    artifact_id: str | None = Field(default=None, max_length=WORKSPACE_UPDATE_PROPOSAL_IDENTIFIER_MAX_LENGTH)
    previous_value: JsonValue | None = None
    applied_value: JsonValue
    reason: str = Field(default="", max_length=WORKSPACE_UPDATE_PROPOSAL_REASON_MAX_LENGTH)
    chat_id: UUID
    message_id: UUID
    decision: Literal["approved", "rejected"] = "approved"

    @field_validator("target_id", "target_field", "artifact_id")
    @classmethod
    def _optional_identifiers_are_not_empty(cls, value: str | None) -> str | None:
        if value is not None and not value:
            raise ValueError("Optional identifiers must be null or non-empty.")
        return value

    @field_validator("previous_value", "applied_value")
    @classmethod
    def _historical_values_are_bounded(cls, value: JsonValue) -> JsonValue:
        _validate_workspace_update_proposal_json_value(value)
        return value

    @model_validator(mode="after")
    def _proposal_target_shape_is_supported(self) -> "WorkspaceUpdateProposalDecisionRequest":
        # Target/identity shape describes what was *proposed* and holds
        # regardless of decision (ADR SS8.2) -- unchanged from before this
        # ADR for every proposal_type.
        if self.proposal_type == "lifecycle_field_update":
            if (
                self.target_type != "lifecycle_field"
                or self.target_id is not None
                or self.target_field != "architecture_notes"
                or self.artifact_id is not None
            ):
                raise ValueError("Invalid lifecycle_field_update target context.")
        elif self.proposal_type == "milestone_status_update":
            if (
                self.target_type != "milestone"
                or self.target_id is None
                or self.target_field is not None
                or self.artifact_id is not None
            ):
                raise ValueError("Invalid milestone_status_update target context.")
        else:
            if (
                self.target_type != "artifact_milestone_link"
                or self.target_field is not None
                or self.artifact_id is None
            ):
                raise ValueError("Invalid artifact_milestone_link target context.")

        if self.decision == "rejected":
            # A rejected proposal applied nothing, unconditionally, for
            # every proposal_type (ADR SS8.2/SS10) -- never inferred from
            # applied_value being null, always explicit via `decision`.
            if self.applied_value is not None:
                raise ValueError("A rejected decision requires a null applied_value.")
            return self

        # decision == "approved": every existing rule is unchanged, verbatim.
        if self.proposal_type in ("lifecycle_field_update", "milestone_status_update"):
            if self.applied_value is None:
                raise ValueError(f"Invalid {self.proposal_type} target context.")
            return self

        # artifact_milestone_link, approved.
        if self.target_id is None and self.applied_value is not None:
            raise ValueError("Artifact unlink requires a null applied_value.")
        if self.target_id is not None and self.applied_value != self.target_id:
            raise ValueError("Artifact link applied_value must match target_id.")
        return self


class WorkspaceUpdateProposalDecisionRecord(BaseModel):
    record_kind: Literal["workspace_update_proposal_decision"] = "workspace_update_proposal_decision"
    decision_id: str
    project_id: str
    workspace_id: str
    proposal_type: Literal[
        "lifecycle_field_update",
        "milestone_status_update",
        "artifact_milestone_link",
    ]
    target_type: Literal["lifecycle_field", "milestone", "artifact_milestone_link"]
    target_id: str | None = None
    target_field: str | None = None
    artifact_id: str | None = None
    previous_value: JsonValue | None = None
    applied_value: JsonValue
    reason: str
    chat_id: str
    message_id: str
    agent_id: str
    decided_at: str
    decision: Literal["approved", "rejected"]


class WorkspaceUpdateProposalDecisionListResponse(BaseModel):
    decisions: list[WorkspaceUpdateProposalDecisionRecord] = Field(default_factory=list)


def _validate_workspace_update_proposal_json_value(value: JsonValue) -> None:
    def validate_strings(item: JsonValue) -> None:
        if isinstance(item, str):
            if len(item) > WORKSPACE_UPDATE_PROPOSAL_VALUE_STRING_MAX_LENGTH:
                raise ValueError(
                    "Historical value strings must not exceed "
                    f"{WORKSPACE_UPDATE_PROPOSAL_VALUE_STRING_MAX_LENGTH} characters."
                )
            return
        if isinstance(item, list):
            for child in item:
                validate_strings(child)
            return
        if isinstance(item, dict):
            for key, child in item.items():
                if len(key) > WORKSPACE_UPDATE_PROPOSAL_IDENTIFIER_MAX_LENGTH:
                    raise ValueError(
                        "Historical value object keys must not exceed "
                        f"{WORKSPACE_UPDATE_PROPOSAL_IDENTIFIER_MAX_LENGTH} characters."
                    )
                validate_strings(child)

    validate_strings(value)
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > WORKSPACE_UPDATE_PROPOSAL_VALUE_MAX_BYTES:
        raise ValueError(
            f"Historical values must not exceed {WORKSPACE_UPDATE_PROPOSAL_VALUE_MAX_BYTES} JSON bytes."
        )


class WorkspaceSnapshotResponse(BaseModel):
    """Computed, read-only Workspace Context Snapshot.

    This is a view over existing Workspace-owned state. It deliberately has
    no path fields, no file bytes, no chat/messages, no event history, no
    deployment/target metadata, and no credential-bearing fields.
    """

    generated_at: str
    project_id: str
    workspace_id: str
    project_name: str
    workspace_name: str
    lifecycle: ProjectLifecycle
    memory_document_count: int
    memory_documents: list[WorkspaceMemoryDocument] = Field(default_factory=list)
    artifact_count: int
    artifacts: list[ArtifactReference] = Field(default_factory=list)
    active_runtime_sessions: list[TerminalSession] = Field(default_factory=list)


class OrchestratorRecommendationRequest(BaseModel):
    """User-invoked Orchestrator Foundation Phase 1 (docs/decisions/
    user-invoked-orchestrator-foundation-phase1-adr.md SS4.3): `selected_agent`
    is optional and falls back server-side to get_default_agent_id(), the
    same shape CreateChatRequest already uses -- never trusted beyond
    resolving which registered agent runs the recommendation.
    """

    project_id: str
    workspace_id: str
    selected_agent: str | None = None


class OrchestratorRecommendationResponse(BaseModel):
    """Read-only, never persisted (ADR SS4.4/SS4.7): a fresh request always
    regenerates this rather than reading back a stored value. `status`
    mirrors the same three-way technical classification Chat Execution
    already uses (ok / timeout / a structured executor failure), never a
    project-meaning Outcome -- this endpoint is not a Chat Run and does
    not participate in the Chat Run Outcome contract.
    """

    status: Literal["ok", "agent_error", "timeout"]
    recommendation: str | None = None
    error: str | None = None
    agent_id: str


# The shared Timeline sources/types. The private edition appends the Managed-Machine Device Operation History
# source and its activity type (`managed_machine_models.TIMELINE_*`, ADR Managed-Machine Governance SS5.33.7;
# the timeline stays projection-on-read -- `device_operation_history` is the single retained copy). They are
# part of the contract only where that module is present (operator decision O-1).
WorkspaceActivitySourceType = Literal[
    (
        "chat",
        "terminal_execution",
        "git_execution",
        "artifact",
        "memory_document",
    )
    + _PRIVATE_TIMELINE_SOURCE_TYPES
]

WorkspaceActivityType = Literal[
    (
        "chat_created",
        "terminal_execution_completed",
        "git_execution_completed",
        "artifact_created",
        "memory_document_created",
    )
    + _PRIVATE_TIMELINE_ACTIVITY_TYPES
]

WorkspaceActivitySourceErrorCategory = Literal[
    "storage_unavailable",
    "invalid_source_data",
    "unexpected_source_error",
]


class WorkspaceActivitySourceError(BaseModel):
    """One source that failed to contribute to a Workspace Activity Timeline
    response (workspace_activity_timeline.py). Bounded and non-sensitive by
    construction: never a raw exception message, stack trace, credential,
    or connection string -- see
    docs/decisions/workspace-activity-timeline-foundation-phase1-adr.md §9.
    """

    source_type: WorkspaceActivitySourceType
    category: WorkspaceActivitySourceErrorCategory


class WorkspaceActivityItem(BaseModel):
    """One entry in the Workspace Activity Timeline
    (workspace_activity_timeline.py).

    A transient presentation DTO only -- see the ADR §4. Not an Execution
    entity, not a Supporting Entity, not an EventBus event, not a
    persisted record. The underlying source record (Chat, Terminal/Git
    Execution History, Artifact, Workspace Memory Document) remains the
    actual owning entity; this is a bounded, read-only projection of it.
    metadata is always a small, explicitly mapped, source-specific bounded
    dict -- never a raw payload, never file/message contents.
    """

    activity_id: str
    activity_type: WorkspaceActivityType
    occurred_at: str
    source_type: WorkspaceActivitySourceType
    source_id: str
    project_id: str
    workspace_id: str
    title: str
    summary: str
    metadata: dict[str, str | int | None] = Field(default_factory=dict)


class WorkspaceActivityTimelineResponse(BaseModel):
    """Computed, read-only Workspace Activity Timeline.

    Rebuilt from scratch on every request from five existing
    Workspace-scoped stores (see the ADR §5). Owns no persistent data, no
    cache, no materialized view, and duplicates no authoritative record.
    Non-authoritative and advisory only -- see the ADR §3.
    """

    project_id: str
    workspace_id: str
    generated_at: str
    entries: list[WorkspaceActivityItem] = Field(default_factory=list)
    source_errors: list[WorkspaceActivitySourceError] = Field(default_factory=list)


WorkspaceContextSourceType = Literal[
    "memory_documents",
    "artifacts",
    "chat_runs",
    "agent_interaction_sessions",
    "workspace_update_proposal_decisions",
    "pending_external_operations",
]


class WorkspaceContextSourceError(BaseModel):
    """One of `GET /api/workspace-context`'s six independently-isolated
    sources that failed to contribute (workspace_context.py). Not a reuse
    of `WorkspaceActivitySourceError` itself (a different, five-source
    `source_type` domain) -- but `category` below does reuse, unmodified,
    that same model's `WorkspaceActivitySourceErrorCategory` and its
    classification rule (docs/decisions/
    craftcore-mcp-integration-phase7-canonical-project-context-tool-adr.md
    SS5.3). `lifecycle`/Project-Workspace resolution is never a member of
    `source` here -- it is this endpoint's mandatory `404` precondition,
    not one of the six partial sources (SS5.1).
    """

    source: WorkspaceContextSourceType
    category: WorkspaceActivitySourceErrorCategory


class PendingExternalOperationSummary(BaseModel):
    """Minimal, denormalized pointer to a currently-pending
    `PendingExternalOperationRecord`, embedded in `WorkspaceContextResponse`
    -- mirrors how `ArtifactReference` is already a minimal pointer to
    `ArtifactMetadata` (SS5.3). Deliberately excludes `params` (arbitrary,
    potentially large, opaque tool-call arguments), `message_id`/`run_id`/
    `artifact_id` (correlation detail for a future drill-down capability,
    not for recognizing that something is pending), and `decision`/
    `decided_at`/`executed_at`/`result`/`failure_reason` (always null/
    not-yet-meaningful for a record whose entire reason for appearing here
    is that it has not yet been decided or executed).
    """

    id: str
    chat_id: str
    agent_id: str
    tool_id: str
    action: str
    resolved_destination: str
    state: PendingExternalOperationState
    created_at: str


class WorkspaceContextResponse(BaseModel):
    """Computed, read-only Canonical Workspace Context (Phase 7): the
    bounded, structured equivalent of `build_workspace_context_text()`'s
    own prose, plus one additional source (Pending External Operations) not
    present in that prose. Reuses the same underlying data-gathering step
    that function already used -- see workspace_context.py and
    orchestrator_recommendation.py's `gather_workspace_context_sources()`.
    Deliberately has no chat/message content, no memory document content,
    no Artifact bytes, and no Pending External Operation `params` or
    decision/execution-audit fields.
    """

    generated_at: str
    project_id: str
    workspace_id: str
    project_name: str
    workspace_name: str
    lifecycle: ProjectLifecycle
    memory_document_count: int
    recent_artifacts: list[ArtifactMetadata] = Field(default_factory=list)
    recent_chat_runs: list[ChatRunHistoryRecord] = Field(default_factory=list)
    recent_agent_interaction_sessions: list[AgentInteractionSessionHistoryRecord] = Field(default_factory=list)
    recent_workspace_update_proposal_decisions: list[WorkspaceUpdateProposalDecisionRecord] = Field(
        default_factory=list
    )
    pending_external_operations: list[PendingExternalOperationSummary] = Field(default_factory=list)
    source_errors: list[WorkspaceContextSourceError] = Field(default_factory=list)


class TerminalSessionEvent(BaseModel):
    event_id: str
    session_id: str
    event_type: str
    occurred_at: str


class DiagnosticsEvent(BaseModel):
    """A single, subject-agnostic diagnostics/event-bus record.

    Diagnostics Foundation Phase 1: this is the generic shape future phases
    will use to unify TerminalSessionEvent, chat-run lifecycle logging, and
    the frontend Diagnostics module — not a replacement for any of them yet.
    subject_type/subject_id identify what the event is about (e.g. a
    Runtime session, a chat run, an agent), independent of any one
    subsystem. event_type stays a free-form string, not an enum, so future
    producers can add new event types additively.
    """

    event_id: str
    subject_type: str
    subject_id: str
    event_type: str
    occurred_at: str
    payload: dict[str, object] | None = None


class DiagnosticsEventListResponse(BaseModel):
    """Diagnostics Foundation Phase 3: the GET /api/events response shape."""

    events: list[DiagnosticsEvent] = Field(default_factory=list)


class CodexPromptRequest(BaseModel):
    project_id: str
    workspace_id: str
    prompt: str
    attachments: list[str] = Field(default_factory=list)


class PlatformSelection(BaseModel):
    """CraftCore MCP Integration Phase 9 (docs/decisions/craftcore-mcp-
    integration-phase9-platform-selection-snapshot-adr.md SS5.1/SS6): the
    server-resolved projection of the already-existing frontend Project/
    Workspace selection (`selectedProjectId`/`selectedWorkspaceId`,
    main.tsx) -- a Supporting Entity, not a second selector. `updated_at`
    (ISO 8601) is diagnostic only; it never participates in conflict
    resolution (SS5.6: last-write-wins).
    """

    project_id: str
    workspace_id: str
    updated_at: str


class PlatformSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    workspace_id: str


class LiveSystemRamMetrics(BaseModel):
    """docs/decisions/runtime-sessions-concurrency-and-live-system-panel-
    foundation-phase1-adr.md SS11-SS12: CraftCore usage is the summed
    cgroup v2 `memory.current` of the four components named in SS12; host
    figures are `/proc/meminfo` MemTotal/MemAvailable. Stateless, computed
    at request time, never persisted.
    """

    craftcore_used_bytes: int
    host_used_bytes: int
    host_total_bytes: int


class LiveSystemCpuMetrics(BaseModel):
    """Same ADR, SS11-SS12: CraftCore usage is a short in-request delta of
    cgroup v2 `cpu.stat` `usage_usec` across the same four components,
    normalized to a percentage of total host CPU capacity; host usage is
    the equivalent delta over `/proc/stat`. Stateless; no history is kept.
    """

    craftcore_usage_percent: float
    host_usage_percent: float


class LiveSystemDiskMetrics(BaseModel):
    """Same ADR, SS11: host used/total capacity via `shutil.disk_usage`."""

    host_used_bytes: int
    host_total_bytes: int


class LiveSystemMetricsResponse(BaseModel):
    """Same ADR, SS11: the Live System panel's read-only metrics contract.
    `craftcore_components_unavailable` lists the SS12 component names (of
    up to 4) whose cgroup figures could not be read this request -- the
    endpoint degrades safely per-component rather than failing entirely.
    """

    generated_at: str
    ram: LiveSystemRamMetrics
    cpu: LiveSystemCpuMetrics
    disk: LiveSystemDiskMetrics
    craftcore_components_unavailable: list[str] = Field(default_factory=list)