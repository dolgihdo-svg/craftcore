"""Tool Invocation batch processing and Pending External Operation execution.

docs/decisions/agent-tool-invocation-foundation-adr.md SS5.4/SS5.8/SS9,
docs/decisions/telegram-outbound-delivery-phase1-adr.md SS5.4:

- `process_tool_invocation_batch()` runs the declared, ordered batch from a
  single Chat Run's reply: `internal` entries execute synchronously via the
  Tool Invocation Registry's backend-owned executor; an `external` entry
  never executes here -- it only materializes a durable, `prepared` Pending
  External Operation and the batch continues. Any entry's failure
  (unregistered tool/action, schema-invalid params, an unresolved
  correlation reference, an `external` entry's destination-resolution
  failure, or an `internal` execution that did not succeed) stops the rest
  of the batch -- every remaining declared entry is recorded as
  `not_reached`, never silently dropped.
- `execute_approved_pending_external_operation()` is the Approve endpoint's
  own execution step: atomically claims `approved -> executing`, revalidates
  the bound Artifact (if any) immediately before calling the exact same
  backend-owned Tool Execution service function, using exactly the PEO's own
  stored `resolved_destination` -- never re-resolved -- and atomically
  finalizes `executing -> executed_ok|executed_error|executed_timeout`.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import get_args
from uuid import UUID, uuid4

from pydantic import ValidationError

from .artifact_store import ArtifactError, ArtifactStore
from .event_bus import EventBus, default_event_bus
from .models import (
    ArtifactProducedBy,
    ArtifactReference,
    PendingExternalOperationFailureReason,
    PendingExternalOperationRecord,
    PreparedExternalOperationSpec,
    ToolExecutionResult,
    ToolInvocationReference,
)
from .pending_external_operation_store import PendingExternalOperationStore, pending_external_operation_store
from .tool_registry import DEVICE_OPS_TOOL_ID, SERVER_OPS_TOOL_ID
from .tool_invocation_declaration import ToolInvocationDeclaration
from .tool_invocation_registry import (
    ToolInvocationActionSpec,
    ToolInvocationContext,
    ToolInvocationRegistry,
    tool_invocation_registry,
)

logger = logging.getLogger("uvicorn.error")

TOOL_INVOCATION_SUBJECT_TYPE = "tool_invocation"

# Public Distribution ADR §5.7.1 seam S-3: the `tool_id`s whose declarations pass through the
# private-edition authority backstop (identifiers only -- see `_MANAGED_MACHINE` at the end).
_MANAGED_MACHINE_TOOL_IDS = frozenset({DEVICE_OPS_TOOL_ID, SERVER_OPS_TOOL_ID})
_MANAGED_MACHINE_UNAVAILABLE = (
    "Managed-machine operations are not available in this edition. Nothing was executed."
)

# Telegram MTProto Outbound Delivery Phase 1 ADR SS5.6: narrow
# generalization from a single fixed field name to a closed two-name
# alternation -- still one pattern, still no free-form field name, still
# only ever resolved against an already-completed earlier entry's own
# generic outcome fields (seq_artifact_ids/seq_recipient_user_ids below).
_CORRELATION_PATTERN = re.compile(r"^\$(\d+)\.(artifact_id|telegram_user_id)$")
_VALID_FAILURE_REASONS = frozenset(get_args(PendingExternalOperationFailureReason))


@dataclass(frozen=True)
class DeviceEvidenceEvent:
    """Agent Tool Continuation Lifecycle
    (docs/decisions/agent-tool-continuation-lifecycle-adr.md SS5.13a.2/
    SS5.13a.3): a result-bearing Device interaction actually occurred for
    this batch entry -> the publication transaction advances
    `chat_runs.device_verification_required_generation` by 1.
    """

    declaration_index: int


@dataclass(frozen=True)
class RecordVerificationEvent:
    """Agent Tool Continuation Lifecycle ADR SS5.13a.3: a
    `device_ops/record_verification` executed and returned `ok` -> the
    publication transaction sets
    `device_verification_satisfied_generation = required_generation` AT
    THIS POINT IN THE ORDERED REPLAY and records `outcome`.
    """

    declaration_index: int
    outcome: str  # "verified" | "failed" | "inconclusive"


# SS5.13a.3: a closed union, built in declaration order by the sequential
# executor and replayed in order in the one publication transaction.
DeviceVerificationEvent = DeviceEvidenceEvent | RecordVerificationEvent


@dataclass(frozen=True)
class ToolInvocationBatchOutcome:
    references: list[ToolInvocationReference]
    artifact_references: list[ArtifactReference]
    # PEO Enforcement Foundation (docs/decisions/
    # peo-enforcement-foundation-adr.md SS5.4a): validated-but-not-yet-a-row
    # external operations. Empty for an ordinary non-PEO turn. When
    # non-empty, the caller MUST publish them atomically together with the
    # assistant message and the `running -> waiting_for_human_approval`
    # transition via ChatStore.publish_approval_boundary() -- this batch
    # pass no longer creates any PEO row itself.
    external_operation_specs: list[PreparedExternalOperationSpec] = field(default_factory=list)
    # Agent Tool Continuation Lifecycle ADR SS5.1: the 1-based declaration
    # indices of the entries in this batch that are RESULT-BEARING and
    # reached execution -- every `internal` entry that executed (any result
    # status), plus every `within_approved_plan` entry that executed
    # inline. A turn with >= 1 of these is NOT a terminating turn: the
    # caller publishes an Immediate Continuation Boundary and resumes.
    result_bearing_executed_indices: list[int] = field(default_factory=list)
    # SS5.13a.3: the ordered device-verification event stream, replayed in
    # order in the publication transaction.
    device_verification_events: list[DeviceVerificationEvent] = field(default_factory=list)
    # SS5.5.3 Ceiling B: the invocation hashes of the entries this batch
    # actually executed, so the continuation loop can grow its
    # process-local repeated-identical multiset.
    executed_invocation_hashes: list[str] = field(default_factory=list)


def invocation_hash(tool_id: str, action: str, params: dict[str, object]) -> str:
    """Agent Tool Continuation Lifecycle ADR SS5.5.3: the deterministic
    per-invocation hash used by Ceiling B (repeated-identical-invocation
    protection). `canonical_json` sorts object keys and emits no
    insignificant whitespace.
    """
    canonical = json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)
    material = f"{tool_id}\x00{action}\x00{canonical}".encode()
    return hashlib.sha256(material).hexdigest()


async def process_tool_invocation_batch(
    declarations: list[ToolInvocationDeclaration],
    *,
    context: ToolInvocationContext,
    artifact_store: ArtifactStore,
    registry: ToolInvocationRegistry = tool_invocation_registry,
    peo_store: PendingExternalOperationStore = pending_external_operation_store,
    event_bus: EventBus = default_event_bus,
    # The Device operation ledger (private edition); `None` -> the managed-machine default.
    operation_store=None,
    # Agent Tool Continuation Lifecycle
    # (docs/decisions/agent-tool-continuation-lifecycle-adr.md SS5.5.7):
    # a forced-final turn rejects EVERY `toolinvocation` entry without
    # exception -- result-bearing, `human_peo`, and
    # `trusted_operator_notification` alike -- and runs no completion
    # epilogue. `producedartifact` is not a `toolinvocation` and is
    # handled by the caller, not here.
    forced_final: bool = False,
    # SS5.5.3 Ceiling B: the continuation loop's process-local multiset of
    # already-executed invocation hashes. A resumed turn's entry whose
    # hash already appears >= 2 times is rejected before execution
    # (`detail = "repeated identical invocation"`), so the 3rd identical
    # execution never happens.
    prior_executed_invocation_hashes: dict[str, int] | None = None,
) -> ToolInvocationBatchOutcome:
    references: list[ToolInvocationReference] = []
    produced_artifact_references: list[ArtifactReference] = []
    external_operation_specs: list[PreparedExternalOperationSpec] = []
    result_bearing_executed_indices: list[int] = []
    device_verification_events: list[DeviceVerificationEvent] = []
    executed_invocation_hashes: list[str] = []
    prior_hashes = prior_executed_invocation_hashes or {}

    if forced_final:
        for declaration in declarations:
            spec = registry.get(declaration.tool_id, declaration.action)
            references.append(
                _rejected(
                    declaration,
                    boundary=spec.boundary if spec is not None else None,
                    detail="forced-final turn: no further tool invocation permitted",
                )
            )
        return ToolInvocationBatchOutcome(references=references, artifact_references=[])

    seq_artifact_ids: dict[int, str] = {}
    # Telegram MTProto Outbound Delivery Phase 1 ADR SS5.6: same-batch
    # correlation for lookup_recipient's own "found_unique" result --
    # mirrors seq_artifact_ids exactly, populated generically from
    # ToolInvocationExecutionOutcome.produced_recipient_user_id
    # (tool_invocation_registry.py), never from Telegram-specific parsing
    # here.
    seq_recipient_user_ids: dict[int, int] = {}
    stopped = False

    # Telegram Bot Completion Notification ADR SS5.5.0 (closes Blocker 2):
    # a read-only pre-batch scan, before ANY entry executes. A single Tool
    # Invocation batch may contain at most one entry whose resolved spec
    # carries approval="trusted_operator_notification". If two or more are
    # declared, the ENTIRE batch fails closed with no entry executed -- no
    # Telegram message is sent, no PEO row is created for any human_peo
    # entry that may also be present, the ChatRun never enters
    # waiting_for_human_approval. This is a fixed structural cap of one for
    # this single action, checked once -- not a rate limiter, throttle, or
    # generic per-tool quota.
    trusted_declaration_count = sum(
        1
        for declaration in declarations
        if _is_trusted_notification_spec(registry.get(declaration.tool_id, declaration.action))
    )
    if trusted_declaration_count >= 2:
        for declaration in declarations:
            spec = registry.get(declaration.tool_id, declaration.action)
            if _is_trusted_notification_spec(spec):
                references.append(
                    _rejected(
                        declaration,
                        boundary=spec.boundary,
                        detail=(
                            "More than one trusted operator-notification action declared in one "
                            "batch; the backend will not choose which is authoritative."
                        ),
                    )
                )
            else:
                references.append(
                    ToolInvocationReference(
                        index=declaration.index,
                        tool_id=declaration.tool_id,
                        action=declaration.action,
                        status="not_reached",
                        detail=(
                            "Skipped: this batch declared more than one trusted "
                            "operator-notification action."
                        ),
                    )
                )
        return ToolInvocationBatchOutcome(
            references=references,
            artifact_references=[],
            external_operation_specs=[],
        )

    for declaration in declarations:
        if stopped:
            references.append(
                ToolInvocationReference(
                    index=declaration.index,
                    tool_id=declaration.tool_id,
                    action=declaration.action,
                    status="not_reached",
                    detail="Skipped: an earlier entry in this batch failed.",
                )
            )
            continue

        spec = registry.get(declaration.tool_id, declaration.action)
        if spec is None:
            references.append(
                _rejected(declaration, boundary=None, detail="Unregistered tool_id/action.")
            )
            stopped = True
            continue

        resolved_params, correlation_error = _resolve_params(declaration.params, seq_artifact_ids, seq_recipient_user_ids)
        if correlation_error is not None:
            references.append(_rejected(declaration, boundary=spec.boundary, detail=correlation_error))
            stopped = True
            continue

        try:
            validated_params = spec.params_model.model_validate(resolved_params)
        except ValidationError:
            references.append(
                _rejected(declaration, boundary=spec.boundary, detail="params did not validate against the registered schema.")
            )
            stopped = True
            continue

        # Agent Tool Continuation Lifecycle ADR SS5.5.3 (Ceiling B): a
        # resumed turn's entry whose invocation hash already appears >= 2
        # times in the loop's executed multiset is rejected BEFORE
        # execution, so the 3rd identical execution never happens.
        entry_hash = invocation_hash(declaration.tool_id, declaration.action, declaration.params)
        if prior_hashes.get(entry_hash, 0) >= 2:
            references.append(
                _rejected(declaration, boundary=spec.boundary, detail="repeated identical invocation")
            )
            stopped = True
            continue

        # Public Distribution ADR §5.7.1 seam S-3: the fail-closed authority backstops of the
        # managed-machine Tools (`device_ops/*` SS5.21a, `server_ops/*` §6.2) are private-edition
        # code (`managed_machine_tool_execution`). They run AFTER schema validation and BEFORE any
        # internal execution, destination resolution or PEO row -- an inadmissible operation never
        # spawns a PEO. Without that module such a declaration cannot have been registered at all;
        # if one somehow reaches here it is REJECTED, never executed.
        if declaration.tool_id in _MANAGED_MACHINE_TOOL_IDS:
            if _MANAGED_MACHINE is None:
                rejection_detail = _MANAGED_MACHINE_UNAVAILABLE
            else:
                rejection_detail = await _MANAGED_MACHINE.backstop_rejection(
                    declaration, resolved_params, validated_params, context
                )
            if rejection_detail is not None:
                references.append(_rejected(declaration, boundary=spec.boundary, detail=rejection_detail))
                stopped = True
                continue
            # Authority context is valid and this action is allowed to proceed -- fall
            # through to the ordinary internal/external handling below.

        if spec.boundary == "internal":
            reference, produced, produced_recipient_user_id = await _execute_internal(
                declaration,
                spec,
                validated_params,
                # Agent Tool Continuation Lifecycle ADR SS5.4.1a: the
                # 1-based declaration index, so a `device_ops` dispatch can
                # persist the immutable source-declaration linkage.
                context=replace(context, declaration_index=declaration.index),
                artifact_store=artifact_store,
                event_bus=event_bus,
            )
            references.append(reference)
            if reference.status == "executed":
                # SS5.1: an executed `internal` entry is result-bearing
                # regardless of its result status.
                result_bearing_executed_indices.append(declaration.index)
                executed_invocation_hashes.append(entry_hash)
                if _MANAGED_MACHINE is not None:
                    event = await _MANAGED_MACHINE.verification_event_for(
                        declaration, reference, context=context, operation_store=operation_store,
                    )
                    if event is not None:
                        device_verification_events.append(event)
            if reference.status != "executed" or (reference.result is not None and reference.result.status != "ok"):
                stopped = True
            if produced is not None:
                seq_artifact_ids[declaration.index] = produced.id
                produced_artifact_references.append(produced)
            if produced_recipient_user_id is not None:
                seq_recipient_user_ids[declaration.index] = produced_recipient_user_id
            continue

        if spec.approval == "within_approved_plan":
            # Managed-Machine Governance and Device Connections ADR SS5.23 / Governed Server
            # Target Execution Foundation §6.4-§6.6: the inline within-approved-plan execution
            # (no PreparedExternalOperationSpec, NO PEO row, no approval boundary, no pause) is
            # private-edition code (`managed_machine_tool_execution`). Schema validation and the
            # backstop above -- which ran the REAL active-approved-plan authorization gate --
            # have already passed. Without that module the policy cannot be registered; if such a
            # spec nevertheless reaches here it is REJECTED, never executed.
            if _MANAGED_MACHINE is None:
                references.append(
                    _rejected(declaration, boundary=spec.boundary, detail=_MANAGED_MACHINE_UNAVAILABLE)
                )
                stopped = True
                continue
            plan_entry = await _MANAGED_MACHINE.process_within_approved_plan_entry(
                declaration,
                spec,
                validated_params,
                context=context,
                event_bus=event_bus,
                operation_store=operation_store,
            )
            references.append(plan_entry.reference)
            if plan_entry.result_bearing:
                result_bearing_executed_indices.append(declaration.index)
                executed_invocation_hashes.append(entry_hash)
            if plan_entry.verification_event is not None:
                device_verification_events.append(plan_entry.verification_event)
            if plan_entry.stop:
                stopped = True
            continue

        # external
        declared_artifact_id = resolved_params.get("artifact_id")
        artifact_id = declared_artifact_id if isinstance(declared_artifact_id, str) else None
        if artifact_id is not None and artifact_store.get_artifact(context.workspace_path, artifact_id) is None:
            references.append(_rejected(declaration, boundary=spec.boundary, detail="Referenced artifact_id does not exist in this Workspace."))
            stopped = True
            continue

        # Environment Operation Pilot Foundation Phase 1 ADR SS5.2: the
        # same generic, tool-agnostic revalidation shape as artifact_id
        # above, applied to a declared target_id -- Workspace ownership is
        # confirmed here early, before any PEO is created.
        #
        # Server Connections / Target Registry Phase 2 ADR §5.20.3.1
        # (integration model A): if the spec defines
        # `prepare_external_operation_from_params`, this generic pre-check
        # does NOT independently resolve the Target -- the prepare hook
        # owns the single Workspace-scoped Target read for the entire PEO
        # preparation path. The guard below is exactly that model A skip.
        #
        # Public Distribution ADR §5.7.1 seam S-3: a declared `target_id` is a Server Target
        # reference -- private-edition (`managed_machine_tool_execution.target_scope_rejection`).
        # No shared Tool declares one (every params model is closed, `extra="forbid"`).
        if spec.prepare_external_operation_from_params is None and _MANAGED_MACHINE is not None:
            target_rejection = await _MANAGED_MACHINE.target_scope_rejection(resolved_params, context)
            if target_rejection is not None:
                references.append(_rejected(declaration, boundary=spec.boundary, detail=target_rejection))
                stopped = True
                continue

        # PEO Enforcement Foundation SS5.4a: `operation_id` is pre-allocated
        # here so the assistant message's ToolInvocationReference can carry
        # it before the row exists. Managed-Machine Governance and Device
        # Connections ADR SS5.28 (Increment 6, Review Fix 1): it is
        # allocated BEFORE destination resolution so a prepare hook that
        # builds an approval binding (device_ops/propose_plan and
        # /revise_plan) can hash the plan's own operation_id -- the plan
        # identity -- into its deterministic SS5.28 fingerprint. Every
        # other prepare hook ignores `context.operation_id`.
        operation_id = str(uuid4())
        resolution_context = replace(context, operation_id=operation_id)

        approval_binding: object | None = None
        try:
            if spec.prepare_external_operation_from_params is not None:
                # ADR §5.20.3.2: one hook call, one Target read, one
                # immutable result carrying BOTH resolved_destination and
                # approval_binding.
                prepared = await spec.prepare_external_operation_from_params(
                    validated_params, resolution_context
                )
                resolved_destination = prepared.resolved_destination
                approval_binding = prepared.approval_binding
            elif spec.resolve_destination_from_params is not None:
                # Telegram MTProto Outbound Delivery Phase 1 ADR SS5.4:
                # the params-driven alternative -- called with the same
                # already-schema-validated validated_params every
                # executor receives, never with raw/unvalidated params.
                resolved_destination = await spec.resolve_destination_from_params(
                    validated_params, resolution_context
                )
            else:
                resolved_destination = spec.resolve_destination()  # type: ignore[misc]  -- guaranteed set for external specs
        except Exception:
            # ADR SS5.4: a destination resolver failure (e.g. an unset
            # operator-managed configuration value, or -- Telegram MTProto
            # Outbound Delivery Phase 1 ADR SS5.6 -- a recipient_user_id
            # that is not a current private Telegram contact) is treated
            # the same as a schema-validation failure -- the entry is
            # rejected, the batch stops, and no PEO is created. Generic,
            # tool-agnostic hardening: any future external Tool whose
            # resolver can fail benefits identically, not Telegram-specific
            # logic.
            references.append(
                _rejected(declaration, boundary=spec.boundary, detail="Destination could not be resolved.")
            )
            stopped = True
            continue

        if spec.approval == "trusted_operator_notification":
            # Run Completion Contract ADR SS14.7/SS30 item 12: there is NO
            # completion-context handling here any more -- the agent-owned
            # completion notification (reserved text, Artifact-before-
            # Telegram gate, text-mismatch gate, withheld-pending-
            # continuation gate) was superseded by the backend-owned
            # notification (SS14). An agent `telegram_bot/send_text` is an
            # ordinary trusted notification whatever its text (Amendment 1
            # D12: the server never detects or suppresses agent messages).

            # Telegram Bot Completion Notification ADR SS5.5.1: the trusted
            # inline path. Schema validation, correlation resolution, and
            # server-side destination resolution have all already happened
            # above, identically to the human_peo path. From here the entry
            # executes INLINE through the backend-owned executor -- no
            # PreparedExternalOperationSpec, no PEO row, no approval
            # boundary, no waiting_for_human_approval, no continuation. The
            # reference keeps boundary="external" (the effect is genuinely
            # external). Fail-stop applies exactly as for an internal entry.
            reference = await _execute_trusted_notification(
                declaration,
                spec,
                validated_params,
                context=context,
                resolved_destination=resolved_destination,
                event_bus=event_bus,
            )
            references.append(reference)
            if reference.result is not None and reference.result.status != "ok":
                stopped = True
            continue

        # PEO Enforcement Foundation (docs/decisions/
        # peo-enforcement-foundation-adr.md SS5.4a, closes Blocker 1): the
        # PEO row is NOT created here -- the durable INSERT moves into
        # ChatStore.publish_approval_boundary()'s single atomic
        # transaction. `operation_id` was pre-allocated above (before
        # destination resolution) so a prepare hook can bind it and so this
        # assistant message's ToolInvocationReference can already point at
        # it.
        external_operation_specs.append(
            PreparedExternalOperationSpec(
                operation_id=operation_id,
                project_id=context.project_id,
                workspace_id=context.workspace_id,
                chat_id=context.chat_id,
                message_id=context.message_id,
                local_seq=declaration.index,
                run_id=context.run_id,
                agent_id=context.agent_id,
                tool_id=declaration.tool_id,
                action=declaration.action,
                params=validated_params.model_dump(mode="json"),
                artifact_id=artifact_id,
                resolved_destination=resolved_destination,
                approval_binding=approval_binding,
            )
        )
        references.append(
            ToolInvocationReference(
                index=declaration.index,
                tool_id=declaration.tool_id,
                action=declaration.action,
                boundary="external",
                status="pending_approval",
                pending_operation_id=operation_id,
            )
        )
        # SS5.4: the batch never pauses for an external entry -- it simply continues.

    return ToolInvocationBatchOutcome(
        references=references,
        artifact_references=produced_artifact_references,
        external_operation_specs=external_operation_specs,
        result_bearing_executed_indices=result_bearing_executed_indices,
        device_verification_events=device_verification_events,
        executed_invocation_hashes=executed_invocation_hashes,
    )


# Agent-visible text of an Instrument Tool invocation whose Artifact could not
# be registered (ADR Revision 6 §6.23). Static: no exception text is echoed.
_ARTIFACT_NOT_REGISTERED_MESSAGE = (
    "[artifact_not_registered] the build produced a result, but it could not be registered as an "
    "Artifact; no Artifact exists and this invocation did not succeed."
)


# Ordinary (non-`ArtifactError`) failures that `ArtifactStore.register_artifact()`
# can really raise, from reading its code: `OSError` (creating `.artifacts/`,
# writing the file or the manifest, the atomic replace), `ValueError`
# (`UnicodeDecodeError` from an undecodable manifest, pydantic's
# `ValidationError` from building the metadata) and `RuntimeError` (a symbolic
# link loop in `Path.resolve()` on Python 3.12). Deliberately NOT
# `BaseException`/`Exception`: cancellation, `SystemExit` and programmer errors
# (`TypeError`, `AttributeError`, ...) are never absorbed.
_ORDINARY_REGISTRATION_FAILURES = (OSError, ValueError, RuntimeError)

# Agent-visible text when an executor that declared `after_artifact_registered`
# (the ADR Review Evidence capability) could not register its Artifact, or its
# post-registration step failed. Static: no exception text is echoed.
_EVIDENCE_NOT_RECORDED_MESSAGE = (
    "[review_evidence_not_recorded] the Review Artifact could not be registered or its authoritative "
    "Review Evidence could not be persisted; this invocation did not succeed and the Review is not "
    "promotion-eligible."
)


async def _execute_internal(
    declaration: ToolInvocationDeclaration,
    spec: ToolInvocationActionSpec,
    validated_params,
    *,
    context: ToolInvocationContext,
    artifact_store: ArtifactStore,
    event_bus: EventBus,
) -> tuple[ToolInvocationReference, ArtifactReference | None, int | None]:
    # ADR SS8/SS13 criterion 5: every agent-triggered `internal` invocation
    # emits these two EventBus events, live-visibility-only, exactly
    # mirroring the started/completed pattern GitExecutionService._publish_best_effort
    # already uses -- human-click invocations (the /api/tools/*/run routes)
    # never call this function, so they emit neither.
    _publish_best_effort(
        event_bus,
        subject_id=f"{context.chat_id}:{context.message_id}:{declaration.index}",
        event_type="tool_invocation_requested",
        payload={"tool_id": declaration.tool_id, "action": declaration.action, "boundary": "internal"},
    )
    try:
        outcome = await spec.execute(validated_params, context)
    except Exception:
        logger.exception(
            "Tool invocation internal execution failed tool_id=%s action=%s index=%s",
            declaration.tool_id,
            declaration.action,
            declaration.index,
        )
        _publish_best_effort(
            event_bus,
            subject_id=f"{context.chat_id}:{context.message_id}:{declaration.index}",
            event_type="tool_invocation_resolved",
            payload={"tool_id": declaration.tool_id, "action": declaration.action, "status": "error"},
        )
        return (
            _rejected(declaration, boundary="internal", detail="Execution raised an unexpected error."),
            None,
            None,
        )

    result = outcome.result
    produced_reference: ArtifactReference | None = None
    if outcome.produced_artifact is not None and result.status == "ok":
        try:
            artifact = artifact_store.register_artifact(
                context.workspace_path,
                filename=outcome.produced_artifact.filename,
                mime_type=outcome.produced_artifact.mime_type,
                content=outcome.produced_artifact.content,
                tool_provenance=outcome.produced_artifact.tool_provenance,
                produced_by=ArtifactProducedBy(
                    project_id=context.project_id,
                    workspace_id=context.workspace_id,
                    chat_id=context.chat_id,
                    message_id=context.message_id,
                    run_id=context.run_id,
                    agent_id=context.agent_id,
                ),
            )
        except (ArtifactError, *_ORDINARY_REGISTRATION_FAILURES) as exc:
            is_instrument_tool = outcome.produced_artifact.tool_provenance is not None
            needs_post_registration = outcome.after_artifact_registered is not None
            if needs_post_registration:
                # Registration came first and failed: the follow-up step (the
                # authoritative evidence write) never runs, and the invocation
                # must not report success.
                logger.exception(
                    "Tool invocation produced-artifact registration rejected tool_id=%s action=%s index=%s",
                    declaration.tool_id,
                    declaration.action,
                    declaration.index,
                )
                result = result.model_copy(
                    update={"status": "error", "stdout": "", "stderr": _EVIDENCE_NOT_RECORDED_MESSAGE}
                )
            elif not isinstance(exc, ArtifactError) and not is_instrument_tool:
                # Every other producer keeps its pre-existing behaviour: only
                # `ArtifactError` was ever absorbed here, anything else propagated.
                raise
            if not needs_post_registration:
                logger.exception(
                    "Tool invocation produced-artifact registration rejected tool_id=%s action=%s index=%s",
                    declaration.tool_id,
                    declaration.action,
                    declaration.index,
                )
            if is_instrument_tool:
                # Agent-Driven Project Build Execution ADR Revision 6 §6.23: an
                # Instrument Tool (`msi`, `apk`) invocation that is supposed to
                # yield an Artifact must never report success when no Artifact
                # exists -- whether the store refused it (`ArtifactError`) or an
                # ordinary failure of its file-system work escaped it. Only its
                # result is corrected: no Artifact reference is added, no
                # exception text reaches the agent, and no other producer's
                # behaviour changes.
                result = result.model_copy(
                    update={
                        "status": "error",
                        "stdout": f"{_ARTIFACT_NOT_REGISTERED_MESSAGE}\n{result.stdout}".rstrip(),
                    }
                )
        else:
            produced_reference = ArtifactReference(
                id=artifact.id, filename=artifact.filename, mime_type=artifact.mime_type, size=artifact.size
            )
            if outcome.after_artifact_registered is not None:
                # The Artifact stays registered whatever happens next (it is an
                # ordinary report); only the invocation result reports failure.
                try:
                    result = await outcome.after_artifact_registered(artifact)
                except Exception:
                    logger.exception(
                        "Tool invocation post-registration step failed tool_id=%s action=%s index=%s",
                        declaration.tool_id,
                        declaration.action,
                        declaration.index,
                    )
                    result = result.model_copy(
                        update={"status": "error", "stdout": "", "stderr": _EVIDENCE_NOT_RECORDED_MESSAGE}
                    )

    _publish_best_effort(
        event_bus,
        subject_id=f"{context.chat_id}:{context.message_id}:{declaration.index}",
        event_type="tool_invocation_resolved",
        payload={"tool_id": declaration.tool_id, "action": declaration.action, "status": result.status},
    )

    reference = ToolInvocationReference(
        index=declaration.index,
        tool_id=declaration.tool_id,
        action=declaration.action,
        boundary="internal",
        status="executed",
        result=result,
    )

    return reference, produced_reference, outcome.produced_recipient_user_id


def _is_trusted_notification_spec(spec: ToolInvocationActionSpec | None) -> bool:
    """Telegram Bot Completion Notification ADR SS5.5.0: an entry counts
    toward the one-per-batch cap ONLY when its (tool_id, action) resolves
    to a real registered spec carrying the trusted approval policy. A
    lookalike name that does not resolve, or a different action, is not a
    trusted entry -- it is handled by the ordinary per-entry path.
    """
    return spec is not None and spec.approval == "trusted_operator_notification"


# Telegram Bot Completion Notification ADR SS5.5.1b: a static,
# backend-authored message for the synthetic error result built when an
# unexpected Exception escapes spec.execute() on the trusted inline path.
# It never carries raw exception text / repr / traceback / transport
# internals / secrets, following the same non-echoing convention
# telegram_bot_tool_execution.py's own _execution_result already uses.
_TRUSTED_NOTIFICATION_EXEC_ERROR_MESSAGE = "Telegram notification execution failed unexpectedly."


def _trusted_notification_error_result(declaration: ToolInvocationDeclaration) -> ToolExecutionResult:
    now = datetime.now(UTC).isoformat()
    return ToolExecutionResult(
        tool_id=declaration.tool_id,
        action=declaration.action,
        project_id="",
        workspace_id="",
        status="error",
        exit_code=None,
        stdout="",
        stderr=_TRUSTED_NOTIFICATION_EXEC_ERROR_MESSAGE,
        truncated=False,
        started_at=now,
        finished_at=now,
    )


async def _execute_trusted_notification(
    declaration: ToolInvocationDeclaration,
    spec: ToolInvocationActionSpec,
    validated_params,
    *,
    context: ToolInvocationContext,
    resolved_destination: str,
    event_bus: EventBus,
) -> ToolInvocationReference:
    """Telegram Bot Completion Notification ADR SS5.5.1/SS5.5.1a-c.

    The execution-start semantic boundary is the single call
    `spec.execute(validated_params, exec_context)`:

    - Everything BEFORE that call (schema, correlation, destination
      resolution, the SS5.5.0 batch-level rejection) is handled by the
      caller and MAY produce `status="rejected"`, `result=None` -- the
      executor was not entered, this entry initiated no external effect
      (SS5.7.1 Statement 3).
    - AT OR AFTER that call the entry is an execution attempt. A normal
      return is recorded verbatim. Any `Exception` that escapes -- from
      the Telegram executor after it may have issued its outbound request,
      or anywhere else inside `spec.execute()` -- is normalised here to
      `status="executed"` + a synthetic `ToolExecutionResult(status="error",
      <static message>)`. It MUST NEVER become `status="rejected"`
      (SS5.5.1a, closes Blocker 6).
    - `asyncio.CancelledError` / any non-`Exception` `BaseException`
      propagates unchanged, exactly as `_execute_internal()` does today.

    No `PreparedExternalOperationSpec` is produced; the caller appends
    nothing to `external_operation_specs`.
    """
    exec_context = replace(context, resolved_destination=resolved_destination)
    subject_id = f"{context.chat_id}:{context.message_id}:{declaration.index}"
    detail = "Trusted operator-notification: executed inline without a PEO approval."

    # SS5.5.1c: `tool_invocation_requested` is published IFF `spec.execute()`
    # is entered -- the event boundary is the execution-start boundary. A
    # pre-execution rejection (handled by the caller) publishes neither
    # event, matching how the batch already handles pre-execution
    # rejections for internal actions.
    _publish_best_effort(
        event_bus,
        subject_id=subject_id,
        event_type="tool_invocation_requested",
        payload={"tool_id": declaration.tool_id, "action": declaration.action, "boundary": "external"},
    )
    try:
        outcome = await spec.execute(validated_params, exec_context)
    except Exception:
        # SS5.5.1b: a full exception (with traceback) MAY be logged
        # server-side via the existing convention, but MUST NOT reach the
        # persisted / API / UI-visible ToolInvocationReference.
        logger.exception(
            "Trusted operator-notification execution failed tool_id=%s action=%s index=%s",
            declaration.tool_id,
            declaration.action,
            declaration.index,
        )
        result = _trusted_notification_error_result(declaration)
        _publish_best_effort(
            event_bus,
            subject_id=subject_id,
            event_type="tool_invocation_resolved",
            payload={"tool_id": declaration.tool_id, "action": declaration.action, "status": "error"},
        )
        return ToolInvocationReference(
            index=declaration.index,
            tool_id=declaration.tool_id,
            action=declaration.action,
            boundary="external",
            status="executed",
            result=result,
            pending_operation_id=None,
            detail=detail,
        )

    _publish_best_effort(
        event_bus,
        subject_id=subject_id,
        event_type="tool_invocation_resolved",
        payload={"tool_id": declaration.tool_id, "action": declaration.action, "status": outcome.result.status},
    )
    return ToolInvocationReference(
        index=declaration.index,
        tool_id=declaration.tool_id,
        action=declaration.action,
        boundary="external",
        status="executed",
        result=outcome.result,
        pending_operation_id=None,
        detail=detail,
    )


def _resolve_params(
    params: dict[str, object],
    seq_artifact_ids: dict[int, str],
    seq_recipient_user_ids: dict[int, int],
) -> tuple[dict[str, object], str | None]:
    resolved: dict[str, object] = {}
    for key, value in params.items():
        if isinstance(value, str) and value.startswith("$"):
            match = _CORRELATION_PATTERN.match(value)
            if match is None:
                return {}, f"Unsupported correlation reference: {value!r}."
            referenced_index = int(match.group(1))
            field = match.group(2)
            if field == "artifact_id":
                artifact_id = seq_artifact_ids.get(referenced_index)
                if artifact_id is None:
                    return (
                        {},
                        f"Correlation reference \"{value}\" does not resolve to an already-completed earlier entry in this batch.",
                    )
                resolved[key] = artifact_id
            else:
                recipient_user_id = seq_recipient_user_ids.get(referenced_index)
                if recipient_user_id is None:
                    return (
                        {},
                        f"Correlation reference \"{value}\" does not resolve to an already-completed earlier entry in this batch.",
                    )
                resolved[key] = recipient_user_id
        else:
            resolved[key] = value
    return resolved, None


def _rejected(
    declaration: ToolInvocationDeclaration,
    *,
    boundary,
    detail: str,
) -> ToolInvocationReference:
    return ToolInvocationReference(
        index=declaration.index,
        tool_id=declaration.tool_id,
        action=declaration.action,
        boundary=boundary,
        status="rejected",
        detail=detail,
    )


def _publish_best_effort(event_bus: EventBus, *, subject_id: str, event_type: str, payload: dict[str, object]) -> None:
    try:
        event_bus.publish(
            subject_type=TOOL_INVOCATION_SUBJECT_TYPE,
            subject_id=subject_id,
            event_type=event_type,
            payload=payload,
        )
    except Exception as exc:
        logger.error(
            "Tool invocation lifecycle event failed subject_id=%s event_type=%s error_type=%s",
            subject_id,
            event_type,
            type(exc).__name__,
        )


# -- Approve/Reject execution -------------------------------------------------


class PendingExternalOperationApproveConflictError(Exception):
    """Raised when Approve is called against a PEO that has already left
    `prepared` via Reject (ADR SS5.8/SS9: "a subsequent Approve against it
    is refused, not executed" -- terminal-by-Reject is not idempotent with
    Approve, unlike terminal-by-a-prior-Approve).
    """

    def __init__(self, record: PendingExternalOperationRecord) -> None:
        self.record = record
        super().__init__(f"Pending External Operation {record.id} is {record.state}; Approve is refused.")


class PendingExternalOperationRejectConflictError(Exception):
    """Raised when Reject is called against a PEO that has already left
    `prepared` via Approve (approved/executing/executed_*) -- an
    already-approved-or-executed operation cannot be rejected after the
    fact.
    """

    def __init__(self, record: PendingExternalOperationRecord) -> None:
        self.record = record
        super().__init__(f"Pending External Operation {record.id} is {record.state}; Reject is refused.")


async def approve_pending_external_operation(
    operation_id: UUID,
    *,
    workspace_path: str | None,
    artifact_store: ArtifactStore,
    registry: ToolInvocationRegistry = tool_invocation_registry,
    peo_store: PendingExternalOperationStore = pending_external_operation_store,
    event_bus: EventBus = default_event_bus,
) -> PendingExternalOperationRecord | None:
    """Returns the resulting record, or None if no such PEO exists.

    Idempotent: a PEO already left `prepared` via a prior Approve
    (approved/executing/executed_*) returns its current state unchanged
    (ADR SS13 criterion 8: "a second Approve call ... has no further effect
    and returns the terminal state"). A PEO already `rejected` raises
    PendingExternalOperationApproveConflictError -- refused, not executed.
    """
    record, transitioned = await peo_store.approve(operation_id)
    if record is None:
        return None
    if not transitioned:
        # PEO Enforcement Foundation (docs/decisions/
        # peo-enforcement-foundation-adr.md SS5.7 Cancel-scenario 1, SS5.9):
        # a `cancelled` PEO is a deterministic conflict, exactly like
        # `rejected` -- never a silent no-op that could read as success.
        if record.state in ("rejected", "cancelled"):
            raise PendingExternalOperationApproveConflictError(record)
        return record  # already approved/executing/executed_* -- idempotent no-op

    _publish_best_effort(
        event_bus,
        subject_id=record.id,
        event_type="tool_invocation_approved",
        payload={"tool_id": record.tool_id, "action": record.action},
    )

    claimed = await peo_store.claim_executing(operation_id)
    if claimed is None:
        # Lost the compare-and-set race to a concurrent Approve call --
        # the other caller owns this execution attempt. Return the current
        # durable state rather than executing twice.
        return await peo_store.get(operation_id)

    executed = await _execute_claimed_operation(
        claimed,
        workspace_path=workspace_path,
        artifact_store=artifact_store,
        registry=registry,
        peo_store=peo_store,
    )
    _publish_best_effort(
        event_bus,
        subject_id=executed.id,
        event_type="tool_invocation_executed",
        payload={"tool_id": executed.tool_id, "action": executed.action, "state": executed.state},
    )
    return executed


async def reject_pending_external_operation(
    operation_id: UUID,
    *,
    peo_store: PendingExternalOperationStore = pending_external_operation_store,
    event_bus: EventBus = default_event_bus,
) -> PendingExternalOperationRecord | None:
    record, transitioned = await peo_store.reject(operation_id)
    if record is None:
        return None
    if not transitioned:
        # A `cancelled` PEO (SS5.7 Cancel-scenario 1) is a deterministic
        # Reject conflict too -- its decision is already fixed.
        if record.state != "rejected":
            raise PendingExternalOperationRejectConflictError(record)
        return record  # already rejected -- idempotent no-op

    await publish_reject_side_effects(record, event_bus=event_bus)
    return record


async def publish_reject_side_effects(
    record: PendingExternalOperationRecord, *, event_bus: EventBus = default_event_bus
) -> None:
    """Post-commit, best-effort projections of a `prepared -> rejected`
    transition. Shared by the pre-existing Reject path and the Plan Reject
    Terminalization path (plan-reject-terminalization-adr.md SS8.2), so the
    PEO event and the Device History plan-decision event are identical."""
    _publish_best_effort(
        event_bus,
        subject_id=record.id,
        event_type="tool_invocation_rejected",
        payload={"tool_id": record.tool_id, "action": record.action},
    )
    # Managed-Machine Governance and Device Connections ADR SS5.33.10 #4 `plan rejected` /
    # #9 `revised plan rejected` -- best-effort Device History projection, private edition
    # (`managed_machine_tool_execution.record_plan_rejected_history`); a no-op without it.
    if _MANAGED_MACHINE is not None:
        await _MANAGED_MACHINE.record_plan_rejected_history(record)


async def _execute_claimed_operation(
    record: PendingExternalOperationRecord,
    *,
    workspace_path: str | None,
    artifact_store: ArtifactStore,
    registry: ToolInvocationRegistry,
    peo_store: PendingExternalOperationStore,
) -> PendingExternalOperationRecord:
    """`record.state == "executing"` on entry. SS5.8 execution-time
    revalidation: re-confirm the bound Artifact (if any) through the
    existing ArtifactStore contract immediately before calling the Tool
    Execution service function; never re-resolve `resolved_destination`.
    """
    if record.artifact_id is not None:
        if workspace_path is None or not _artifact_still_available(artifact_store, workspace_path, record.artifact_id):
            finished = await peo_store.finish_execution(
                UUID(record.id), state="executed_error", result=None, failure_reason="artifact_unavailable"
            )
            return finished or record

    spec = registry.get(record.tool_id, record.action)
    if spec is None:
        # The Tool Invocation Registry is a fixed, in-process enumeration
        # that cannot lose an entry between preparation and Approve within
        # one backend lifetime; a missing spec here means the record
        # predates a backend restart with a different registry
        # configuration. Fail closed, never call an unknown executor.
        finished = await peo_store.finish_execution(UUID(record.id), state="executed_error", result=None)
        return finished or record

    try:
        params = spec.params_model.model_validate(record.params)
        outcome = await spec.execute(params, _context_for_execution(record, workspace_path))
    except Exception:
        logger.exception(
            "Pending External Operation execution failed operation_id=%s tool_id=%s action=%s",
            record.id,
            record.tool_id,
            record.action,
        )
        finished = await peo_store.finish_execution(UUID(record.id), state="executed_error", result=None)
        return finished or record

    final_state = {
        "ok": "executed_ok",
        "error": "executed_error",
        "timeout": "executed_timeout",
    }[outcome.result.status]
    finished = await peo_store.finish_execution(
        UUID(record.id),
        state=final_state,
        result=outcome.result,
        failure_reason=_validated_failure_reason(outcome.failure_reason, record=record),
    )
    return finished or record


def _validated_failure_reason(
    failure_reason: str | None, *, record: PendingExternalOperationRecord
) -> PendingExternalOperationFailureReason | None:
    """Telegram MTProto Outbound Delivery Phase 1 ADR SS5.8.1 (Revision 1,
    closes Finding 2): the single, tool-agnostic validation point for any
    executor-returned `failure_reason` -- `None` passes through unchanged;
    a value already in the closed `PendingExternalOperationFailureReason`
    set passes through unchanged; anything else (a programming error in
    some future executor) is logged and discarded, never written to the
    durable PEO record unvalidated.
    """
    if failure_reason is None:
        return None
    if failure_reason in _VALID_FAILURE_REASONS:
        return failure_reason  # type: ignore[return-value]
    logger.error(
        "Tool invocation executor returned an invalid failure_reason=%r operation_id=%s tool_id=%s action=%s; discarding.",
        failure_reason,
        record.id,
        record.tool_id,
        record.action,
    )
    return None


def _artifact_still_available(artifact_store: ArtifactStore, workspace_path: str, artifact_id: str) -> bool:
    try:
        artifact_store.read_bytes(workspace_path, artifact_id)
    except Exception:
        return False
    return True


def _context_for_execution(record: PendingExternalOperationRecord, workspace_path: str | None) -> ToolInvocationContext:
    return ToolInvocationContext(
        project_id=record.project_id,
        workspace_id=record.workspace_id,
        workspace_path=workspace_path or "",
        chat_id=record.chat_id,
        message_id=record.message_id,
        run_id=record.run_id,
        agent_id=record.agent_id,
        # Managed-Machine Governance and Device Connections ADR SS13 item 6:
        # the PEO's own id -- the approved `device_ops/propose_plan` /
        # `device_ops/revise_plan` executor records it as
        # `chat_runs.active_managed_machine_plan_operation_id` (SS5.22).
        operation_id=record.id,
        # ADR SS5.4: this is the *only* place resolved_destination is
        # populated on a ToolInvocationContext -- always the PEO's own
        # already-stored value, never re-resolved from the Tool's current
        # configuration.
        resolved_destination=record.resolved_destination,
        # Server Connections / Target Registry Phase 2 ADR §5.20.6: the
        # PEO's own tolerantly-loaded approval_binding, passed through for
        # the strict action-specific v1 validation environment_ops/execute
        # performs. Every other executor ignores it.
        approval_binding=record.approval_binding,
    )


# Public Distribution ADR §5.7.1 seam S-3: the managed-machine branches of this executor live in
# `managed_machine_tool_execution` (private edition), which imports this module. It is loaded
# here, at the very end, by an explicit, name-checked `except ModuleNotFoundError` (a missing
# dependency of ANY OTHER module is re-raised); `import_module` returns the module object even
# when that module was imported first and is still initializing, and its attributes are only
# read at call time -- so the import order between the two cannot matter. `None` means this
# edition has no managed-machine Tools: the branches above then REJECT, they never execute.
try:
    _MANAGED_MACHINE = importlib.import_module(f"{__package__}.managed_machine_tool_execution")
except ModuleNotFoundError as _managed_machine_execution_error:
    if _managed_machine_execution_error.name != f"{__package__}.managed_machine_tool_execution":
        raise
    _MANAGED_MACHINE = None
