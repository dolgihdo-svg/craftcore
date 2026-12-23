import type { GitToolAction, DockerToolAction, PostgresToolAction, WordPressToolAction, TelegramBotToolAction, ToolAction, ToolExecutionResult } from '../model/tools';
import type { ArtifactReference, ArtifactMetadata } from '../model/artifacts';
import type { PendingExternalOperationRecord } from '../peo/model';
import { ActionPanel, PlanSummaryCard, parsePlanDetails, type ActionPanelAction } from '../plan/PlanSummaryCard';
import { Modal } from '../ui/Modal';
import { formatFileSize } from '../ui/formatFileSize';
import { PendingExternalOperationsOverlay } from '../peo/PendingExternalOperationsOverlay';
import { parseApiError } from '../api/parseApiError';
import type {
  WorkspaceActivitySourceError,
  WorkspaceActivitySourceType,
  WorkspaceActivityType,
} from '../model/activity';
import { activitySourceBadgeLabels, formatActivitySourceError } from '../model/activity';
import { copyTextToClipboard } from '../ui/copyTextToClipboard';
import { formatArtifactCreatedAt } from '../ui/formatArtifactCreatedAt';
import { formatUnknownDetails } from '../ui/formatUnknownDetails';
import type {
  FrontendComposition,
  WorkspaceActionContribution,
} from './composition';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { FitAddon } from '@xterm/addon-fit';
import { Terminal } from '@xterm/xterm';
import { ChatConsoleOverlay } from '../../ChatConsoleOverlay';
import { McpSettingsPanel } from '../../McpSettingsPanel';
import { PlatformControlSettingsPanel } from '../../PlatformControlSettingsPanel';
import { Diagnostics, type DiagnosticsEvent } from '../../diagnostics';
import {
  EMPTY_TRANSIENT_ERROR,
  copyTextWithFallback,
  dismissRunError,
  isTransientErrorVisible,
  makeTransientError,
  recordRunFailure,
  removeRunError,
  summarizeRunError,
  transientErrorForSendFailure,
  visibleRunError,
  type RunErrorNotice,
  type RunErrorsByChatId,
  type TransientError,
} from '../../runErrorNotice';
import {
  buildAgentHealth,
  buildAgentHealthFromEventsOnly,
  type AgentHealthState,
  type AgentHealthSummary,
} from '../../agentHealth';

type ProjectWorkspace = {
  id: string;
  name: string;
  path: string;
};

// Project Plan Consistency Foundation Phase 1 (docs/decisions/
// project-plan-consistency-foundation-phase1-adr.md SS5.1): the closed
// vocabulary for every Milestone status *write* path (structured controls,
// the Create/Update Milestone requests). `ProjectMilestone.status` itself
// stays `string` below -- a legacy-persisted value outside this vocabulary
// must remain readable without a type error (ADR SS5.1/SS7.3).
type MilestoneStatus = 'planned' | 'completed';

type ProjectMilestone = {
  id: string;
  title: string;
  description: string;
  status: string;
  notes: string;
};

type ProjectLifecycle = {
  goal: string;
  architecture_notes: string;
  // ADR SS5.3: a reference to one of this same Project's own
  // `milestones[].id`, not free text. Empty string means "unset".
  current_stage_milestone_id: string;
  // ADR SS5.4/SS5.5: server-computed, read-only -- never submitted back to
  // the server (removed from LifecycleFormState/UpdateProjectLifecycleRequest
  // below).
  progress: string;
  status: 'active' | 'completed';
  milestones: ProjectMilestone[];
};

type Project = {
  id: string;
  name: string;
  workspaces: ProjectWorkspace[];
  lifecycle: ProjectLifecycle;
};

// ADR SS5.4/SS5.5: `progress`/`status` are removed from the editable form
// -- they are read-only, server-computed, and rendered directly from
// `selectedProject.lifecycle`, never from a draft. `current_stage` is
// renamed to `current_stage_milestone_id`, matching the backend field.
type LifecycleFormState = {
  goal: string;
  architecture_notes: string;
  current_stage_milestone_id: string;
};

type MilestoneFormState = {
  title: string;
  description: string;
  status: MilestoneStatus;
  notes: string;
};

// Role Execution Foundation (docs/decisions/
// role-execution-foundation-adr.md SS3.3/SS3.5): mirrors
// apps/server/app/models.py's RoleSelectionRequest.state and
// CanonicalExecutionRole field-for-field. RoleSelectionState here always
// carries an explicit choice (state A or B) -- the composer never omits
// the field entirely (state C is the legacy, non-UI fallback this ADR
// does not change).
type RoleSelectionState = 'role' | 'no_role';

type CanonicalExecutionRole = {
  name: string;
};

type RuntimeSessionStatus = 'idle' | 'starting' | 'running' | 'interrupted' | 'stopping' | 'stopped' | 'error';

// Runtime Console lifecycle ownership (Implementation Review correction):
// 'idle' means nothing currently owns this Console slot (Start may claim
// it); the other four values mirror the subset of RuntimeSessionStatus
// that represents an actual owned lifecycle. Deliberately narrower than
// RuntimeSessionStatus -- 'stopped' and 'error' are not tracked here
// because, for ownership purposes, they are equivalent to 'idle' (nothing
// owns the slot, Start may claim it again).
type TerminalLifecyclePhase = 'idle' | 'starting' | 'running' | 'interrupted' | 'stopping';

type TerminalLifecycleOwnership = {
  generation: number;
  phase: TerminalLifecyclePhase;
};

// Implementation Review correction (5th round): identity of a backend
// Runtime session whose authoritative termination could not be confirmed.
// Carried through a rejected lifecycle settlement (see
// RuntimeLifecycleSettlementError below) from whichever code path
// actually attempted the terminate call to whichever code path ends up
// blocked because of it -- these are not always the same closure (a
// Stop-during-starting's own catch never learns the orphan's session_id
// on its own; it only learns that *something* failed).
type OrphanRuntimeSessionInfo = {
  sessionId: string;
  agentId: string;
  providerId: string;
  // Runtime Sessions Concurrency and Live System Panel Foundation Phase 1
  // ADR SS9: the session's own owning project_id/workspace_id, captured at
  // the moment it was created -- POST .../terminate now requires these to
  // match the session's actual recorded values, and retryPendingOrphan-
  // RuntimeSessionCleanup() may run long after the user has since switched
  // project/workspace, so "currently selected" is not a safe substitute.
  projectId: string;
  workspaceId: string;
};

// The React-state-visible form: the same identity, plus the lifecycle
// generation that must be released once this specific session is
// confirmed terminated -- never any other generation, so a retry can
// never release a slot some other, later operation has since claimed.
type PendingOrphanRuntimeSession = OrphanRuntimeSessionInfo & {
  generation: number;
};

// The rejection value for a failed lifecycle settlement (see
// installLifecycleSettlement in App()). Carries `orphan` when the failure
// specifically means "a backend Runtime session's termination could not
// be confirmed" -- the only case that needs the caller awaiting this
// settlement (stopRuntimeSession(), via previousSettled) to retain
// recoverable ownership rather than just surface a generic error.
class RuntimeLifecycleSettlementError extends Error {
  orphan?: OrphanRuntimeSessionInfo;
  constructor(message: string, orphan?: OrphanRuntimeSessionInfo) {
    super(message);
    this.orphan = orphan;
  }
}

type AgentInteractionStatus = 'idle' | 'starting' | 'running' | 'interrupted' | 'completed' | 'failed' | 'cancelled';
type AgentInteractionDecision = 'allow_once' | 'allow_always' | 'reject_once';

type AgentInteractionPendingRequest = {
  requestId: string;
  command: string | null;
  reason: string | null;
  options: AgentInteractionDecision[];
};

type TerminalSession = {
  session_id: string;
  status: string;
};

// Runtime Sessions Concurrency and Live System Panel Foundation Phase 1 ADR
// SS8: the Runtime Sessions overlay's own list-item shape, mirroring the
// backend TerminalSession/TerminalSessionResponse model field-for-field
// (apps/server/app/models.py) -- deliberately a separate type from the
// narrow TerminalSession above, which only types the session_id/status
// fields Start/Resume/Stop actually read from their own responses.
type RuntimeSessionSummary = {
  session_id: string;
  project_id: string;
  workspace_id: string;
  agent_id: string;
  provider_id: string;
  status: string;
  created_at: string;
  updated_at: string;
};

// ADR SS6: statuses that consume one of the global 2 live Terminal Runtime
// slots, mirrored from the backend's _SLOT_CONSUMING_STATUSES
// (apps/server/app/terminal_sessions.py) -- terminated does not consume a
// slot and is excluded so the overlay only ever shows non-terminated
// sessions.
const liveRuntimeSessionStatuses = new Set(['created', 'running', 'interrupted']);

const terminalStatusLabels: Record<RuntimeSessionStatus, string> = {
  idle: 'Idle',
  starting: 'Starting…',
  running: 'Running',
  interrupted: 'Interrupted',
  stopping: 'Stopping…',
  stopped: 'Stopped',
  error: 'Error',
};

const runtimeSafetyNoticeText =
  'Starting Console opens a real interactive shell in the selected workspace. Actions inside the terminal are not blocked by platform approval, and you remain responsible for commands executed in this session.';
// Browser Console Native Clipboard UX: the window a second Ctrl+C has to
// land in to be treated as "confirm interrupt" rather than a fresh first
// press. Does not change PTY interrupt semantics -- only when \x03 is sent,
// never what it does once it reaches the PTY.
const terminalCtrlCDoublePressWindowMs = 1500;
const terminalClipboardNoticeDurationMs = 2000;
const snapshotRecentArtifactLimit = 5;
// Workspace Overview and Work Result Projection Foundation (docs/decisions/
// workspace-overview-work-result-projection-foundation-adr.md): bounded,
// read-only limits only -- no pagination, no "load more".
const workspaceOverviewRecentWorkResultsLimit = 8;
const workspaceOverviewDecisionsSessionLimit = 3;
// Agent Health Durable History Foundation Phase 1 (docs/decisions/
// agent-health-durable-history-foundation-phase1-adr.md section 4.2): reuses
// GET /api/chat-runs/history's own existing bound unchanged -- matches the
// backend's CHAT_RUN_HISTORY_MAX_LIMIT (chat_store.py), not a new ceiling.
const agentHealthChatRunHistoryLimit = 100;

// PEO Enforcement Foundation ADR Amendment 1 (SS5.26a requirement 8) /
// closing Implementation Review: the reload/reconnect recovery mechanisms
// -- the waiting-approval resolver retry and the reloadRunObserver terminal
// transcript hydration -- retry INDEFINITELY while the same Chat/scope
// stays active and durable convergence has not yet succeeded. A transient
// transport outage must never be turned into permanent UI divergence; when
// connectivity returns the frontend keeps retrying and converges on its
// own. The retry DELAY backs off exponentially (chatRunPollIntervalMs,
// doubling) and is capped at this value; the NUMBER of attempts is never
// an abandonment condition. Recovery stops only on a real lifecycle/scope
// change (successful convergence, supersession by a newer scope
// generation, Chat / Project / Workspace change, a live send taking
// ownership, or unmount).
const WAITING_APPROVAL_RESOLVE_MAX_BACKOFF_MS = 30_000;

type AttachmentMetadata = {
  id: string;
  original_filename: string;
  stored_filename: string;
  mime_type: string;
  size: number;
  uploaded_at: string;
  local_path: string;
};

type PendingAttachment = {
  id: string;
  file: File;
};

type ArtifactListResponse = {
  artifacts: ArtifactMetadata[];
};

// Milestone Activity Linkage Foundation Phase 1 (docs/decisions/
// milestone-activity-linkage-foundation-phase1-adr.md): mirrors
// apps/server/app/models.py's ArtifactMilestoneLink/
// ArtifactMilestoneLinkListResponse field-for-field. This is Project-owned
// link state (SS3/SS6.2 of the ADR) -- deliberately a separate type, never
// merged into ArtifactMetadata, and never persisted client-side.
type ArtifactMilestoneLink = {
  project_id: string;
  workspace_id: string;
  artifact_id: string;
  milestone_id: string;
  created_at: string;
  updated_at: string;
};

type ArtifactMilestoneLinkListResponse = {
  links: ArtifactMilestoneLink[];
};

// Open when Save to Memory hits a filename conflict (backend 409) for a
// given artifact: `filename` is the in-progress edit shown in the dialog
// (starts equal to artifact.filename, the original), `errorMessage` is
// only set after a *retry* also fails, so the dialog can show the
// backend's own error without closing.
type FilenameConflictState = {
  artifact: ArtifactReference;
  filename: string;
  errorMessage: string;
};

// Workspace Memory: a separate Supporting Entity from Chat Attachments
// above — deliberately has no local_path field (see
// docs/decisions/workspace-memory-foundation-adr.md).
// kind/expires_at added by Workspace Memory Foundation Phase 2 (docs/decisions/
// workspace-memory-foundation-phase2-adr.md SS4.2) -- additive, matching the
// backend's own default: a document not explicitly marked Temporary is
// "persistent" with expires_at null, identical to Phase 1 behavior.
type WorkspaceMemoryDocument = {
  id: string;
  original_filename: string;
  stored_filename: string;
  mime_type: string;
  size: number;
  uploaded_at: string;
  kind: 'temporary' | 'persistent';
  expires_at: string | null;
};

// Platform Roles Library -- Product Capability Foundation Phase 2
// (docs/decisions/role-aware-prompt-builder-product-capability-
// foundation-phase2-adr.md SS5.1/SS5.3): platform-scoped, not
// Workspace-scoped -- no project_id/workspace_id field, unlike
// WorkspaceMemoryDocument above.
type PlatformRoleSummary = {
  id: string;
  name: string;
  is_builtin: boolean;
};

type PlatformRoleDetail = PlatformRoleSummary & {
  contract_text: string;
};

// Secure Credentials Vault Foundation Phase 1 ADR SS5.6: metadata only --
// neither shape has (or may ever have) a field carrying a secret value.
// `migration_ready` is deliberately not part of this UI shape: it is an
// API-only field in Phase 1 (ADR SS14 item 3, operator decision).
type StandardSecretStatus = {
  standard_key: string;
  label: string;
  configured: boolean;
  secret_version: number | null;
  updated_at: string | null;
};

type CustomSecretMetadata = {
  id: string;
  name: string;
  secret_version: number;
  updated_at: string;
};

type WorkspaceSnapshot = {
  generated_at: string;
  project_id: string;
  workspace_id: string;
  project_name: string;
  workspace_name: string;
  lifecycle: ProjectLifecycle;
  memory_document_count: number;
  memory_documents: WorkspaceMemoryDocument[];
  artifact_count: number;
  artifacts: ArtifactReference[];
  active_runtime_sessions: Array<{
    session_id: string;
    project_id: string;
    workspace_id: string;
    agent_id: string;
    provider_id: string;
    status: string;
    created_at: string;
    updated_at: string;
  }>;
};

// Runtime Sessions Concurrency and Live System Panel Foundation Phase 1
// (docs/decisions/runtime-sessions-concurrency-and-live-system-panel-
// foundation-phase1-adr.md SS11): mirrors LiveSystemMetricsResponse
// exactly -- stateless, current-value-only figures, never persisted or
// charted client-side either.
type LiveSystemMetrics = {
  generated_at: string;
  ram: {
    craftcore_used_bytes: number;
    host_used_bytes: number;
    host_total_bytes: number;
  };
  cpu: {
    craftcore_usage_percent: number;
    host_usage_percent: number;
  };
  disk: {
    host_used_bytes: number;
    host_total_bytes: number;
  };
  craftcore_components_unavailable: string[];
};

// User-invoked Orchestrator Foundation Phase 1 (docs/decisions/
// user-invoked-orchestrator-foundation-phase1-adr.md SS4.3): mirrors
// OrchestratorRecommendationResponse exactly -- status is a technical
// classification (ok / agent_error / timeout), never a project-meaning
// Outcome; this endpoint is not a Chat Run.
type OrchestratorRecommendationResult = {
  status: 'ok' | 'agent_error' | 'timeout';
  recommendation: string | null;
  error: string | null;
  agent_id: string;
};

type SnapshotArtifactGroup = {
  filename: string;
  count: number;
  mimeTypes: string[];
  totalSize: number;
};

// Workspace Activity Timeline Foundation Phase 1 (backend, already
// implemented) / UI Foundation Phase 1 (docs/decisions/
// workspace-activity-timeline-ui-foundation-phase1-adr.md): mirrors
// GET /api/workspace-timeline's response exactly. A transient
// presentation DTO, matching apps/server/app/models.py's
// WorkspaceActivity* shapes field-for-field -- never persisted, never a
// frontend domain store (see the UI ADR section 4).
type WorkspaceActivityItem = {
  activity_id: string;
  activity_type: WorkspaceActivityType;
  occurred_at: string;
  source_type: WorkspaceActivitySourceType;
  source_id: string;
  project_id: string;
  workspace_id: string;
  title: string;
  summary: string;
  metadata: Record<string, string | number | null>;
};

type WorkspaceActivityTimelineResponse = {
  project_id: string;
  workspace_id: string;
  generated_at: string;
  entries: WorkspaceActivityItem[];
  source_errors: WorkspaceActivitySourceError[];
};

// Execution History Foundation Phase 1E (docs/decisions/
// execution-history-foundation-phase1e-chat-run-adr.md): mirrors
// apps/server/app/models.py's ChatRunHistoryRecord/ChatRunHistoryListResponse
// field-for-field. Read only by the Workspace Overview Work Result
// projection (docs/decisions/
// workspace-overview-work-result-projection-foundation-adr.md) -- Work
// History itself does not read this yet.
// Chat Run Outcome Foundation Phase 1 (docs/decisions/
// chat-run-outcome-foundation-phase1-adr.md): nullable, Codex-only
// self-declared project Outcome. Null for every non-Codex agent, every
// non-completed run, and every row predating this phase -- never inferred,
// never backfilled.
type ChatRunOutcome =
  | 'resolved'
  | 'no_changes_required'
  | 'clarification_required'
  | 'confirmation_required'
  | 'blocked';

type ChatRunHistoryRecord = {
  run_id: string;
  chat_id: string;
  agent_id: string;
  // PEO Enforcement Foundation (docs/decisions/
  // peo-enforcement-foundation-adr.md SS5.2/SS7): 'waiting_for_human_approval'
  // is a non-terminal interlude -- a run paused at a human-approval
  // boundary. Never rendered as completed or failed.
  status: 'queued' | 'running' | 'waiting_for_human_approval' | 'completed' | 'failed';
  executor_cancelled: boolean | null;
  executor_timed_out: boolean | null;
  error: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  executor_duration_ms: number | null;
  outcome: ChatRunOutcome | null;
  outcome_summary: string | null;
  // Agent Health Durable History Foundation Phase 1 (docs/decisions/
  // agent-health-durable-history-foundation-phase1-adr.md section 4.3):
  // additive projection of chat_runs.executor_interrupted_by_restart. A
  // consumer deriving a failure/timeout count from this record must
  // exclude any row with this set true, exactly as it must already
  // exclude executor_cancelled -- see that ADR section 4.4.
  executor_interrupted_by_restart: boolean | null;
  // Run Completion Contract ADR SS20.1/SS20.2 (docs/decisions/
  // run-completion-contract-adr.md): additive, backend-computed projection.
  // `run_result` is the ONE authoritative reading of how a Run ended --
  // consumers must use it instead of guessing success from
  // `status === 'completed'`. `run_result_legacy` marks a row created before
  // the contract (its run_result is computed from historical fields).
  // Optional only so an older backend response still type-checks.
  terminal_reason?: string | null;
  run_result?: ChatRunResult | null;
  run_result_legacy?: boolean;
  final_report_artifact_id?: string | null;
  completion_notification_state?: string | null;
  completion_contract_version?: number | null;
};

// Run Completion Contract ADR SS5.3/SS21.2: the closed `run_result`
// vocabulary (`completed_unverified` is legacy-only).
type ChatRunResult =
  | 'queued'
  | 'running'
  | 'waiting_for_approval'
  | 'succeeded'
  | 'awaiting_user'
  | 'blocked'
  | 'turn_completed'
  | 'plan_rejected'
  | 'cancelled'
  | 'timed_out'
  | 'interrupted'
  | 'failed'
  | 'completed_unverified';

type ChatRunHistoryListResponse = {
  executions: ChatRunHistoryRecord[];
};

// Execution History Foundation Phase 1F (docs/decisions/
// execution-history-foundation-phase1f-agent-interaction-session-adr.md):
// mirrors apps/server/app/models.py's
// AgentInteractionSessionHistoryRecord/-ListResponse and
// AgentInteractionDecisionHistoryRecord/-ListResponse field-for-field.
type AgentInteractionSessionHistoryRecord = {
  execution_id: string;
  session_id: string;
  project_id: string;
  workspace_id: string;
  agent_id: string;
  status: 'completed' | 'failed' | 'cancelled';
  stop_reason: string | null;
  error: string | null;
  started_at: string;
  completed_at: string;
  duration_ms: number;
};

type AgentInteractionSessionHistoryListResponse = {
  executions: AgentInteractionSessionHistoryRecord[];
};

type AgentInteractionDecisionHistoryRecord = {
  decision_id: string;
  session_id: string;
  request_id: string;
  project_id: string;
  workspace_id: string;
  agent_id: string;
  command: string | null;
  cwd: string | null;
  reason: string | null;
  decision: 'allowed_once' | 'allowed_for_session' | 'rejected';
  decided_at: string;
};

type AgentInteractionDecisionHistoryListResponse = {
  decisions: AgentInteractionDecisionHistoryRecord[];
};

// Workspace Update Proposal Decision History Foundation Frontend Phase 2
// (docs/decisions/workspace-update-proposal-decision-history-foundation-adr.md
// SS9 Phase 2), extended by Decision Episode Completion Phase 1
// (docs/decisions/workspace-update-proposal-decision-episode-completion-phase1-adr.md
// SS8.2): mirrors apps/server/app/models.py's
// WorkspaceUpdateProposalDecisionRecord/-ListResponse field-for-field.
// previous_value/applied_value are typed loosely (not `any`) because the
// backend persists them as JSON-compatible jsonb values, not only strings.
// `decision` is always present in a response record -- never inferred
// from applied_value being null (ADR SS3.12).
type WorkspaceUpdateProposalDecision = 'approved' | 'rejected';

type WorkspaceUpdateProposalDecisionRecord = {
  record_kind: 'workspace_update_proposal_decision';
  decision_id: string;
  project_id: string;
  workspace_id: string;
  proposal_type: 'lifecycle_field_update' | 'milestone_status_update' | 'artifact_milestone_link';
  target_type: 'lifecycle_field' | 'milestone' | 'artifact_milestone_link';
  target_id: string | null;
  target_field: string | null;
  artifact_id: string | null;
  previous_value: unknown;
  applied_value: unknown;
  reason: string;
  chat_id: string;
  message_id: string;
  agent_id: string;
  decided_at: string;
  decision: WorkspaceUpdateProposalDecision;
};

type WorkspaceUpdateProposalDecisionListResponse = {
  decisions: WorkspaceUpdateProposalDecisionRecord[];
};

// Single discriminated union for the Workspace Overview Decisions surface,
// per the ADR's Phase 2 requirement: no simple mixing of unknown objects,
// no type loss, one sorted list. AgentInteractionDecisionHistoryRecord
// carries no record_kind of its own on the backend, so the frontend tags
// it at merge time (combineWorkspaceOverviewDecisions()) with the same
// naming convention the backend already uses for the other member.
type WorkspaceOverviewDecisionEntry =
  | (AgentInteractionDecisionHistoryRecord & { record_kind: 'agent_interaction_decision' })
  | WorkspaceUpdateProposalDecisionRecord;

function combineWorkspaceOverviewDecisions(
  agentInteractionDecisions: AgentInteractionDecisionHistoryRecord[],
  proposalDecisions: WorkspaceUpdateProposalDecisionRecord[],
): WorkspaceOverviewDecisionEntry[] {
  const tagged: WorkspaceOverviewDecisionEntry[] = [
    ...agentInteractionDecisions.map((record) => ({ ...record, record_kind: 'agent_interaction_decision' as const })),
    ...proposalDecisions,
  ];
  return tagged.sort((a, b) => b.decided_at.localeCompare(a.decided_at));
}

function formatWorkspaceUpdateProposalDecisionTarget(entry: WorkspaceUpdateProposalDecisionRecord): string {
  if (entry.target_field) return entry.target_field;
  return entry.target_type.replace(/_/g, ' ');
}

type ToolInfo = {
  id: string;
  name: string;
  category: string;
  description: string;
  capabilities: string[];
  risk: 'read' | 'write';
  status: 'available' | 'not_configured' | 'not_implemented';
  auth_method: string;
  install_instructions: string[];
  auth_instructions: string[];
  notes: string;
};

// Agent Tool Invocation Foundation (docs/decisions/
// agent-tool-invocation-foundation-adr.md SS6): minimal display/audit
// projection embedded on a StoredMessage, the same non-canonical-copy role
// ArtifactReference already has. For an `external` entry this points at the
// created Pending External Operation's id instead of an execution result,
// since none exists yet at declaration time.
type ToolInvocationReference = {
  index: number;
  tool_id: string;
  action: string;
  boundary: 'internal' | 'external' | null;
  status: 'executed' | 'pending_approval' | 'rejected' | 'not_reached';
  detail: string | null;
  result: ToolExecutionResult | null;
  pending_operation_id: string | null;
  // Agent Tool Continuation Lifecycle (docs/decisions/
  // agent-tool-continuation-lifecycle-adr.md SS5.15.1 item 3b): true when
  // this result-bearing tool executed and its result was persisted/shown,
  // but the run's provider does not yet support in-run tool-result
  // continuation, so the agent did not reason over it in this run.
  // Absent/false for every historical message and every fed-back result.
  result_not_fed_back?: boolean;
};

type PendingExternalOperationListResponse = { operations: PendingExternalOperationRecord[] };

type WordPressReadinessResult = {
  state: 'configured' | 'reachable' | 'authenticated' | 'authorized' | 'ready';
  status: 'not_configured' | 'unreachable' | 'authentication_failed' | 'operation_unavailable' | 'timeout' | 'tls_failed' | 'ready';
  message: string;
};

type TelegramBotReadinessResult = {
  state: 'configured' | 'authenticated' | 'ready';
  status: 'not_configured' | 'authentication_failed' | 'unreachable' | 'timeout' | 'tls_failed' | 'ready';
  message: string;
};

// Telegram MTProto Tool Execution Phase 1 (docs/decisions/
// telegram-mtproto-tool-execution-phase1-adr.md SS5.5/SS5.7): mirrors
// apps/server/app/models.py's TelegramMtprotoState/Identity/StatusResult
// field-for-field. Never a ToolExecutionResult -- this Tool registers no
// Tool Invocation Action and has no /run endpoint (ADR SS4/SS5.1).
type TelegramMtprotoState = 'not_configured' | 'authentication_required' | 'code_required' | 'password_required' | 'authenticated' | 'ready';

type TelegramMtprotoIdentity = {
  telegram_user_id: number;
  username: string | null;
  first_name: string | null;
  last_name: string | null;
};

type TelegramMtprotoStatusResult = {
  state: TelegramMtprotoState;
  identity: TelegramMtprotoIdentity | null;
  message: string;
};

type Message = {
  id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  status?: 'streaming' | 'complete' | 'error' | 'cancelled';
  attachments?: AttachmentMetadata[];
  actionable?: boolean;
  artifacts?: ArtifactReference[];
  tool_invocations?: ToolInvocationReference[];
};

type ChatSummary = {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  selected_agent: string;
  title_manually_edited: boolean;
  title_auto_generated: boolean;
  // Chat Workspace Attribution Foundation Phase 1: null for a chat created
  // before this phase (never backfilled). Always set for a chat created
  // from this phase on.
  project_id: string | null;
  workspace_id: string | null;
  // Managed Chat Agent Model + Reasoning Selection ADR section 7: `null`
  // means Provider Default -- never a concrete model identity.
  selected_model: string | null;
  selected_reasoning_effort: string | null;
};

// Managed Chat Agent Model + Reasoning Selection ADR section 14: the
// canonical, backend-owned Model Catalog contract.
type ModelCatalogEntry = {
  model_id: string;
  display_name: string;
  selectable: boolean;
  supported_reasoning_effort_values: string[];
  default_reasoning_effort: string | null;
  availability_status: 'available' | 'unavailable' | 'deprecated' | 'unknown';
  discovery_source: string;
  last_known_good: boolean;
};

type ProviderModelCatalog = {
  provider_id: string;
  models: ModelCatalogEntry[];
  refreshed_at: string | null;
  last_refresh_attempted_at: string | null;
  last_refresh_succeeded_at: string | null;
  last_refresh_error: string | null;
};

const MODEL_SELECTION_SUPPORTED_AGENT_IDS = new Set(['codex', 'claude_code', 'qwen_code', 'gemini_cli']);

type ChatRunResponse = {
  run_id: string;
  request_id: string;
  chat_id: string;
  // PEO Enforcement Foundation SS5.26: 'waiting_for_human_approval' is
  // non-terminal -- waitForChatRun() neither returns nor throws on it.
  status: 'queued' | 'running' | 'waiting_for_human_approval' | 'completed' | 'failed';
  // Artifact Inputs Foundation Phase 1 (Codex): non-persistent, immediate
  // feedback only -- today used solely for the fixed "Codex did not receive
  // the selected Artifacts" warning. Never a chat message, never stored.
  warnings?: string[];
};

const MAX_PENDING_ARTIFACT_INPUTS = 10;

// Diagnostics Foundation backend EventBus record (GET /api/events,
// DiagnosticsEvent in models.py). subject_type/event_type stay plain
// strings on purpose -- the backend treats them as free-form, not an
// enum, so new producers can add values without a frontend change.
type BackendDiagnosticsEvent = {
  event_id: string;
  subject_type: string;
  subject_id: string;
  event_type: string;
  occurred_at: string;
  payload: Record<string, unknown> | null;
};

type DiagnosticsTimelineFilter = 'all' | 'chat_run' | 'terminal_session' | 'failed';

type ChatRunStatus = ChatRunResponse & {
  assistant_message_id: string | null;
  error: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  // Chat Execution Timeout Policy (see chat_execution_timeout.py): set
  // whenever the run's own agent runner killed its process after
  // executor_timeout_seconds -- lets the UI show a timeout-specific
  // message instead of a generic failure.
  executor_timed_out?: boolean;
  executor_timeout_seconds?: number | null;
  // Chat Run Cancellation Foundation Phase 1: set when this run ended
  // because a user clicked Stop (see cancel_chat_run() in main.py) --
  // lets the UI render a truthful cancellation result instead of an
  // ordinary run failure, the same distinction executor_timed_out already
  // makes for timeouts.
  executor_cancelled?: boolean | null;
  // Chat Run Executor Failure Lifecycle Consistency Foundation Phase 1:
  // the backend (ChatRunStatusResponse, models.py) already sends these
  // fields for every run; this type previously omitted them, which is
  // why waitForChatRun() could not distinguish an ordinary executor
  // failure from any other failed run. Narrow, additive type extension
  // only -- no new endpoint.
  //
  // executor_error itself (ChatRunStatusResponse.executor_error) is
  // deliberately NOT declared here: a later independent review found
  // that surfacing it to the transcript risked exposing raw
  // stderr/stdout/provider-internal text and could defeat friendly
  // rate-limit/quota sanitization. It has no other consumer in this
  // phase, so the type is intentionally not carried into the frontend
  // at all -- see waitForChatRun()'s failed-run throw below, which uses
  // only run.error/run.failure_reason.
  working_tree_changed?: boolean | null;
  changed_after_failure?: boolean | null;
  // Independent-review correction: narrow backend response projection
  // (ChatRunStatusResponse.failure_reason, models.py) of the same stable
  // EventBus reason string. Only ever 'executor_error' today; null for
  // timeout/cancellation (already identified by executor_timed_out/
  // executor_cancelled above) and for UnsupportedChatAgentError/other
  // outer exceptions (which have no reason at all). This is the
  // authoritative signal for whether a failed run is an ADR executor
  // failure -- never inferred from message text.
  failure_reason?: string | null;
  // Run Completion Contract ADR SS20.1: same additive projection as on
  // ChatRunHistoryRecord (the live status response also carries the
  // provider's own outcome claim now).
  terminal_reason?: string | null;
  run_result?: ChatRunResult | null;
  run_result_legacy?: boolean;
  final_report_artifact_id?: string | null;
  completion_notification_state?: string | null;
  completion_contract_version?: number | null;
  outcome?: ChatRunOutcome | null;
  outcome_summary?: string | null;
};

// First-Run Guidance Foundation Phase 1 (ADR SS6): the five precedence
// tiers, evaluated in fixed order by chatComposerGuidance below. At most
// one variant is ever active; `undefined` means Chat is fully usable and
// no guidance is shown. `kind` exists so callers can special-case a tier
// (e.g. surfacing it inside the empty-chat-state) without string-matching
// `message`.
type ChatComposerGuidance =
  | { kind: 'no_workspace'; message: string }
  | { kind: 'agents_loading'; message: string }
  | { kind: 'no_chat_capable_agent'; message: string }
  | { kind: 'console_only_agent'; message: string }
  | { kind: 'no_agent_selected'; message: string };

// First-Run Guidance Foundation Phase 1 (ADR SS7): transient, render-only
// live status for the one Chat Run currently in flight (sendPrompt() only
// ever has one outstanding call at a time, gated by isSending). Never
// written into Message.content, never persisted, never sent to the
// backend -- discarded the moment sendPrompt()'s finally block runs.
// anchorTimestampMs is the epoch-ms parse of ChatRunStatus.created_at
// (while queued) or .started_at (while running); elapsed time is derived
// from it client-side, independent of the poll cadence.
type ActiveChatRunStatus = {
  runId: string;
  agentLabel: string;
  // PEO Enforcement Foundation SS5.26: 'waiting_for_human_approval' keeps
  // the run visible as an active, non-terminal execution while it is
  // paused at a human-approval boundary.
  status: 'queued' | 'running' | 'waiting_for_human_approval';
  anchorTimestampMs: number;
};

type AgentInfo = {
  id: string;
  name: string;
  status: string;
  installed: boolean;
  authenticated: boolean;
  auth_type: string;
  default_model: string;
  is_default: boolean;
  last_check: string | null;
  discovery_supported: boolean;
  selectable: boolean;
  runtime_available: boolean;
  providers?: AgentProviderInfo[];
};

// Single, reused definition of "ready" -- the exact predicate readyAgents
// (below) already used, extracted so the pre-Chat draft's own Agent
// readiness check (Model Selection Persistence, Implementation Review
// correction, Blocker 2) can never silently diverge into a second,
// contradictory notion of readiness.
function isReadyAgent(agent: AgentInfo): boolean {
  return agent.installed && agent.authenticated && agent.status === 'ready';
}

type AgentProviderInfo = {
  id: string;
  name: string;
  auth_required: boolean;
  configured: boolean;
  authenticated: boolean;
  runtime_type: string;
  execution_supported: boolean;
  terminal_supported: boolean;
  supported_models: string[];
  endpoint: string | null;
  notes: string;
  auth_method: string;
  install_instructions: string[];
  auth_instructions: string[];
  runtime_available: boolean;
  readiness: AgentProviderReadiness;
  auth: AgentProviderAuth;
  runtime: AgentProviderRuntime;
  surfaces: AgentProviderSurfaces;
};

type AgentProviderReadiness = {
  state: string;
  label: string;
  description: string;
};

type AgentProviderAuth = {
  required: boolean;
  configured: boolean;
  authenticated: boolean;
  state: string;
};

type AgentProviderRuntime = {
  type: string;
  connected: boolean;
  execution_supported: boolean;
  terminal_supported: boolean;
  runtime_available: boolean;
};

type AgentProviderSurfaces = {
  selectable_chat: boolean;
  selectable_terminal: boolean;
};

type AgentDiscoveryResult = {
  agent_id: string;
  status: string;
  installed: boolean;
  discovery_supported: boolean;
  executable: string | null;
  version: string | null;
  checked_at: string;
  message: string;
  error: string | null;
};

type AgentCheckState = {
  isChecking: boolean;
  result?: AgentDiscoveryResult;
  error?: string;
};

type AgentAvailability = {
  label: string;
  summary: string;
  nextStep: string;
  checklist: string[];
  actionHelp: string;
  isReady: boolean;
};

type AgentReadiness = {
  installed: boolean;
  authenticated: boolean;
  runtimeStatus: string;
  lastChecked: string | null;
  availability: AgentAvailability;
};

type AgentHealthSnapshotEntry = {
  agent_id: string;
  agent_name: string;
  health_state: AgentHealthState;
  failures: number;
  timeouts: number;
  runtime_sessions: number;
  audit_warnings: number;
};

type UnifiedDiagnosticsExport = {
  export_version: 1;
  exported_at: string;
  notes: string[];
  frontend_debug_logs: DiagnosticsEvent[];
  backend_events: BackendDiagnosticsEvent[];
  agent_health_snapshot: AgentHealthSnapshotEntry[];
};

type StoredChatMessage = {
  id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  created_at: string;
  attachments: AttachmentMetadata[];
  actionable?: boolean;
  artifacts?: ArtifactReference[];
  tool_invocations?: ToolInvocationReference[];
};

type LifecycleFieldUpdateProposal = {
  proposalType: 'lifecycle_field_update';
  targetField: 'architecture_notes';
  proposedValue: string;
  reason: string;
};

// Agent-Proposed Artifact->Milestone Link Foundation Phase 1 (see
// docs/decisions/agent-proposed-artifact-milestone-link-foundation-phase1-adr.md
// SS6): the model-owned proposal fields only -- proposal_type, milestone_id,
// optional reason. Deliberately has no artifact_id/project_id/workspace_id/
// message_id/run_id field: the model can never supply Artifact or ownership
// identity (ADR SS7-SS8). Trusted resolution data (which Artifact, which
// Milestone, current linkage) is computed separately by
// resolveArtifactMilestoneLinkProposal() from application state -- never
// stored on, or read from, this parsed model output.
type ArtifactMilestoneLinkProposal = {
  proposalType: 'artifact_milestone_link';
  milestoneId: string;
  reason: string;
};

// Milestone Status Update Proposal Foundation Phase 1 (see
// docs/decisions/milestone-status-update-proposal-foundation-phase1-adr.md
// SS3, SS6): the model-owned proposal fields only -- proposal_type,
// milestone_id, proposed_status, optional reason. Deliberately has no
// resolution/current-state field: whether milestone_id still exists, and
// its current title/description/notes, is not part of this type or this
// commit -- trusted resolution against application state is a separate,
// later concern (ADR SS6, SS8), mirroring how ArtifactMilestoneLinkProposal
// never carries resolved Artifact/Milestone state either.
type MilestoneStatusUpdateProposal = {
  proposalType: 'milestone_status_update';
  milestoneId: string;
  // Project Plan Consistency Foundation Phase 1 ADR SS5.6: narrowed from
  // `string` -- an agent-proposed value outside {"planned", "completed"}
  // is rejected at parse time below, exactly like every other structural
  // shape violation this parser already rejects.
  proposedStatus: MilestoneStatus;
  reason: string;
};

type WorkspaceUpdateProposal =
  | LifecycleFieldUpdateProposal
  | ArtifactMilestoneLinkProposal
  | MilestoneStatusUpdateProposal;

// Trusted, server/state-derived resolution for an artifact_milestone_link
// proposal -- computed fresh on every render (and again, independently,
// immediately before mutation) from message.artifacts, the current
// selectedProject, and the current artifactMilestoneLinks map. Never
// derived from, or influenced by, the parsed model proposal's own text
// beyond milestoneId (ADR SS7 identity contract).
type ArtifactMilestoneLinkProposalResolution =
  | { kind: 'no_project' }
  | { kind: 'no_artifact' }
  // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
  // Phase 1: `candidates` carries the full, durable candidate set
  // (message.artifacts) so the card can render a selector -- previously
  // only `count` was kept and every candidate was discarded.
  | { kind: 'ambiguous_artifacts'; count: number; candidates: ArtifactReference[] }
  | { kind: 'unknown_milestone' }
  | { kind: 'link_state_unavailable' }
  | {
      kind: 'ready';
      artifact: ArtifactReference;
      milestone: ProjectMilestone;
      currentLink: ArtifactMilestoneLink | undefined;
      alreadyLinkedToProposedMilestone: boolean;
    };

// Decision Episode Completion Phase 1 (ADR SS13): 'conflict' means the
// claim request succeeded but the persisted decision differs from what
// this caller attempted -- never a failed request, never collapsed into
// 'error'. 'mutation_failed' is Approve-only: the claim durably succeeded
// as "approved" but the subsequent Workspace mutation failed; the
// decision itself is unaffected, only its application needs retrying.
type WorkspaceUpdateProposalStatus =
  | 'pending'
  | 'approved'
  | 'rejected'
  | 'error'
  | 'conflict'
  | 'mutation_failed';

type ArtifactMilestoneProposalStatus = WorkspaceUpdateProposalStatus;

// Durable Decision Hydration Phase 1 (docs/decisions/
// workspace-update-proposal-durable-decision-hydration-phase1-adr.md
// SS11): independent of any individual proposal's own status above --
// this is what the frontend currently knows about the durable decision
// history of the *active Chat as a whole*. 'ready' with no matching
// record for a given message means "confidently unresolved"; 'failed'
// means "unknown" -- the two must never render identically (ADR SS11
// HIGH 1 correction). Held as a single scalar, not a per-Chat map,
// mirroring how `messages`/`isLoadingMessages` are themselves already
// single, not multi-Chat, state.
type ChatDecisionHydrationStatus =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'ready' }
  | { kind: 'failed'; reason: 'network' | 'ownership' | 'overflow' | 'malformed' | 'server_error' };

// Trusted, server/state-derived resolution for a milestone_status_update
// proposal -- computed fresh on every render (and again, independently,
// immediately before mutation) from selectedProject.lifecycle.milestones
// only. Never derived from, or influenced by, the parsed model proposal's
// own text beyond milestoneId (ADR SS6 identity contract) -- mirrors
// ArtifactMilestoneLinkProposalResolution's shape exactly, narrowed to
// what this proposal type actually needs (no Artifact/link concerns).
type MilestoneStatusUpdateProposalResolution =
  | { kind: 'no_project' }
  | { kind: 'unknown_milestone' }
  | { kind: 'ready'; milestone: ProjectMilestone; alreadyAtProposedStatus: boolean };

type MilestoneStatusUpdateProposalStatus = WorkspaceUpdateProposalStatus;

// CraftCore MVP Demo Experience Phase 1: mirrors
// ArtifactMilestoneProposalStatus/MilestoneStatusUpdateProposalStatus above
// exactly -- purely local UI state, keyed by the owning assistant message's
// id, never persisted, no new backend model.
type LifecycleFieldUpdateProposalStatus = WorkspaceUpdateProposalStatus;

type ViteHotContext = {
  on: (event: string, callback: () => void) => void;
  off: (event: string, callback: () => void) => void;
};

class AttachmentUploadError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'AttachmentUploadError';
  }
}

class ChatRequestError extends Error {
  // Set when this specific failure was a Chat Execution Timeout (see
  // ChatRunStatus.executor_timed_out) so the UI can render it distinctly
  // from an ordinary run failure, instead of only the composer-area
  // error banner every other ChatRequestError gets.
  isTimeout: boolean;
  // Chat Run Cancellation Foundation Phase 1: set when this run ended
  // because of a user-initiated Stop (see ChatRunStatus.executor_cancelled),
  // mirroring isTimeout's own distinction -- mutually exclusive with
  // isTimeout in practice, since the backend only ever settles a run into
  // one terminal outcome.
  isCancelled: boolean;
  // Chat Run Executor Failure Lifecycle Consistency Foundation Phase 1
  // (independent-review correction): set only when the backend's own
  // ChatRunStatus.failure_reason === 'executor_error' -- the narrow,
  // stable contract that identifies exactly Path A (result.error) and
  // Path B (a directly-raised executor exception), never
  // UnsupportedChatAgentError, other outer backend exceptions, timeout,
  // or cancellation (each of those already has its own dedicated
  // handling/flag and must not additionally match this one). This is a
  // structural check against a typed backend field, never inferred by
  // parsing message text. The synthesized-transcript-message branch
  // below applies only when this is true.
  isExecutorFailure: boolean;
  // Set when the failed run's own diagnostics report the working tree
  // changed before the executor failed (see
  // ChatRunStatus.changed_after_failure) -- lets the synthesized
  // transcript message below append an explicit manual-review warning,
  // read from this structured field rather than parsed out of message
  // text.
  changedAfterFailure: boolean;
  // Chat-scoped Run Error Notifications ADR SS8.2: set only for a terminal,
  // non-cancelled failed Run. Such an error is shown by the Run failure
  // notification, not by the transient composer banner.
  isTerminalRunFailure: boolean;

  constructor(
    message: string,
    options?: {
      isTimeout?: boolean;
      isCancelled?: boolean;
      isExecutorFailure?: boolean;
      changedAfterFailure?: boolean;
      isTerminalRunFailure?: boolean;
    },
  ) {
    super(message);
    this.name = 'ChatRequestError';
    this.isTimeout = options?.isTimeout ?? false;
    this.isCancelled = options?.isCancelled ?? false;
    this.isExecutorFailure = options?.isExecutorFailure ?? false;
    this.changedAfterFailure = options?.changedAfterFailure ?? false;
    this.isTerminalRunFailure = options?.isTerminalRunFailure ?? false;
  }
}

class CreateChatError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'CreateChatError';
  }
}

const apiBase = '';
const chatRequestTimeoutMs = 210000;
const attachmentUploadTimeoutMs = 60000;
const chatRunPollIntervalMs = 1500;
const workspaceActions = [
  {
    label: 'Snapshot',
    action: 'snapshot',
    title: 'Open a read-only Workspace Context Snapshot.',
  },
  {
    label: 'Work History',
    action: 'activity',
    title: 'Open the read-only Work History log.',
  },
  {
    label: 'Tools',
    action: 'tools',
    title: 'Open the read-only Tool Registry.',
  },
  {
    label: 'Pending Operations',
    action: 'pendingOperations',
    title: 'Review and Approve/Reject external-boundary Tool actions your agent has prepared.',
  },
  {
    label: 'Artifacts',
    action: 'artifacts',
    title: 'Open the complete Workspace Artifact inventory.',
  },
  {
    label: 'Files',
    action: 'files',
    title: 'Browse and manually clean up the ordinary working files of this Workspace.',
  },
] as const;
// First-Run Guidance Foundation Phase 1 (ADR SS8), narrowed by UI Cleanup:
// Post-MVP Utilities & Right Panel Cleanup -- the former "Post-MVP
// utilities" prompt-macro group (Server Setup, Code Analysis) was removed
// as obsolete presentation-only shortcuts with no backend/Target Registry
// connection; workspaceActions now holds only the read-only "Workspace
// information" overlay entries. Architecture Plan and Project Plan
// (Project Workflow Entry Points -- MVP Integration Foundation,
// docs/decisions/project-workflow-entry-points-mvp-integration-foundation-
// adr.md SS4.2/SS4.3) were removed from this array earlier: their prompt is
// no longer a static string, so they are rendered directly in the Project
// workflow group below via composeArchitecturePlanPrompt/
// composeProjectPlanPrompt instead of this generic array mechanism.
const workspaceOverlayActions = workspaceActions;

// Project Workflow Entry Points -- MVP Integration Foundation (docs/decisions/
// project-workflow-entry-points-mvp-integration-foundation-adr.md SS4.2/SS4.3),
// as revised by Project Workflow Product Model Clarification (docs/decisions/
// project-workflow-product-model-clarification-adr.md SS5.3/SS5.4/SS9):
// Architecture Plan/Project Plan compose a Chat prompt from the project's
// already-saved ProjectLifecycle state (the same state Project View's editor
// reads/writes), never from unsaved lifecycleForm/milestoneForms drafts.
// Composition is pure and client-side only -- no new backend endpoint, field,
// or persistence. The composed text is still plain editable composer text
// (applyWorkspaceAction's existing contract, reused unchanged): it only
// prepares the prompt, it is never auto-sent. Only the *trigger* moved --
// from the primary composer row directly, to an explicit "Use as Chat
// context" action inside Project View's Architecture Plan/Project Plan
// sections.
const PROJECT_WORKFLOW_PROMPT_MAX_LENGTH = 4000;
const PROJECT_WORKFLOW_PROMPT_TRUNCATION_SUFFIX =
  '\n\n[Truncated: additional recorded content was cut to keep this prompt a reasonable length.]';

// ADR SS4.2's required "must exist, exact bound is an implementation detail"
// discipline, mirroring the tail-cut-and-mark pattern Orchestrator Phase 1
// already established server-side (truncate_orchestrator_recommendation,
// apps/server/app/orchestrator_recommendation.py) rather than reusing
// Outcome's discard-on-overflow behavior, which that same ADR rejected as
// the wrong pattern for multi-sentence text.
function truncateComposedPrompt(text: string): string {
  if (text.length <= PROJECT_WORKFLOW_PROMPT_MAX_LENGTH) return text;
  const cut = PROJECT_WORKFLOW_PROMPT_MAX_LENGTH - PROJECT_WORKFLOW_PROMPT_TRUNCATION_SUFFIX.length;
  return text.slice(0, Math.max(cut, 0)) + PROJECT_WORKFLOW_PROMPT_TRUNCATION_SUFFIX;
}

function composeArchitecturePlanPrompt(lifecycle: ProjectLifecycle | undefined): string {
  const goal = lifecycle?.goal.trim() ?? '';
  const architectureNotes = lifecycle?.architecture_notes.trim() ?? '';

  // ADR SS4.2: an honest empty state, matching the existing
  // "This project hasn't been described yet." pattern already used in
  // WorkspaceOverviewOverlay, instead of silently falling back to the old
  // generic instruction text.
  if (!goal && !architectureNotes) {
    return (
      "This project's Goal and Architecture Notes haven't been described yet. " +
      'Help me start the Architecture Plan for this project: propose main modules, ' +
      'ownership boundaries, and risks, and suggest what to record as the Goal and ' +
      'Architecture Notes.'
    );
  }

  const sections = [
    'Continue the Architecture Plan for this project using its current recorded state.',
    `Goal:\n${goal || 'Not recorded yet.'}`,
    `Architecture Notes:\n${architectureNotes || 'Not recorded yet.'}`,
    'Review this state, then refine or extend the architecture: main modules, ownership ' +
      'boundaries, and risks.',
  ];

  return truncateComposedPrompt(sections.join('\n\n'));
}

// Project Plan Consistency Foundation Phase 1 (docs/decisions/
// project-plan-consistency-foundation-phase1-adr.md SS5.3/SS5.7): Current
// Stage is now a reference to a Milestone id, never stored text -- resolved
// fresh against the Project's own `milestones` at every render/compose
// site, never denormalized into a separately stored title. An unresolved
// id (unset, or a legacy value that never was a real id) resolves to ''.
function resolveCurrentStageTitle(lifecycle: ProjectLifecycle | undefined): string {
  const id = lifecycle?.current_stage_milestone_id;
  if (!id) return '';
  return lifecycle?.milestones.find((milestone) => milestone.id === id)?.title.trim() ?? '';
}

// Project Workflow Product Model Clarification (docs/decisions/
// project-workflow-product-model-clarification-adr.md SS5.2): `goal` is
// promoted to shared context for both Planning views -- Project Plan now
// reads it too, closing the asymmetry Discovery recorded (Architecture
// Plan already read `goal`; Project Plan never did).
function composeProjectPlanPrompt(lifecycle: ProjectLifecycle | undefined): string {
  const goal = lifecycle?.goal.trim() ?? '';
  const milestones = lifecycle?.milestones ?? [];
  const currentStage = resolveCurrentStageTitle(lifecycle);
  const progress = lifecycle?.progress.trim() ?? '';
  const status = lifecycle?.status.trim() ?? '';

  // ADR SS5.4: `progress` is now always a non-empty derived value ("No
  // milestones yet" or "N/M"), so it can no longer serve as an "is this
  // empty?" signal the way free-text progress once could -- `milestones.
  // length === 0` is the actual, already-authoritative source for that,
  // and progress is dropped from this guard rather than kept as dead,
  // permanently-false redundancy.
  if (!goal && milestones.length === 0 && !currentStage) {
    return (
      "This project's plan hasn't been described yet. Help me start the Project Plan for " +
      'this project: propose milestones, phases, checks, and acceptance criteria.'
    );
  }

  const milestoneLines =
    milestones.length > 0
      ? milestones.map((milestone) => `- ${milestone.title} (${milestone.status})`).join('\n')
      : 'No milestones recorded yet.';

  const sections = [
    'Continue the Project Plan for this project using its current recorded state.',
    `Goal:\n${goal || 'Not recorded yet.'}`,
    `Current stage: ${currentStage || 'Not recorded yet.'}`,
    `Progress: ${progress || 'Not recorded yet.'}`,
    `Status: ${status || 'Not recorded yet.'}`,
    `Milestones (existing list order):\n${milestoneLines}`,
    'Review this state, then refine or extend the plan: milestones, phases, checks, and ' +
      'acceptance criteria.',
  ];

  return truncateComposedPrompt(sections.join('\n\n'));
}
const emptyLifecycle: ProjectLifecycle = {
  goal: '',
  architecture_notes: '',
  current_stage_milestone_id: '',
  progress: 'No milestones yet',
  status: 'active',
  milestones: [],
};

const emptyLifecycleForm: LifecycleFormState = {
  goal: '',
  architecture_notes: '',
  current_stage_milestone_id: '',
};

const emptyMilestoneForm: MilestoneFormState = {
  title: '',
  description: '',
  status: 'planned',
  notes: '',
};

const uiSessionKeys = {
  agentsOpen: 'ai-dev-console:agents-open',
  debugMode: 'ai-dev-console:debug-mode',
  selectedChatId: 'ai-dev-console:selected-chat-id',
  // Execution Safety State Foundation Phase 1A: identifies a possibly still-
  // running execution across a reload of this same tab, so it can be
  // reconciled and offered as an explicit Resume/Cancel decision -- never
  // auto-reconnected. Deliberately sessionStorage, not localStorage: it
  // must not survive closing the tab or leak across devices.
  terminalSessionId: 'ai-dev-console:terminal-session-id',
  // Runtime Sessions Concurrency and Live System Panel Foundation Phase 1
  // ADR SS9: the exact project_id/workspace_id this tab's own
  // terminalSessionId was created/resumed under -- the authoritative
  // ownership identity POST .../terminate now requires. Deliberately not
  // re-derived from "currently selected" project/workspace at Stop time:
  // Stop can be triggered by the same effect that just changed the
  // selection (Project/Workspace switch resets selectedChatId, which
  // triggers the chat-switch Stop effect), so by the time Stop's own
  // terminate call runs, "currently selected" may already be the NEW
  // project/workspace, not the one this session actually belongs to.
  terminalSessionProjectId: 'ai-dev-console:terminal-session-project-id',
  terminalSessionWorkspaceId: 'ai-dev-console:terminal-session-workspace-id',
  agentInteractionSessionId: 'ai-dev-console:agent-interaction-session-id',
  // Implementation Review correction (6th round), Must Fix 1: identifies
  // a backend Runtime session whose authoritative termination could not
  // be confirmed, so a reload/close-reopen of this same tab does not
  // discard the only remaining frontend tracking of it. Same
  // sessionStorage rationale as terminalSessionId above -- never survives
  // closing the tab, never leaks across devices. Stores only the plain
  // OrphanRuntimeSessionInfo shape (sessionId/agentId/providerId); the
  // lifecycle generation is never persisted -- it is re-claimed fresh by
  // the reconciliation effect below, since a generation number from a
  // previous page load is meaningless to a freshly mounted
  // terminalLifecycleRef.
  pendingOrphanRuntimeSession: 'ai-dev-console:pending-orphan-runtime-session',
  // Model Selection Persistence: the pre-Chat composer draft (Agent + Model
  // + Reasoning chosen before a real Chat exists) -- one coherent JSON
  // record, not three independent keys, so Agent/Model/Reasoning can never
  // be restored as an incoherent mix from separate reads/writes. Same
  // sessionStorage rationale as selectedChatId below: must survive F5, must
  // not survive closing the tab, must never leak across devices. Once a
  // real Chat exists, the Chat's own selected_agent/selected_model/
  // selected_reasoning_effort (backend, Chat-scoped) remain the sole source
  // of truth -- this key only ever backs the pre-Chat draft.
  nextChatSelection: 'ai-dev-console:next-chat-selection',
};

// Persist Last Selected Project: unlike uiSessionKeys above, these two must
// survive closing the tab/browser, not just a reload -- deliberately
// localStorage, not sessionStorage, so the operator's last explicit
// Project/Workspace choice is still there on the next open. loadProjects()'s
// existing fallback-to-first-Project logic is unchanged by this: it already
// treats an absent/invalid persisted id the same way, regardless of which
// storage backend produced that absence.
const uiPersistentKeys = {
  selectedProjectId: 'ai-dev-console:selected-project-id',
  selectedWorkspaceId: 'ai-dev-console:selected-workspace-id',
};

function readSessionValue(key: string) {
  try {
    return window.sessionStorage.getItem(key) ?? '';
  } catch {
    return '';
  }
}

function writeSessionValue(key: string, value: string) {
  try {
    if (value) {
      window.sessionStorage.setItem(key, value);
      return;
    }

    window.sessionStorage.removeItem(key);
  } catch {
    // Session storage is only a best-effort UI state cache.
  }
}

function readPersistentValue(key: string) {
  try {
    return window.localStorage.getItem(key) ?? '';
  } catch {
    return '';
  }
}

function writePersistentValue(key: string, value: string) {
  try {
    if (value) {
      window.localStorage.setItem(key, value);
      return;
    }

    window.localStorage.removeItem(key);
  } catch {
    // Persistent storage is only a best-effort UI state cache.
  }
}

function readSessionFlag(key: string) {
  return readSessionValue(key) === 'true';
}

// Model Selection Persistence: the pre-Chat draft's own shape -- '' means
// "not chosen" for every field, mirroring nextChatModel/
// nextChatReasoningEffort's existing in-memory sentinel exactly (never the
// literal strings "null"/"undefined").
type NextChatSelection = { agentId: string; model: string; reasoningEffort: string };

const emptyNextChatSelection: NextChatSelection = { agentId: '', model: '', reasoningEffort: '' };

// Reads and validates the persisted pre-Chat draft, failing safely back to
// the empty draft for anything absent, malformed, or internally incoherent
// -- an absent/empty Agent invalidates the whole draft (a Model/Reasoning
// choice can never outlive its own Agent), and an absent/empty Model
// invalidates any persisted Reasoning value (Managed Chat Agent Model +
// Reasoning Selection ADR section 7: explicit reasoning/effort requires an
// explicit concrete model). Never throws.
function readPersistedNextChatSelection(): NextChatSelection {
  const raw = readSessionValue(uiSessionKeys.nextChatSelection);
  if (!raw) return emptyNextChatSelection;

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return emptyNextChatSelection;
  }
  if (!parsed || typeof parsed !== 'object') return emptyNextChatSelection;

  const record = parsed as Record<string, unknown>;
  const agentId = typeof record.agentId === 'string' ? record.agentId : '';
  if (!agentId) return emptyNextChatSelection;
  const model = typeof record.model === 'string' ? record.model : '';
  if (!model) return { agentId, model: '', reasoningEffort: '' };
  const reasoningEffort = typeof record.reasoningEffort === 'string' ? record.reasoningEffort : '';
  return { agentId, model, reasoningEffort };
}

function writePersistedNextChatSelection(selection: NextChatSelection) {
  if (!selection.agentId) {
    writeSessionValue(uiSessionKeys.nextChatSelection, '');
    return;
  }
  writeSessionValue(uiSessionKeys.nextChatSelection, JSON.stringify(selection));
}

function publishPlatformSelection(projectId: string, workspaceId: string) {
  // CraftCore MCP Integration Phase 9 ADR SS5.1/SS5.3/SS5.6: makes the
  // already-existing selectedProjectId/selectedWorkspaceId choice visible
  // to the MCP adapter via PlatformSelectionStore. Fire-and-forget, the
  // same discipline writePersistentValue()/writeSessionValue() already use
  // for their own storage writes -- this store is an additional,
  // best-effort visibility layer over the same selection, never its
  // source of truth, so a failed publish must never block or roll back
  // local React state.
  if (!projectId || !workspaceId) return;
  fetch(`${apiBase}/api/platform-selection`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id: projectId, workspace_id: workspaceId }),
  }).catch(() => {
    // Best-effort MCP visibility only -- never surfaced to the user.
  });
}

function getNavigationDiagnostics() {
  const viteMeta = import.meta as ImportMeta & { env?: { DEV?: boolean }; hot?: ViteHotContext };
  const navigation = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined;
  return {
    url: window.location.href,
    navigationType: navigation?.type ?? 'unknown',
    documentWasDiscarded: (document as Document & { wasDiscarded?: boolean }).wasDiscarded ?? false,
    visibilityState: document.visibilityState,
    isSecureContext: window.isSecureContext,
    isViteDev: Boolean(viteMeta.env?.DEV),
    hasViteHmr: Boolean(viteMeta.hot),
  };
}

function createId() {
  if (globalThis.crypto?.randomUUID) {
    return globalThis.crypto.randomUUID();
  }

  return `id-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

function wait(ms: number) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function normalizeLifecycle(lifecycle?: Partial<ProjectLifecycle>): ProjectLifecycle {
  return {
    ...emptyLifecycle,
    ...lifecycle,
    milestones: Array.isArray(lifecycle?.milestones)
      ? lifecycle.milestones.map((milestone) => ({
          id: String(milestone.id),
          title: milestone.title ?? '',
          description: milestone.description ?? '',
          status: milestone.status ?? 'planned',
          notes: milestone.notes ?? '',
        }))
      : [],
  };
}

function normalizeProject(project: Project): Project {
  return {
    ...project,
    lifecycle: normalizeLifecycle(project.lifecycle),
  };
}

// Project Workflow Product Model Clarification (docs/decisions/
// project-workflow-product-model-clarification-adr.md SS5.7): the right
// panel's Quick Overview shows a short Goal excerpt only, never the full
// text -- this never edits `goal`, only shortens it for display.
const QUICK_OVERVIEW_GOAL_EXCERPT_MAX_LENGTH = 160;

function summarizeQuickOverviewGoal(goal: string): string {
  const trimmed = goal.trim();
  if (!trimmed) return 'Not recorded yet.';
  if (trimmed.length <= QUICK_OVERVIEW_GOAL_EXCERPT_MAX_LENGTH) return trimmed;
  return `${trimmed.slice(0, QUICK_OVERVIEW_GOAL_EXCERPT_MAX_LENGTH).trimEnd()}…`;
}

function lifecycleToForm(lifecycle?: ProjectLifecycle): LifecycleFormState {
  const normalized = normalizeLifecycle(lifecycle);
  // Mirrors openMilestoneLinkSelector()'s exact "unknown milestone_id"
  // safety net: only carry a current_stage_milestone_id into the editable
  // draft if it actually matches a currently-loaded Milestone. Otherwise a
  // deleted/foreign/stale id would leave the <select> below with no
  // matching <option> selected while still silently submitting that
  // invalid id on Save.
  const currentStageMilestoneId = normalized.milestones.some(
    (milestone) => milestone.id === normalized.current_stage_milestone_id,
  )
    ? normalized.current_stage_milestone_id
    : '';
  return {
    goal: normalized.goal,
    architecture_notes: normalized.architecture_notes,
    current_stage_milestone_id: currentStageMilestoneId,
  };
}

// ADR SS5.2: a Milestone whose *stored* status is a legacy non-conforming
// value must default to "Planned" in the structured control -- never
// crash, never a blank/invalid selection, never a third visible state.
// Mirrors the backend's own normalization rule exactly (`_is_completed_status`
// in models.py): only the literal "completed" ever counts as completed.
function normalizeMilestoneStatusForForm(status: string): MilestoneStatus {
  return status === 'completed' ? 'completed' : 'planned';
}

function milestoneToForm(milestone: ProjectMilestone): MilestoneFormState {
  return {
    title: milestone.title,
    description: milestone.description,
    status: normalizeMilestoneStatusForForm(milestone.status),
    notes: milestone.notes,
  };
}

function milestonesToForms(milestones: ProjectMilestone[]) {
  return Object.fromEntries(milestones.map((milestone) => [milestone.id, milestoneToForm(milestone)]));
}

// Live System panel (docs/decisions/runtime-sessions-concurrency-and-
// live-system-panel-foundation-phase1-adr.md SS11): RAM/Disk figures are
// host/CraftCore-scale (typically GB), unlike formatFileSize()'s
// KB/MB-scale artifact sizes -- a separate formatter rather than
// widening that one's unrelated range.
function formatLiveSystemBytes(bytes: number): string {
  const gib = bytes / (1024 * 1024 * 1024);
  if (gib >= 1) return `${gib.toFixed(1)} GB`;
  const mib = bytes / (1024 * 1024);
  return `${mib.toFixed(0)} MB`;
}

// Implementation Review Must Fix 2 (closure revision): craftcore_
// components_unavailable (up to 4 component names, ADR SS12) does not mean
// every displayed CraftCore metric is itself incomplete -- the backend can
// legitimately measure a component's RAM successfully while its CPU delta
// fails on the second read (system_metrics.py, "failure on the second CPU
// read" case), in which case that component's RAM is fully counted even
// though the component is still listed unavailable. Attaching a
// "(partial)" suffix directly to the RAM (or CPU) value would falsely
// claim that specific number is incomplete. Instead this returns one
// neutral, panel-level note about component telemetry in general -- never
// attributed to a single displayed metric -- or null when every component
// was measured.
function formatCraftCoreTelemetryNote(metrics: LiveSystemMetrics): string | null {
  const unavailableCount = metrics.craftcore_components_unavailable.length;
  if (unavailableCount === 0) return null;
  return `Component telemetry incomplete: ${unavailableCount} of 4 unavailable.`;
}

// Workspace Memory Foundation Phase 2 (docs/decisions/
// workspace-memory-foundation-phase2-adr.md SS4.5): same defensive-timestamp
// convention as formatArtifactCreatedAt() -- an unparseable expires_at falls
// back to a bounded neutral label instead of throwing or showing "Invalid Date".
function formatMemoryDocumentExpiresAt(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return 'unknown time';
  return parsed.toLocaleString();
}

// Preset Temporary durations for the Memory upload UI. Illustrative choice,
// not an architectural decision (workspace-memory-foundation-phase2-adr.md
// SS4.5 leaves exact preset values unspecified) -- resolved client-side to an
// absolute expires_at before upload, never sent as a relative duration.
const MEMORY_DOCUMENT_DURATION_OPTIONS = [
  { value: 'persistent', label: 'Persistent (no expiry)', durationMs: null as number | null },
  { value: '1h', label: 'Temporary — expires in 1 hour', durationMs: 60 * 60 * 1000 },
  { value: '1d', label: 'Temporary — expires in 1 day', durationMs: 24 * 60 * 60 * 1000 },
  { value: '7d', label: 'Temporary — expires in 7 days', durationMs: 7 * 24 * 60 * 60 * 1000 },
] as const;

type MemoryDocumentDurationValue = (typeof MEMORY_DOCUMENT_DURATION_OPTIONS)[number]['value'];

// First-Run Guidance Foundation Phase 1 (ADR SS7): pure formatting only --
// never negative, never NaN. `elapsedMs < 0` (clock skew) and
// `!Number.isFinite(elapsedMs)` (an unparseable timestamp) both render as
// "0s" rather than propagating an invalid or misleading value.
function formatElapsedDuration(elapsedMs: number): string {
  const safeMs = Number.isFinite(elapsedMs) ? Math.max(0, elapsedMs) : 0;
  const totalSeconds = Math.floor(safeMs / 1000);
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const pad2 = (value: number) => String(value).padStart(2, '0');
  if (totalSeconds < 3600) {
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    return `${minutes}m ${pad2(seconds)}s`;
  }
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  return `${hours}h ${pad2(minutes)}m`;
}

function isUploadableFile(value: unknown): value is File {
  return (
    value instanceof File &&
    typeof value.name === 'string' &&
    value.name.trim() !== '' &&
    typeof value.size === 'number' &&
    Number.isFinite(value.size) &&
    value.size >= 0
  );
}

function summarizePendingAttachment(attachment: PendingAttachment) {
  const file = (attachment as PendingAttachment & { file?: unknown }).file;
  if (!isUploadableFile(file)) {
    return {
      attachmentId: attachment.id,
      isValidFile: false,
      fileType: file === null ? 'null' : typeof file,
    };
  }

  return {
    attachmentId: attachment.id,
    isValidFile: true,
    filename: file.name,
    size: file.size,
    mimeType: file.type || 'application/octet-stream',
  };
}

// Agent-Proposed Artifact->Milestone Link Foundation Phase 1 ADR SS6:
// fields the model must never supply on an artifact_milestone_link
// proposal. Presence of any is a hard reject -- not a field to silently
// strip -- so a proposal is either fully clean or not parsed at all.
const PROHIBITED_ARTIFACT_MILESTONE_PROPOSAL_FIELDS = [
  'artifact_id',
  'project_id',
  'workspace_id',
  'message_id',
  'run_id',
] as const;

function parseWorkspaceUpdateProposal(message: Message): WorkspaceUpdateProposal | undefined {
  if (message.role !== 'assistant' || message.status === 'streaming' || message.status === 'error') return undefined;

  // ADR SS11: at most one workspace_update_proposal block total, of any
  // kind -- two blocks (whether the same type twice or two different
  // types) is never resolved to an arbitrary "first" choice, it is simply
  // not a proposal.
  const blockPattern = /```workspace_update_proposal\s*\n([\s\S]*?)\n```/g;
  const matches = Array.from(message.content.matchAll(blockPattern));
  if (matches.length !== 1) return undefined;

  let parsed: unknown;
  try {
    parsed = JSON.parse(matches[0][1]);
  } catch {
    return undefined;
  }

  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return undefined;
  const proposal = parsed as Record<string, unknown>;

  if (proposal.proposal_type === 'lifecycle_field_update') {
    if (proposal.target_field !== 'architecture_notes') return undefined;
    if (typeof proposal.proposed_value !== 'string' || proposal.proposed_value.trim().length === 0) return undefined;
    if (proposal.reason !== undefined && typeof proposal.reason !== 'string') return undefined;

    return {
      proposalType: 'lifecycle_field_update',
      targetField: 'architecture_notes',
      proposedValue: proposal.proposed_value,
      reason: proposal.reason?.trim() ?? '',
    };
  }

  if (proposal.proposal_type === 'artifact_milestone_link') {
    if (PROHIBITED_ARTIFACT_MILESTONE_PROPOSAL_FIELDS.some((field) => field in proposal)) return undefined;
    if (typeof proposal.milestone_id !== 'string' || proposal.milestone_id.trim().length === 0) return undefined;
    if (proposal.reason !== undefined && typeof proposal.reason !== 'string') return undefined;

    return {
      proposalType: 'artifact_milestone_link',
      milestoneId: proposal.milestone_id,
      reason: proposal.reason?.trim() ?? '',
    };
  }

  if (proposal.proposal_type === 'milestone_status_update') {
    if (typeof proposal.milestone_id !== 'string' || proposal.milestone_id.trim().length === 0) return undefined;
    // ADR SS5.6: the closed vocabulary is enforced here, at the same
    // structural-validity gate as every other malformed-shape check in
    // this function -- a value outside {"planned", "completed"} makes the
    // whole block non-actionable/malformed, exactly like a missing
    // milestone_id would, never rendered as a card.
    if (proposal.proposed_status !== 'planned' && proposal.proposed_status !== 'completed') return undefined;
    if (proposal.reason !== undefined && typeof proposal.reason !== 'string') return undefined;

    return {
      proposalType: 'milestone_status_update',
      milestoneId: proposal.milestone_id,
      proposedStatus: proposal.proposed_status,
      reason: proposal.reason?.trim() ?? '',
    };
  }

  return undefined;
}

function removeWorkspaceUpdateProposalBlock(content: string) {
  return content.replace(/```workspace_update_proposal\s*\n[\s\S]*?\n```/g, '').trim();
}

const workspaceProposalTypeLabels: Record<WorkspaceUpdateProposal['proposalType'], string> = {
  lifecycle_field_update: 'Project lifecycle field update',
  artifact_milestone_link: 'Link generated Artifact to Milestone',
  milestone_status_update: 'Update Milestone status',
};

const workspaceProposalTargetLabels: Record<LifecycleFieldUpdateProposal['targetField'], string> = {
  architecture_notes: 'Architecture Notes',
};

// Agent-Proposed Artifact->Milestone Link Foundation Phase 1 ADR SS7-SS8:
// the only place Artifact/Milestone identity is resolved for this
// proposal type. Never reads any identity from the parsed proposal beyond
// milestoneId; Artifact identity comes exclusively from
// message.artifacts -- the server-confirmed set of Artifacts this exact
// assistant message produced -- never from model text, never from a
// workspace-wide Artifact list, and never from another message or Chat
// Run. Pure function of its arguments so it can be safely re-run
// immediately before mutation (ADR SS9 step 1) without risking any stale
// closure.
// Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection Phase 1
// (docs/decisions/agent-proposed-artifact-milestone-link-multi-artifact-selection-phase1-adr.md
// SS7.3): `selectedArtifactId` is the only new input -- the current
// locally-selected candidate for this message, if any. Selection lookup
// is by artifact id only; an absent or stale id (not a current member of
// message.artifacts) never falls back to the first candidate or any
// other -- it always yields `ambiguous_artifacts`, never `ready`. Passing
// a durable artifact id explicitly (e.g. from a decision record) forces
// resolution against that exact identity regardless of the current local
// selection map (SS11.2).
function resolveArtifactMilestoneLinkProposal(
  message: Message,
  proposal: ArtifactMilestoneLinkProposal,
  selectedProject: Project | undefined,
  artifactMilestoneLinks: Record<string, ArtifactMilestoneLink>,
  isArtifactMilestoneLinksLoading: boolean,
  artifactMilestoneLinksError: string,
  selectedArtifactId?: string,
): ArtifactMilestoneLinkProposalResolution {
  if (!selectedProject) return { kind: 'no_project' };

  const messageArtifacts = message.artifacts ?? [];
  if (messageArtifacts.length === 0) return { kind: 'no_artifact' };

  let artifact: ArtifactReference;
  if (messageArtifacts.length > 1) {
    const selected = selectedArtifactId
      ? messageArtifacts.find((candidate) => candidate.id === selectedArtifactId)
      : undefined;
    if (!selected) return { kind: 'ambiguous_artifacts', count: messageArtifacts.length, candidates: messageArtifacts };
    artifact = selected;
  } else {
    artifact = messageArtifacts[0];
  }

  // Current, authoritative Project state -- never the model-supplied
  // title/status text (ADR SS5).
  const milestone = selectedProject.lifecycle.milestones.find((candidate) => candidate.id === proposal.milestoneId);
  if (!milestone) return { kind: 'unknown_milestone' };

  // While the bulk link map is loading or failed to load, artifactMilestoneLinks
  // is an empty placeholder, not a confirmed "not linked" result -- treat
  // current linkage as unknown rather than falsely reporting "not linked".
  if (isArtifactMilestoneLinksLoading || artifactMilestoneLinksError) return { kind: 'link_state_unavailable' };

  const currentLink = artifactMilestoneLinks[artifact.id];
  return {
    kind: 'ready',
    artifact,
    milestone,
    currentLink,
    alreadyLinkedToProposedMilestone: currentLink?.milestone_id === milestone.id,
  };
}

// Milestone Status Update Proposal Foundation Phase 1 ADR SS6: the only
// place Milestone identity is resolved for this proposal type. Never
// reads anything from the parsed proposal beyond milestoneId --
// title/description/notes/status always come from
// selectedProject.lifecycle.milestones, the same trusted, server-
// confirmed state resolveArtifactMilestoneLinkProposal() above already
// uses. Pure function of its arguments so it can be safely re-run
// immediately before mutation (ADR SS6) without risking a stale closure.
function resolveMilestoneStatusUpdateProposal(
  proposal: MilestoneStatusUpdateProposal,
  selectedProject: Project | undefined,
): MilestoneStatusUpdateProposalResolution {
  if (!selectedProject) return { kind: 'no_project' };

  // Current, authoritative Project state -- never the model-supplied
  // title/status text (ADR SS6).
  const milestone = selectedProject.lifecycle.milestones.find((candidate) => candidate.id === proposal.milestoneId);
  if (!milestone) return { kind: 'unknown_milestone' };

  return {
    kind: 'ready',
    milestone,
    alreadyAtProposedStatus: milestone.status === proposal.proposedStatus,
  };
}

// Narrow extraction of the existing PUT /api/artifacts/{id}/milestone
// call (request construction + server-confirmed response validation),
// authorized by Agent-Proposed Artifact->Milestone Link Foundation Phase
// 1 ADR SS14 specifically so both the manual "Link/Change milestone" UI
// (confirmMilestoneLink()) and the agent-proposed approval path
// (approveArtifactMilestoneLinkProposal()) call the exact same code
// instead of duplicating this validation twice. No new endpoint; the
// request body and exact-match response validation are unchanged from
// the pre-existing manual flow. Request-token/mutating-state handling
// stays with each caller, since that is caller-specific UI state, not
// part of the API call itself.
async function putArtifactMilestoneLink(params: {
  artifactId: string;
  milestoneId: string;
  projectId: string;
  workspaceId: string;
}): Promise<ArtifactMilestoneLink> {
  const { artifactId, milestoneId, projectId, workspaceId } = params;
  const response = await fetch(`${apiBase}/api/artifacts/${encodeURIComponent(artifactId)}/milestone`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      project_id: projectId,
      workspace_id: workspaceId,
      milestone_id: milestoneId,
    }),
  });
  if (!response.ok) {
    const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(errorBody?.detail || `Could not link artifact (${response.status}).`);
  }
  const data = (await response.json().catch(() => null)) as ArtifactMilestoneLink | null;
  // Exact-match ownership validation, not just type checks: a structurally
  // valid response (every field a string) whose content does not match
  // what was actually requested must still be rejected -- it must never
  // be accepted merely because its shape looks right.
  if (
    !data ||
    data.artifact_id !== artifactId ||
    data.milestone_id !== milestoneId ||
    data.project_id !== projectId ||
    data.workspace_id !== workspaceId
  ) {
    throw new Error('Could not link artifact: unexpected response.');
  }
  return data;
}

// Decision Episode Completion Phase 1
// (docs/decisions/workspace-update-proposal-decision-episode-completion-phase1-adr.md
// SS7.2/SS13): claims a disposition (approved or rejected) for one
// actionable message and returns the actual persisted record. Approve
// calls this *before* its mutation (SS7.2); Reject never has a mutation
// to call at all. The caller must always compare the returned `decision`
// against the value it attempted to claim -- a successful HTTP response
// only means a decision now durably exists for this message, never that
// it matches what this caller intended to record (SS10, SS13.3). This
// function throws only on a request-level failure (network error,
// non-2xx, ownership/validation error); it never throws, and never
// swallows, a successful response whose persisted decision differs from
// the attempted one -- that distinction is the caller's to make from the
// returned record. agent_id is deliberately not part of the request
// shape: the backend resolves it from chat_id itself.
async function recordWorkspaceUpdateProposalDecision(payload: {
  project_id: string;
  workspace_id: string;
  proposal_type: 'lifecycle_field_update' | 'milestone_status_update' | 'artifact_milestone_link';
  target_type: 'lifecycle_field' | 'milestone' | 'artifact_milestone_link';
  target_id: string | null;
  target_field: string | null;
  artifact_id: string | null;
  previous_value: unknown;
  applied_value: unknown;
  reason: string;
  chat_id: string;
  message_id: string;
  decision: WorkspaceUpdateProposalDecision;
}): Promise<WorkspaceUpdateProposalDecisionRecord> {
  try {
    const response = await fetch(`${apiBase}/api/workspace-update-proposal-decisions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
      throw new Error(errorBody?.detail || `Request failed with status ${response.status}`);
    }
    return (await response.json()) as WorkspaceUpdateProposalDecisionRecord;
  } catch (error) {
    const message = error instanceof Error ? error.message : 'Request failed.';
    Diagnostics.log({
      category: 'ERROR',
      component: 'WorkspaceUpdateProposalDecisionHistory',
      action: 'WORKSPACE_UPDATE_PROPOSAL_DECISION_RECORD_FAILED',
      reason: 'api_response',
      message: 'Workspace Update Proposal decision claim failed',
      details: {
        proposalType: payload.proposal_type,
        chatId: payload.chat_id,
        messageId: payload.message_id,
        decision: payload.decision,
        error: message,
      },
    });
    throw error instanceof Error ? error : new Error(message);
  }
}

// Agent Tool Invocation Foundation (docs/decisions/
// agent-tool-invocation-foundation-adr.md SS5.8): Workspace-scoped list of
// every currently-prepared or in-flight (approved/executing) Pending
// External Operation, with its resolved destination -- this is the read
// side of the human Approve/Reject UI. Mirrors
// recordWorkspaceUpdateProposalDecision()'s own plain-fetch-helper shape.
async function fetchPendingExternalOperations(params: {
  projectId: string;
  workspaceId: string;
  // PEO Enforcement Foundation ADR Amendment 1 (SS5.26a) / Implementation
  // Review blocker 3: when supplied, the backend filters to this Chat in
  // SQL before the bound, so an empty result is authoritative negative
  // evidence for that Chat. Existing callers omit it -- unchanged.
  chatId?: string;
}): Promise<PendingExternalOperationRecord[]> {
  const query = new URLSearchParams({ project_id: params.projectId, workspace_id: params.workspaceId });
  if (params.chatId) query.set('chat_id', params.chatId);
  const response = await fetch(`${apiBase}/api/tool-invocations/pending?${query.toString()}`);
  if (!response.ok) {
    const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(errorBody?.detail || `Request failed with status ${response.status}`);
  }
  const data = (await response.json()) as PendingExternalOperationListResponse;
  return data.operations ?? [];
}

// Managed-Machine Governance and Device Connections ADR SS13 item 11:
// narrow Device API helpers over the already-existing backend endpoints
// (apps/server/app/main.py Increment 1 + Increment 10). Every call is
// Workspace-scoped (project_id + workspace_id), matching the backend's
// resolve-before-touch contract. No generic API abstraction -- the same
// plain-fetch shape fetchPendingExternalOperations() uses.
// SS5.8: the Approve/Reject request accepts only the operation id -- no
// field through which the bound tool/action/params/artifact/destination
// could be supplied or overridden at approval time.
async function decidePendingExternalOperation(
  operationId: string,
  decision: 'approve' | 'reject',
): Promise<PendingExternalOperationRecord> {
  try {
    const response = await fetch(`${apiBase}/api/tool-invocations/pending/${operationId}/${decision}`, {
      method: 'POST',
    });
    if (!response.ok) {
      const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
      throw new Error(errorBody?.detail || `Request failed with status ${response.status}`);
    }
    return (await response.json()) as PendingExternalOperationRecord;
  } catch (error) {
    const message = error instanceof Error ? error.message : 'Request failed.';
    Diagnostics.log({
      category: 'ERROR',
      component: 'PendingExternalOperations',
      action: decision === 'approve' ? 'PENDING_EXTERNAL_OPERATION_APPROVE_FAILED' : 'PENDING_EXTERNAL_OPERATION_REJECT_FAILED',
      reason: 'api_response',
      message: `Pending External Operation ${decision} failed`,
      details: { operationId, error: message },
    });
    throw error instanceof Error ? error : new Error(message);
  }
}

// Durable Decision Hydration Phase 1 (docs/decisions/
// workspace-update-proposal-durable-decision-hydration-phase1-adr.md
// SS8, SS10.1): the Chat-scoped read this phase adds. Mirrors
// recordWorkspaceUpdateProposalDecision()'s own shape (plain fetch
// helper, Diagnostics.log on failure), but returns a discriminated result
// instead of throwing -- hydration must classify *why* a fetch failed
// (network / ownership / overflow / malformed / server_error, ADR SS23),
// not just that it did.
type WorkspaceUpdateProposalHydrationFailureReason = 'network' | 'ownership' | 'overflow' | 'malformed' | 'server_error';

// Corrected (independent implementation review, HIGH 3): `records` is
// `unknown[]`, not `WorkspaceUpdateProposalDecisionRecord[]` -- a `2xx`
// response with a well-formed `decisions` array does not guarantee its
// *elements* are well-formed records. Trusting the nominal type here
// would let classification below assume a shape that was never actually
// validated, and a malformed element (null, a primitive, an object
// missing fields) would throw on first property access.
type WorkspaceUpdateProposalHydrationFetchResult =
  | { kind: 'ok'; records: unknown[] }
  | { kind: 'failed'; reason: WorkspaceUpdateProposalHydrationFailureReason };

async function fetchWorkspaceUpdateProposalDecisionsForChat(params: {
  projectId: string;
  workspaceId: string;
  chatId: string;
}): Promise<WorkspaceUpdateProposalHydrationFetchResult> {
  try {
    const query = new URLSearchParams({
      project_id: params.projectId,
      workspace_id: params.workspaceId,
      chat_id: params.chatId,
    });
    const response = await fetch(`${apiBase}/api/workspace-update-proposal-decisions?${query.toString()}`);
    if (!response.ok) {
      if (response.status === 404) return { kind: 'failed', reason: 'ownership' };
      if (response.status === 409) return { kind: 'failed', reason: 'overflow' };
      return { kind: 'failed', reason: 'server_error' };
    }
    const data: unknown = await response.json().catch(() => null);
    if (
      data === null ||
      typeof data !== 'object' ||
      Array.isArray(data) ||
      !('decisions' in data) ||
      !Array.isArray((data as { decisions: unknown }).decisions)
    ) {
      return { kind: 'failed', reason: 'malformed' };
    }
    return { kind: 'ok', records: (data as { decisions: unknown[] }).decisions };
  } catch {
    return { kind: 'failed', reason: 'network' };
  }
}

// Durable Decision Hydration Phase 1 (ADR SS16.1): per-record
// classification. "unrelated" (Category A) is always safe to ignore.
// "invalid" covers Categories B(failed)/C/D uniformly -- the caller
// (buildWorkspaceUpdateProposalHydrationPlan()) treats any "invalid"
// classification identically: abort the entire hydration attempt, never
// a partial per-record skip (ADR SS16.2). Reads only `currentLoadMessages`
// (ADR SS10.1) -- never React `messages` state -- and the exact backend
// contracts already enforced at claim time (models.py
// `_proposal_target_shape_is_supported`, the artifact POST handler's
// message/candidate fidelity checks), so a record this function accepts
// is, by construction, one the backend itself could have durably created.
type WorkspaceUpdateProposalHydrationPlanItem = {
  messageId: string;
  proposalType: 'lifecycle_field_update' | 'milestone_status_update' | 'artifact_milestone_link';
  decision: WorkspaceUpdateProposalDecision;
  artifactId: string | null;
};

type WorkspaceUpdateProposalHydrationRecordOutcome =
  | { kind: 'unrelated' }
  | { kind: 'invalid' }
  | { kind: 'valid'; item: WorkspaceUpdateProposalHydrationPlanItem };

function isPlainRecordObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0;
}

// Corrected (final independent review, MEDIUM 2): mirrors the backend's
// own `JsonValue` contract (models.py) structurally -- null, a string, a
// number, a boolean, or an array/plain object composed recursively of the
// same. Used to validate `previous_value`, the one
// WorkspaceUpdateProposalDecisionRecord field whose type is not a plain
// scalar, so a malformed value there (a function-shaped object is
// unreachable from JSON, but a missing key becomes `undefined`, which
// this correctly rejects) cannot silently pass classification unchecked.
function isJsonValue(value: unknown): boolean {
  if (value === null || typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    return true;
  }
  if (Array.isArray(value)) return value.every(isJsonValue);
  if (isPlainRecordObject(value)) return Object.values(value).every(isJsonValue);
  return false;
}

// Corrected (independent implementation review, HIGH 3): `record` is
// `unknown`, not the nominal `WorkspaceUpdateProposalDecisionRecord` --
// every field is validated with a runtime type guard *before* any access
// that assumes its shape, so a malformed record (null, a primitive, an
// object missing fields, or fields of the wrong type) can only ever
// classify as 'invalid'; it can never throw. TypeScript's own compile-time
// type only describes what a well-formed backend response promises, not
// what an actually-received JSON payload contains at runtime -- this
// function treats the promise as unverified until checked field by field.
function classifyWorkspaceUpdateProposalHydrationRecord(
  record: unknown,
  currentLoadMessages: Message[],
  projectId: string,
  workspaceId: string,
  chatId: string,
): WorkspaceUpdateProposalHydrationRecordOutcome {
  if (!isPlainRecordObject(record)) return { kind: 'invalid' };
  if (!isNonEmptyString(record.message_id)) return { kind: 'invalid' };

  const message = currentLoadMessages.find((candidate) => candidate.id === record.message_id);
  if (!message) return { kind: 'unrelated' }; // Category A

  // Shape/ownership fidelity, unconditional for every category once a
  // message match exists -- a record whose own basic shape or scope does
  // not match the active request has no legitimate way to exist here.
  // Corrected (final independent review, MEDIUM 2): `reason`, `agent_id`,
  // `decided_at`, and `previous_value` are required
  // WorkspaceUpdateProposalDecisionRecord fields (models.py) that were
  // previously never checked -- a record missing them, or carrying the
  // wrong type for them, is no more trustworthy than one with a bad
  // `decision_id`, and must be rejected the same way, even though this
  // function's own projection never reads their values. `reason` may
  // legitimately be an empty string (parseWorkspaceUpdateProposal()'s own
  // default), so it is type-checked, not non-empty-checked.
  if (
    record.record_kind !== 'workspace_update_proposal_decision' ||
    !isNonEmptyString(record.decision_id) ||
    !isNonEmptyString(record.chat_id) ||
    !isNonEmptyString(record.project_id) ||
    !isNonEmptyString(record.workspace_id) ||
    (record.decision !== 'approved' && record.decision !== 'rejected') ||
    typeof record.reason !== 'string' ||
    !isNonEmptyString(record.agent_id) ||
    !isNonEmptyString(record.decided_at) ||
    !isJsonValue(record.previous_value) ||
    record.project_id !== projectId ||
    record.workspace_id !== workspaceId ||
    record.chat_id !== chatId
  ) {
    return { kind: 'invalid' };
  }
  const decision: WorkspaceUpdateProposalDecision = record.decision;
  const appliedValue: unknown = record.applied_value;
  const targetType: unknown = record.target_type;
  const targetField: unknown = record.target_field;
  const targetId: unknown = record.target_id;
  const artifactIdField: unknown = record.artifact_id;

  // Category C: matches a visible message that is not (or no longer)
  // role === 'assistant', or does not parse to any WorkspaceUpdateProposal
  // at all.
  if (message.role !== 'assistant') return { kind: 'invalid' };
  const proposal = parseWorkspaceUpdateProposal(message);
  if (!proposal) return { kind: 'invalid' };

  // Category D (unsupported proposal_type is unreachable per the backend
  // CHECK constraint, ADR SS4 fact 1 -- handled identically to C/B below
  // regardless) and the type-authority check shared by all three
  // proposal types.
  if (proposal.proposalType !== record.proposal_type) return { kind: 'invalid' };

  if (proposal.proposalType === 'lifecycle_field_update') {
    if (targetType !== 'lifecycle_field' || targetField !== 'architecture_notes' || targetId !== null || artifactIdField !== null) {
      return { kind: 'invalid' };
    }
    if (decision === 'approved') {
      if (typeof appliedValue !== 'string' || appliedValue !== proposal.proposedValue) {
        return { kind: 'invalid' };
      }
    } else if (appliedValue !== null) {
      return { kind: 'invalid' };
    }
    return {
      kind: 'valid',
      item: { messageId: message.id, proposalType: 'lifecycle_field_update', decision, artifactId: null },
    };
  }

  if (proposal.proposalType === 'milestone_status_update') {
    if (
      targetType !== 'milestone' ||
      targetField !== null ||
      artifactIdField !== null ||
      !isNonEmptyString(targetId) ||
      targetId !== proposal.milestoneId
    ) {
      return { kind: 'invalid' };
    }
    if (decision === 'approved') {
      if (typeof appliedValue !== 'string' || appliedValue !== proposal.proposedStatus) {
        return { kind: 'invalid' };
      }
    } else if (appliedValue !== null) {
      return { kind: 'invalid' };
    }
    return {
      kind: 'valid',
      item: { messageId: message.id, proposalType: 'milestone_status_update', decision, artifactId: null },
    };
  }

  // artifact_milestone_link
  if (
    targetType !== 'artifact_milestone_link' ||
    targetField !== null ||
    !isNonEmptyString(targetId) ||
    targetId !== proposal.milestoneId ||
    !isNonEmptyString(artifactIdField)
  ) {
    return { kind: 'invalid' };
  }
  // Artifact candidate validation (ADR SS9/SS16.1): the durable
  // artifact_id must be a member of this exact message's own immutable
  // candidate set -- never trusted merely because it is a well-formed id.
  const isCandidateArtifact = (message.artifacts ?? []).some((candidate) => candidate.id === artifactIdField);
  if (!isCandidateArtifact) return { kind: 'invalid' };
  if (decision === 'approved') {
    if (appliedValue !== targetId) return { kind: 'invalid' };
  } else if (appliedValue !== null) {
    return { kind: 'invalid' };
  }
  return {
    kind: 'valid',
    item: { messageId: message.id, proposalType: 'artifact_milestone_link', decision, artifactId: artifactIdField },
  };
}

// Durable Decision Hydration Phase 1 (ADR SS16.2): Phase A -- validation
// and projection-plan construction only. Never writes any proposal status
// map or artifactMilestoneLinkSelection; the caller only applies the
// returned plan (Phase B, ADR SS16.4/SS14) once this entire function has
// returned "valid" for the complete response. A single "invalid"
// (Category B-failed/C/D) record anywhere in the response aborts the
// whole plan -- no partial projection (ADR SS11.1 Ready-State Invariant).
// Never throws: classifyWorkspaceUpdateProposalHydrationRecord() (HIGH 3
// correction) treats every record as unknown and only ever returns a
// discriminated result, never an exception, for any malformed shape.
type WorkspaceUpdateProposalHydrationPlanResult =
  | { kind: 'valid'; plan: WorkspaceUpdateProposalHydrationPlanItem[] }
  | { kind: 'malformed' };

function buildWorkspaceUpdateProposalHydrationPlan(
  records: unknown[],
  currentLoadMessages: Message[],
  projectId: string,
  workspaceId: string,
  chatId: string,
): WorkspaceUpdateProposalHydrationPlanResult {
  const plan: WorkspaceUpdateProposalHydrationPlanItem[] = [];
  for (const record of records) {
    const outcome = classifyWorkspaceUpdateProposalHydrationRecord(record, currentLoadMessages, projectId, workspaceId, chatId);
    if (outcome.kind === 'unrelated') continue;
    if (outcome.kind === 'invalid') return { kind: 'malformed' };
    plan.push(outcome.item);
  }
  return { kind: 'valid', plan };
}

// Narrow extraction of the existing PATCH
// /api/projects/{project_id}/milestones/{milestone_id} call (request
// construction + response parsing), authorized by Milestone Status
// Update Proposal Foundation Phase 1 ADR SS4 so both the manual
// Lifecycle panel edit (saveMilestone()) and the agent-proposed approval
// path (approveMilestoneStatusUpdateProposal()) rely on the identical
// full-replace request shape without duplicating it. No new endpoint:
// `currentMilestone` is always the freshly-resolved, trusted Milestone
// (ADR SS6) -- its title/description/notes are read-merged unchanged
// into the request, and only `status` is replaced with `proposedStatus`,
// mirroring saveMilestone()'s own form-seeded request body exactly.
async function putMilestoneStatusUpdate(params: {
  projectId: string;
  milestoneId: string;
  currentMilestone: ProjectMilestone;
  proposedStatus: MilestoneStatus;
}): Promise<Project> {
  const { projectId, milestoneId, currentMilestone, proposedStatus } = params;
  const response = await fetch(
    `${apiBase}/api/projects/${encodeURIComponent(projectId)}/milestones/${encodeURIComponent(milestoneId)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        title: currentMilestone.title,
        description: currentMilestone.description,
        status: proposedStatus,
        notes: currentMilestone.notes,
      }),
    },
  );
  if (!response.ok) {
    const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(errorBody?.detail || `Could not update milestone status (${response.status}).`);
  }
  const data = (await response.json().catch(() => null)) as { project?: Project } | null;
  // Exact-match ownership validation, not just a type check: a
  // structurally valid response for the wrong Project must still be
  // rejected -- it must never be accepted merely because its shape
  // looks right.
  if (!data?.project || data.project.id !== projectId) {
    throw new Error('Could not update milestone status: unexpected response.');
  }
  return data.project;
}

function WorkspaceUpdateProposalCard({
  proposal,
  message,
  isActionable,
  currentArchitectureNotes,
  status,
  errorMessage,
  conflictingDecision,
  durableDecisionsReady,
  durableDecisionsBadge,
  onAction,
  onRetryApply,
}: {
  proposal: LifecycleFieldUpdateProposal;
  message: Message;
  isActionable: boolean;
  currentArchitectureNotes: string;
  // CraftCore MVP Demo Experience Phase 1: mirrors
  // ArtifactMilestoneProposalStatus/MilestoneStatusUpdateProposalStatus
  // exactly -- purely local UI state, keyed by the owning assistant
  // message's id, never persisted. Closes the one gap where this, the
  // first and simplest Workspace Update Proposal type, silently vanished
  // on Approve/Reject with no trace, unlike its two siblings.
  status: LifecycleFieldUpdateProposalStatus | undefined;
  errorMessage: string | undefined;
  // Decision Episode Completion Phase 1 (ADR SS13.3): the actual
  // persisted decision when status === 'conflict', so the card can name
  // it honestly.
  conflictingDecision: WorkspaceUpdateProposalDecision | undefined;
  // Durable Decision Hydration Phase 1 (ADR SS12, SS24): required, not
  // optional -- Approve/Reject are only ever actionable once the active
  // Chat's durable decision history is known. Threaded from the top-level
  // render loop identically to `isActionable`.
  durableDecisionsReady: boolean;
  durableDecisionsBadge: string;
  onAction: (action: ActionPanelAction, message: Message) => void;
  // Decision Episode Completion Phase 1 (ADR SS13.1 step 5, SS9): only
  // relevant when status === 'mutation_failed' -- calls the mutation
  // endpoint only, never a second decision claim.
  onRetryApply: () => void;
}) {
  const currentValue = currentArchitectureNotes.trim();
  const isPending = status === 'pending';
  const isApproved = status === 'approved';
  const isRejected = status === 'rejected';
  const isConflict = status === 'conflict';
  const isMutationFailed = status === 'mutation_failed';
  // Durable Decision Hydration Phase 1 (ADR SS12): the pre-gate shape,
  // unchanged from before this phase -- used both to decide whether
  // Approve would be offered once hydration is ready, and to decide
  // whether the pending badge (now carrying hydration-state-aware text)
  // should render at all.
  const wouldBeActionableIfReady = isActionable && !isPending && !isApproved && !isRejected && !isConflict && !isMutationFailed;
  const canApprove = durableDecisionsReady && wouldBeActionableIfReady;

  return (
    <div className={`proposal-card${canApprove || isPending ? ' proposal-card-pending' : ''}`}>
      <div className="proposal-card-header">
        <strong>Workspace Update Proposal</strong>
        <span>{workspaceProposalTypeLabels[proposal.proposalType]}</span>
        {(wouldBeActionableIfReady || isPending) && (
          <span className="proposal-pending-badge">{durableDecisionsBadge}</span>
        )}
      </div>
      <dl className="proposal-meta">
        <div>
          <dt>Target</dt>
          <dd>{workspaceProposalTargetLabels[proposal.targetField]}</dd>
        </div>
      </dl>
      {proposal.reason && (
        <div className="proposal-reason">
          <strong>Reason</strong>
          <p>{proposal.reason}</p>
        </div>
      )}
      <div className="proposal-comparison" aria-label="Architecture Notes before and after">
        <div className="proposal-value">
          <strong>Current</strong>
          <pre className={currentValue ? undefined : 'proposal-empty-value'}>{currentValue || 'Not set'}</pre>
        </div>
        <div className="proposal-value">
          <strong>Proposed</strong>
          <pre>{proposal.proposedValue}</pre>
        </div>
      </div>
      {isApproved && (
        <p className="proposal-status-note">
          Approved.
          <br />
          <span className="proposal-status-note-secondary">Application status is not tracked after this session.</span>
        </p>
      )}
      {isRejected && <p className="proposal-status-note">Dismissed.</p>}
      {isConflict && (
        <p className="proposal-status-note">
          {conflictingDecision === 'approved'
            ? 'This proposal was already approved in another session.'
            : 'This proposal was already rejected in another session.'}
        </p>
      )}
      {isMutationFailed && (
        <p className="memory-error">
          Approved, but applying the change failed{errorMessage ? `: ${errorMessage}` : '.'}
        </p>
      )}
      {status === 'error' && errorMessage && <p className="memory-error">{errorMessage}</p>}
      {(canApprove || isPending) && (
        <ActionPanel
          message={message}
          onAction={onAction}
          disabled={isPending}
          approveLabel={isPending ? 'Saving…' : 'Approve'}
          cancelLabel="Reject"
          description="Approve will replace this project's Architecture Notes with the proposed text."
        />
      )}
      {isMutationFailed && (
        <div className="action-buttons">
          <button type="button" className="primary-action" onClick={onRetryApply}>
            Retry applying
          </button>
        </div>
      )}
    </div>
  );
}

// Agent-Proposed Artifact->Milestone Link Foundation Phase 1 (see
// docs/decisions/agent-proposed-artifact-milestone-link-foundation-phase1-adr.md
// SS20): a narrow sibling of WorkspaceUpdateProposalCard, not a
// generalized "any proposal" card. Computes its own trusted resolution
// (never trusts anything from the parsed model proposal beyond
// milestoneId) so it renders safely and predictably for every
// non-actionable state the ADR defines, and only ever offers Approve when
// resolution succeeds, the message is currently the backend+parser
// actionable one, and no local status already marks this proposal
// approved/rejected.
function ArtifactMilestoneLinkProposalCard({
  proposal,
  message,
  isActionable,
  selectedProject,
  artifactMilestoneLinks,
  isArtifactMilestoneLinksLoading,
  artifactMilestoneLinksError,
  status,
  errorMessage,
  conflictingDecision,
  selectedArtifactId,
  onSelectArtifact,
  onApprove,
  onReject,
  onRetryApply,
  durableDecisionsReady,
  durableDecisionsBadge,
}: {
  proposal: ArtifactMilestoneLinkProposal;
  message: Message;
  isActionable: boolean;
  selectedProject: Project | undefined;
  artifactMilestoneLinks: Record<string, ArtifactMilestoneLink>;
  isArtifactMilestoneLinksLoading: boolean;
  artifactMilestoneLinksError: string;
  status: ArtifactMilestoneProposalStatus | undefined;
  errorMessage: string | undefined;
  // Decision Episode Completion Phase 1 (ADR SS13.3): the actual
  // persisted decision when status === 'conflict'.
  conflictingDecision: WorkspaceUpdateProposalDecision | undefined;
  // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
  // Phase 1 (ADR SS7.2, SS7.4): card-local, per-message selection among
  // several candidates -- undefined means no valid selection exists yet.
  // Render-time validity (whether this id still names a real candidate)
  // is the resolver's own job (SS7.3), not this component's.
  selectedArtifactId: string | undefined;
  onSelectArtifact: (artifactId: string) => void;
  onApprove: () => void;
  onReject: () => void;
  // Decision Episode Completion Phase 1 (ADR SS13.1 step 5, SS9): only
  // relevant when status === 'mutation_failed'.
  onRetryApply: () => void;
  // Durable Decision Hydration Phase 1 (ADR SS12, SS24): required, not
  // optional -- Approve/Reject are only ever actionable once the active
  // Chat's durable decision history is known.
  durableDecisionsReady: boolean;
  durableDecisionsBadge: string;
}) {
  const resolution = resolveArtifactMilestoneLinkProposal(
    message,
    proposal,
    selectedProject,
    artifactMilestoneLinks,
    isArtifactMilestoneLinksLoading,
    artifactMilestoneLinksError,
    selectedArtifactId,
  );
  const isPending = status === 'pending';
  const isApproved = status === 'approved';
  const isRejected = status === 'rejected';
  const isConflict = status === 'conflict';
  const isMutationFailed = status === 'mutation_failed';
  const isSettled = isApproved || isRejected || isConflict || isMutationFailed;

  const nonActionableExplanation = (() => {
    switch (resolution.kind) {
      case 'no_project':
        return 'No active Project is selected. This proposal cannot be resolved right now.';
      case 'no_artifact':
        return 'No Artifact from this response could be found. This proposal has no effect.';
      case 'unknown_milestone':
        return 'The proposed Milestone no longer exists in this Project.';
      case 'link_state_unavailable':
        return 'Current Milestone link state could not be confirmed yet.';
      case 'ambiguous_artifacts':
      case 'ready':
        return undefined;
    }
  })();

  const currentLinkMilestoneTitle =
    resolution.kind === 'ready' && resolution.currentLink
      ? (selectedProject?.lifecycle.milestones.find((milestone) => milestone.id === resolution.currentLink!.milestone_id)
          ?.title ?? 'an unknown milestone')
      : undefined;

  // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
  // Phase 1 (ADR SS7.4), corrected (independent implementation review):
  // whether the selector is offered is a property of the message's
  // original candidate set, never of the current resolution -- reading it
  // from `message.artifacts` directly (not `resolution.candidates`, which
  // only exists on the `ambiguous_artifacts` variant) is what lets the
  // selector keep rendering once a valid selection resolves to `ready`,
  // instead of disappearing the instant one is made.
  const messageArtifacts = message.artifacts ?? [];
  const hasMultipleCandidates = messageArtifacts.length > 1;

  // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
  // Phase 1 (ADR SS8): Approve and Reject are now independently disabled
  // -- an already-linked candidate disables Approve only, not Reject
  // (SS13), a case the single shared `disabled` prop on ActionPanel could
  // not express (ADR SS4 fact 14).
  // Durable Decision Hydration Phase 1 (ADR SS12, SS24): the pre-gate
  // shape, unchanged from before this phase -- used both to decide
  // whether Approve/Reject would be offered once hydration is ready, and
  // to decide whether the pending badge should render at all.
  const wouldBeActionableIfReady = isActionable && !isPending && !isSettled && resolution.kind === 'ready';
  const canApprove = durableDecisionsReady && wouldBeActionableIfReady && !resolution.alreadyLinkedToProposedMilestone;
  const canReject = durableDecisionsReady && wouldBeActionableIfReady;
  // The panel (and, within it, the selector-gated Approve/Reject pair)
  // renders for `ready` (single- or selected-candidate), for
  // `ambiguous_artifacts` (both buttons shown disabled until a valid
  // selection exists, ADR SS7.4/SS13), and while a claim is in flight.
  // Corrected (independent implementation review, LOW Finding 5): once
  // settled (`approved`/`rejected`/`conflict`/`mutation_failed`),
  // `resolution.kind` can still read as `ready` (it never depends on
  // `status`), so `!isSettled` must gate the panel explicitly -- a
  // settled card must never keep offering a decision-submission control,
  // even with both buttons disabled. "Retry applying" for
  // `mutation_failed` is a separate, unconditional control below,
  // untouched by this gate.
  const showActionPanel = !isSettled && (resolution.kind === 'ready' || resolution.kind === 'ambiguous_artifacts' || isPending);

  return (
    <div
      className={`proposal-card artifact-milestone-proposal-card${canApprove || isPending ? ' proposal-card-pending' : ''}`}
    >
      <div className="proposal-card-header">
        <strong>Link generated Artifact to Milestone</strong>
        <span>{workspaceProposalTypeLabels[proposal.proposalType]}</span>
        {(wouldBeActionableIfReady || isPending) && (
          <span className="proposal-pending-badge">{durableDecisionsBadge}</span>
        )}
      </div>

      {resolution.kind === 'ready' && (
        <dl className="proposal-meta">
          <div>
            <dt>Artifact</dt>
            <dd>{resolution.artifact.filename}</dd>
          </div>
          <div>
            <dt>Proposed Milestone</dt>
            <dd>
              {resolution.milestone.title}
              {resolution.milestone.status && (
                <span className="proposal-milestone-status"> &middot; {resolution.milestone.status}</span>
              )}
            </dd>
          </div>
          {currentLinkMilestoneTitle && !resolution.alreadyLinkedToProposedMilestone && (
            <div>
              <dt>Currently linked to</dt>
              <dd>{currentLinkMilestoneTitle}</dd>
            </div>
          )}
        </dl>
      )}
      {hasMultipleCandidates && (
        // Corrected (independent implementation review, ADR SS7.4): kept
        // visible whenever the message's original candidate set has more
        // than one Artifact -- regardless of whether `resolution.kind` is
        // currently `ambiguous_artifacts` or `ready` -- so a valid
        // selection never makes the selector disappear before Approve or
        // Reject. The option list is built from `messageArtifacts`
        // directly (the durable, immutable candidate set), not from
        // `resolution.candidates`, which only exists on the
        // `ambiguous_artifacts` variant. Disabled (not hidden) once
        // pending or settled -- render-time validity, not this disabled
        // flag, remains the actual correctness authority (ADR SS7.4).
        <label className="milestone-link-selector-field">
          <span>This response produced {messageArtifacts.length} Artifacts -- choose which one to link</span>
          <select
            value={selectedArtifactId ?? ''}
            onChange={(event) => onSelectArtifact(event.target.value)}
            disabled={isPending || isSettled}
            aria-label="Artifact"
          >
            <option value="">Select an Artifact…</option>
            {messageArtifacts.map((candidate) => {
              const hasDuplicateFilename =
                messageArtifacts.filter((other) => other.filename === candidate.filename).length > 1;
              const label = `${candidate.filename} (${candidate.mime_type}, ${formatFileSize(candidate.size)})${
                hasDuplicateFilename ? ` — ${candidate.id}` : ''
              }`;
              return (
                <option key={candidate.id} value={candidate.id}>
                  {label}
                </option>
              );
            })}
          </select>
        </label>
      )}
      {resolution.kind !== 'ready' && resolution.kind !== 'ambiguous_artifacts' && (
        <p className="proposal-not-actionable-explanation">{nonActionableExplanation}</p>
      )}

      {proposal.reason && (
        <div className="proposal-reason">
          <strong>Reason</strong>
          <p>{proposal.reason}</p>
        </div>
      )}

      {resolution.kind === 'ready' && resolution.alreadyLinkedToProposedMilestone && (
        <p className="proposal-status-note">Already linked to this Milestone -- no action needed.</p>
      )}
      {isApproved && (
        <p className="proposal-status-note">
          Approved.
          <br />
          <span className="proposal-status-note-secondary">Application status is not tracked after this session.</span>
        </p>
      )}
      {isRejected && <p className="proposal-status-note">Dismissed.</p>}
      {isConflict && (
        <p className="proposal-status-note">
          {conflictingDecision === 'approved'
            ? 'This proposal was already approved in another session.'
            : 'This proposal was already rejected in another session.'}
        </p>
      )}
      {isMutationFailed && (
        <p className="memory-error">
          Approved, but linking the Artifact failed{errorMessage ? `: ${errorMessage}` : '.'}
        </p>
      )}
      {status === 'error' && errorMessage && <p className="memory-error">{errorMessage}</p>}

      {showActionPanel && (
        <ActionPanel
          message={message}
          onAction={(action) => (action === 'approve' ? onApprove() : onReject())}
          approveDisabled={!canApprove}
          rejectDisabled={!canReject}
          approveLabel={isPending ? 'Linking…' : 'Approve'}
          cancelLabel="Reject"
          description={
            resolution.kind === 'ready' && currentLinkMilestoneTitle && !resolution.alreadyLinkedToProposedMilestone
              ? `Approve will change this Artifact's Milestone link to "${resolution.milestone.title}".`
              : resolution.kind === 'ready'
                ? `Approve will link this Artifact to "${resolution.milestone.title}".`
                : ''
          }
        />
      )}
      {isMutationFailed && (
        <div className="action-buttons">
          <button type="button" className="primary-action" onClick={onRetryApply}>
            Retry applying
          </button>
        </div>
      )}
    </div>
  );
}

// Milestone Status Update Proposal Foundation Phase 1 (see
// docs/decisions/milestone-status-update-proposal-foundation-phase1-adr.md
// SS8): a narrow sibling of ArtifactMilestoneLinkProposalCard above, not a
// generalized "any proposal" card. Computes its own trusted resolution
// (never trusts anything from the parsed model proposal beyond
// milestoneId/proposedStatus) so it renders safely for every
// non-actionable state the ADR defines, and only ever offers Approve when
// resolution succeeds, the proposed status actually differs from the
// current one, the message is currently the backend+parser actionable
// one, and no local status already marks this proposal approved/rejected.
function MilestoneStatusUpdateProposalCard({
  proposal,
  message,
  isActionable,
  selectedProject,
  status,
  errorMessage,
  conflictingDecision,
  onApprove,
  onReject,
  onRetryApply,
  durableDecisionsReady,
  durableDecisionsBadge,
}: {
  proposal: MilestoneStatusUpdateProposal;
  message: Message;
  isActionable: boolean;
  selectedProject: Project | undefined;
  status: MilestoneStatusUpdateProposalStatus | undefined;
  errorMessage: string | undefined;
  // Decision Episode Completion Phase 1 (ADR SS13.3): the actual
  // persisted decision when status === 'conflict'.
  conflictingDecision: WorkspaceUpdateProposalDecision | undefined;
  onApprove: () => void;
  onReject: () => void;
  // Decision Episode Completion Phase 1 (ADR SS13.1 step 5, SS9): only
  // relevant when status === 'mutation_failed'.
  onRetryApply: () => void;
  // Durable Decision Hydration Phase 1 (ADR SS12, SS24): required, not
  // optional -- Approve/Reject are only ever actionable once the active
  // Chat's durable decision history is known.
  durableDecisionsReady: boolean;
  durableDecisionsBadge: string;
}) {
  const resolution = resolveMilestoneStatusUpdateProposal(proposal, selectedProject);
  const isPending = status === 'pending';
  const isApproved = status === 'approved';
  const isRejected = status === 'rejected';
  const isConflict = status === 'conflict';
  const isMutationFailed = status === 'mutation_failed';

  const nonActionableExplanation = (() => {
    switch (resolution.kind) {
      case 'no_project':
        return 'No active Project is selected. This proposal cannot be resolved right now.';
      case 'unknown_milestone':
        return 'The proposed Milestone no longer exists in this Project.';
      case 'ready':
        return undefined;
    }
  })();

  // Durable Decision Hydration Phase 1 (ADR SS12, SS24): the pre-gate
  // shape, unchanged from before this phase.
  const wouldBeActionableIfReady =
    isActionable &&
    !isPending &&
    !isApproved &&
    !isRejected &&
    !isConflict &&
    !isMutationFailed &&
    resolution.kind === 'ready' &&
    !resolution.alreadyAtProposedStatus;
  const canApprove = durableDecisionsReady && wouldBeActionableIfReady;

  return (
    <div
      className={`proposal-card milestone-status-update-proposal-card${canApprove || isPending ? ' proposal-card-pending' : ''}`}
    >
      <div className="proposal-card-header">
        <strong>Update Milestone Status</strong>
        <span>{workspaceProposalTypeLabels[proposal.proposalType]}</span>
        {(wouldBeActionableIfReady || isPending) && (
          <span className="proposal-pending-badge">{durableDecisionsBadge}</span>
        )}
      </div>

      {resolution.kind === 'ready' ? (
        <dl className="proposal-meta">
          <div>
            <dt>Milestone</dt>
            <dd>{resolution.milestone.title}</dd>
          </div>
          <div>
            <dt>Current status</dt>
            <dd>{resolution.milestone.status || 'Not set'}</dd>
          </div>
          <div>
            <dt>Proposed status</dt>
            <dd>{proposal.proposedStatus}</dd>
          </div>
        </dl>
      ) : (
        <p className="proposal-not-actionable-explanation">{nonActionableExplanation}</p>
      )}

      {proposal.reason && (
        <div className="proposal-reason">
          <strong>Reason</strong>
          <p>{proposal.reason}</p>
        </div>
      )}

      {resolution.kind === 'ready' && resolution.alreadyAtProposedStatus && (
        <p className="proposal-status-note">Already at this status -- no action needed.</p>
      )}
      {isApproved && (
        <p className="proposal-status-note">
          Approved.
          <br />
          <span className="proposal-status-note-secondary">Application status is not tracked after this session.</span>
        </p>
      )}
      {isRejected && <p className="proposal-status-note">Dismissed.</p>}
      {isConflict && (
        <p className="proposal-status-note">
          {conflictingDecision === 'approved'
            ? 'This proposal was already approved in another session.'
            : 'This proposal was already rejected in another session.'}
        </p>
      )}
      {isMutationFailed && (
        <p className="memory-error">
          Approved, but updating the Milestone status failed{errorMessage ? `: ${errorMessage}` : '.'}
        </p>
      )}
      {status === 'error' && errorMessage && <p className="memory-error">{errorMessage}</p>}

      {(canApprove || isPending) && (
        <ActionPanel
          message={message}
          onAction={(action) => (action === 'approve' ? onApprove() : onReject())}
          disabled={isPending}
          approveLabel={isPending ? 'Updating…' : 'Approve'}
          cancelLabel="Reject"
          description={
            resolution.kind === 'ready'
              ? `Approve will change this Milestone's status to "${proposal.proposedStatus}".`
              : ''
          }
        />
      )}
      {isMutationFailed && (
        <div className="action-buttons">
          <button type="button" className="primary-action" onClick={onRetryApply}>
            Retry applying
          </button>
        </div>
      )}
    </div>
  );
}

// Capability-based, not agent-id-based: whether an agent has any provider
// exposing a real interactive Runtime/Console session at all. This is the
// one signal that distinguishes Aider's case (installed, not chat-selectable,
// but a real Console session exists) from Qwen's case (installed, not
// chat-selectable, and no Console session exists either -- chat execution
// activation is simply pending). Every readiness/guard message below reads
// this instead of assuming "not chat-selectable" always means "Console-only".
function agentHasTerminalCapability(agent: AgentInfo): boolean {
  return Boolean(agent.providers?.some((provider) => provider.surfaces.selectable_terminal));
}

function isConsoleOnlyAgent(agent: AgentInfo): boolean {
  return agentHasTerminalCapability(agent) && !agent.selectable;
}

function formatAgentOptionLabel(agent: AgentInfo): string {
  return isConsoleOnlyAgent(agent) ? `${agent.name} (Console-only)` : agent.name;
}

// Capability-based composer guard text for a non-selectable active agent.
// Case A (Console-only, e.g. Aider): a real Runtime/Console session exists,
// so pointing the user at Console is accurate. Case B (e.g. Qwen Code CLI):
// no Console session exists either, so the message must say the agent
// itself isn't activated yet rather than suggesting a nonexistent Console
// alternative. Callers are expected to only call this for a non-selectable
// agent.
function getAgentChatGuardMessage(agent: AgentInfo): string {
  if (isConsoleOnlyAgent(agent)) {
    return `${agent.name} is Console-only and cannot be used for Chat. Switch to Console to start a Runtime session or select a chat-capable agent.`;
  }
  return `${agent.name} is not yet activated for Chat. Select a chat-capable agent instead.`;
}

function formatAuthMethodLabel(authMethod: string): string {
  switch (authMethod) {
    case 'cli_login':
      return 'CLI login';
    case 'env_var':
      return 'Server environment variable';
    case 'none':
      return 'No authentication required';
    case 'not_supported':
      return 'Authentication not supported';
    default:
      return authMethod || 'Authentication';
  }
}

function getAgentReadiness(agent: AgentInfo, checkResult?: AgentDiscoveryResult): AgentReadiness {
  const discoveryInstalled = checkResult?.installed === true;
  const installed = agent.installed || discoveryInstalled;
  const authenticated = agent.authenticated;
  const selectable = agent.selectable;
  const runtimeAvailable = agent.runtime_available;
  const runtimeStatus = runtimeAvailable ? agent.status : 'not connected';
  const lastChecked = checkResult?.checked_at ?? agent.last_check;

  // selectable is the backend-computed source of truth for "can a new chat
  // be created with this agent" (installed + authenticated + actual chat
  // execution support). It is intentionally distinct from runtime_available,
  // which only reflects whether a Runtime execution adapter is registered.
  if (selectable) {
    return {
      installed,
      authenticated,
      runtimeStatus,
      lastChecked,
      availability: {
        label: 'Ready for chat',
        summary: runtimeAvailable
          ? 'Available for new chats. Execution mode supported.'
          : 'Available for new chats.',
        nextStep: '',
        checklist: runtimeAvailable
          ? ['Installed', 'Authenticated', 'Execution mode supported']
          : ['Installed', 'Authenticated', 'Chat selectable'],
        actionHelp: 'Runtime is connected. Management actions are not wired in this phase.',
        isReady: true,
      },
    };
  }

  if (installed && authenticated) {
    // Case A: a real interactive Runtime/Console session exists (Aider
    // today) -- chat is unavailable, but Console is a genuine alternative.
    if (agentHasTerminalCapability(agent)) {
      return {
        installed,
        authenticated,
        runtimeStatus,
        lastChecked,
        availability: {
          label: 'Installed but chat not connected',
          summary: 'Chat execution is not connected.',
          nextStep: 'Runtime integration required.',
          checklist: ['Installed', 'Authenticated', 'Cannot be selected yet'],
          actionHelp: 'Chat execution for this runtime has not been activated on the platform yet.',
          isReady: false,
        },
      };
    }

    // Case B: no Runtime/Console session exists for this agent either --
    // the only missing piece is platform-side chat execution activation,
    // not Runtime wiring. Telling the user to "switch to Console" here
    // would be a dead end (Qwen Code CLI today: installed, authenticated,
    // execution_supported=false, terminal_supported=false).
    return {
      installed,
      authenticated,
      runtimeStatus,
      lastChecked,
      availability: {
        label: 'Installed but not activated',
        summary: 'Chat execution has not been activated on the platform yet.',
        nextStep: 'Chat execution activation is pending.',
        checklist: ['Installed', 'Authenticated', 'Cannot be selected yet'],
        actionHelp: 'This agent has no Console session; chat execution for it is not enabled yet.',
        isReady: false,
      },
    };
  }

  if (!installed) {
    return {
      installed,
      authenticated,
      runtimeStatus,
      lastChecked,
      availability: {
        label: 'Not installed',
        summary: 'Runtime integration is not connected yet.',
        nextStep: 'Install the required CLI, then check again.',
        checklist: ['Not installed', 'Actions disabled', 'Cannot be selected yet'],
        actionHelp: 'Check, configure, and authenticate actions are disabled for placeholder agents.',
        isReady: false,
      },
    };
  }

  if (!authenticated) {
    return {
      installed,
      authenticated,
      runtimeStatus,
      lastChecked,
      availability: {
        label: 'Not authenticated',
        summary: 'Runtime is installed but authentication is not connected.',
        nextStep: 'Complete authentication for this runtime.',
        checklist: ['Installed', 'Not authenticated', 'Cannot be selected yet'],
        actionHelp: 'Authentication is disabled until this runtime is implemented.',
        isReady: false,
      },
    };
  }

  return {
    installed,
    authenticated,
    runtimeStatus,
    lastChecked,
    availability: {
      label: 'Placeholder / coming soon',
      summary: 'Runtime is not available for chat execution yet.',
      nextStep: 'No action available yet.',
      checklist: ['Unavailable', 'Cannot be selected yet'],
      actionHelp: 'Actions are disabled until this runtime is implemented.',
      isReady: false,
    },
  };
}

function buildAgentHealthSnapshot(
  agents: AgentInfo[],
  checkStates: Record<string, AgentCheckState>,
  events: BackendDiagnosticsEvent[],
): AgentHealthSnapshotEntry[] {
  return agents.map((agent) => {
    const readiness = getAgentReadiness(agent, checkStates[agent.id]?.result);
    const health = buildAgentHealthFromEventsOnly(agent, readiness, events);
    return {
      agent_id: agent.id,
      agent_name: agent.name,
      health_state: health.state,
      failures: health.failures,
      timeouts: health.timeouts,
      runtime_sessions: health.runtimeSessions,
      audit_warnings: health.auditWarnings,
    };
  });
}

function safeExportTimestamp(date = new Date()): string {
  return date.toISOString().slice(0, 19).replace('T', '-').replace(/:/g, '-');
}

function downloadJsonFile(filename: string, json: string) {
  const url = URL.createObjectURL(new Blob([json], { type: 'application/json' }));
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}

function AgentsOverlay({
  agents,
  checkStates,
  events,
  eventsError,
  chatRunHistory,
  chatRunHistoryError,
  onViewEvents,
  onCheck,
  onClose,
}: {
  agents: AgentInfo[];
  checkStates: Record<string, AgentCheckState>;
  events: BackendDiagnosticsEvent[];
  eventsError: string;
  // Agent Health Durable History Foundation Phase 1 (docs/decisions/
  // agent-health-durable-history-foundation-phase1-adr.md section 4.1/4.7):
  // the durable, Workspace-scoped Chat Run history for the currently
  // selected Workspace, resolved by the caller -- null when no Workspace is
  // selected or the data is not currently available.
  chatRunHistory: ChatRunHistoryRecord[] | null;
  chatRunHistoryError: string;
  onViewEvents: () => void;
  onCheck: (agentId: string) => void;
  onClose: () => void;
}) {
  const [setupGuidance, setSetupGuidance] = useState<{ agentId: string; kind: 'configure' | 'authenticate' } | null>(null);
  const [detailsAgentId, setDetailsAgentId] = useState('');

  return (
    <div className="overlay-backdrop" role="presentation">
      <section className="agents-overlay" aria-label="Agents" aria-modal="true" role="dialog">
        <div className="agents-view-header">
          <div>
            <h2>Agents</h2>
            <p>Manage coding agents, authentication, execution modes, diagnostics, and configuration.</p>
          </div>
          <button type="button" className="overlay-close-icon" aria-label="Close Agents" onClick={onClose}>
            ×
          </button>
        </div>
        <div className="agents-setup-policy">
          Credentials and secrets are configured directly on the server/VPS. This UI never asks for or stores third-party API keys.
        </div>
        <div className="agent-card-grid">
          {agents.map((agent) => {
            const checkState = checkStates[agent.id];
            const checkResult = checkState?.result;
            const readiness = getAgentReadiness(agent, checkResult);
            const availability = readiness.availability;
            const health = buildAgentHealth(agent, readiness, events, chatRunHistory);
            const checkButtonDisabled = !agent.discovery_supported || checkState?.isChecking;
            const providersWithInstallGuidance = agent.providers?.filter((provider) => provider.install_instructions.length > 0) ?? [];
            const providersWithAuthGuidance = agent.providers?.filter((provider) => provider.auth_instructions.length > 0) ?? [];
            const canShowConfigure = providersWithInstallGuidance.length > 0;
            const canShowAuthentication = providersWithAuthGuidance.length > 0;
            const isSetupGuidanceOpen = setupGuidance?.agentId === agent.id;
            const visibleGuidanceProviders =
              setupGuidance?.kind === 'configure' ? providersWithInstallGuidance : providersWithAuthGuidance;
            const isDetailsOpen = detailsAgentId === agent.id;
            const hasDetails = (agent.providers && agent.providers.length > 0) || Boolean(checkResult) || Boolean(checkState?.error);
            return (
              <article key={agent.id} className={availability.isReady ? 'agent-card ready' : 'agent-card unavailable'}>
                <div className="agent-card-header">
                  <div>
                    <h3>{agent.name}</h3>
                    <span>{agent.id}</span>
                  </div>
                  <strong>{availability.label}</strong>
                </div>
                <div className={`agent-health health-${health.state.toLowerCase().replace(/\s+/g, '-')}`}>
                  <div className="agent-health-header">
                    <span>Agent Health</span>
                    <strong>{health.state}</strong>
                  </div>
                  <div className="agent-health-counts" aria-label={`${agent.name} health event counts`}>
                    <span>failures: {health.failures}</span>
                    <span>timeouts: {health.timeouts}</span>
                    <span>runtime sessions: {health.runtimeSessions}</span>
                    <span>audit warnings: {health.auditWarnings}</span>
                  </div>
                  {eventsError && <p>{eventsError}</p>}
                  {chatRunHistoryError && <p>{chatRunHistoryError}</p>}
                </div>
                <dl className="agent-card-answer">
                  <div>
                    <dt>Status</dt>
                    <dd>{availability.label}</dd>
                  </div>
                  <div>
                    <dt>Reason</dt>
                    <dd>{availability.summary}</dd>
                  </div>
                  {availability.nextStep && (
                    <div>
                      <dt>Next step</dt>
                      <dd>{availability.nextStep}</dd>
                    </div>
                  )}
                </dl>
                <dl className="agent-card-meta">
                  <div>
                    <dt>Installed</dt>
                    <dd>{readiness.installed ? 'Yes' : 'No'}</dd>
                  </div>
                  <div>
                    <dt>Authenticated</dt>
                    <dd>{readiness.authenticated ? 'Yes' : 'No'}</dd>
                  </div>
                  <div>
                    <dt>Default</dt>
                    <dd>{agent.is_default ? 'Yes' : 'No'}</dd>
                  </div>
                  <div>
                    <dt>Last Check</dt>
                    <dd>{readiness.lastChecked ? new Date(readiness.lastChecked).toLocaleString() : 'Never'}</dd>
                  </div>
                </dl>
                <div className="agent-card-actions" aria-label={`Actions for ${agent.name}`}>
                  <button
                    type="button"
                    disabled={checkButtonDisabled}
                    onClick={() => onCheck(agent.id)}
                    title={agent.discovery_supported ? 'Check local executable path and version.' : availability.actionHelp}
                  >
                    {checkState?.isChecking ? 'Checking' : 'Check'}
                  </button>
                  <button
                    type="button"
                    disabled={!canShowConfigure}
                    onClick={() =>
                      setSetupGuidance((current) =>
                        current?.agentId === agent.id && current.kind === 'configure'
                          ? null
                          : { agentId: agent.id, kind: 'configure' },
                      )
                    }
                    title={canShowConfigure ? 'Show server setup instructions.' : availability.actionHelp}
                  >
                    Configure
                  </button>
                  <button
                    type="button"
                    disabled={!canShowAuthentication}
                    onClick={() =>
                      setSetupGuidance((current) =>
                        current?.agentId === agent.id && current.kind === 'authenticate'
                          ? null
                          : { agentId: agent.id, kind: 'authenticate' },
                      )
                    }
                    title={canShowAuthentication ? 'Show manual authentication instructions.' : availability.actionHelp}
                  >
                    Authenticate
                  </button>
                  <button type="button" onClick={onViewEvents}>
                    View events
                  </button>
                  <span>{agent.discovery_supported ? 'Check detects local executable path and version only.' : availability.actionHelp}</span>
                </div>
                {isSetupGuidanceOpen && setupGuidance && (
                  <div className="agent-setup-guidance" aria-label={`${agent.name} setup guidance`}>
                    <strong>{setupGuidance.kind === 'configure' ? 'Server setup' : 'Manual authentication'}</strong>
                    <p>Run these steps manually on the server/VPS. This web UI does not execute setup or authentication commands.</p>
                    {visibleGuidanceProviders.map((provider) => {
                      const instructions =
                        setupGuidance.kind === 'configure' ? provider.install_instructions : provider.auth_instructions;
                      return (
                        <section key={provider.id}>
                          <h4>
                            {provider.name}
                            {setupGuidance.kind === 'authenticate' ? ` · ${formatAuthMethodLabel(provider.auth_method)}` : ''}
                          </h4>
                          <ol>
                            {instructions.map((instruction) => (
                              <li key={instruction}>{instruction}</li>
                            ))}
                          </ol>
                        </section>
                      );
                    })}
                  </div>
                )}
                {hasDetails && (
                  <button
                    type="button"
                    className="agent-card-details-toggle"
                    aria-expanded={isDetailsOpen}
                    onClick={() => setDetailsAgentId((current) => (current === agent.id ? '' : agent.id))}
                  >
                    {isDetailsOpen ? 'Hide details' : 'Show details'}
                  </button>
                )}
                {isDetailsOpen && (
                  <div className="agent-card-details" aria-label={`${agent.name} diagnostics`}>
                    <div className="agent-availability-list" aria-label={`${agent.name} availability`}>
                      {availability.checklist.map((item) => (
                        <span key={item}>{item}</span>
                      ))}
                    </div>
                    {agent.providers && agent.providers.length > 0 && (
                      <section className="agent-provider-list" aria-label={`${agent.name} providers`}>
                        <h4>Providers (diagnostics)</h4>
                        {agent.providers.map((provider) => (
                          <div key={provider.id} className="agent-provider-row">
                            <div className="agent-provider-header">
                              <strong>{provider.name}</strong>
                              <span>{provider.id}</span>
                            </div>
                            <div className="agent-provider-chips">
                              <span>{provider.readiness.label}</span>
                              <span>{provider.auth.configured ? 'Configured' : 'Not configured'}</span>
                              <span>Auth: {provider.auth.state}</span>
                              {provider.runtime.type && <span>Runtime: {provider.runtime.type}</span>}
                              <span>Runtime: {provider.runtime.connected ? 'connected' : 'not connected'}</span>
                              <span>Execution: {provider.runtime.execution_supported ? 'supported' : 'not supported'}</span>
                              <span>Terminal: {provider.runtime.terminal_supported ? 'supported' : 'not supported'}</span>
                              <span>Chat: {provider.surfaces.selectable_chat ? 'selectable' : 'not selectable'}</span>
                              <span>Terminal surface: {provider.surfaces.selectable_terminal ? 'selectable' : 'not selectable'}</span>
                            </div>
                            {provider.supported_models.length > 0 && (
                              <p>Models: {provider.supported_models.join(', ')}</p>
                            )}
                            {provider.readiness.description && <p>{provider.readiness.description}</p>}
                            {provider.notes && <p>{provider.notes}</p>}
                          </div>
                        ))}
                      </section>
                    )}
                    {(checkResult || checkState?.error) && (
                      <div className="agent-discovery-result" aria-label={`${agent.name} discovery result`}>
                        {checkResult ? (
                          <>
                            <div>
                              <strong>{checkResult.status}</strong>
                              <span>{checkResult.message}</span>
                            </div>
                            {checkResult.executable && <p>Path: {checkResult.executable}</p>}
                            {checkResult.version && <p>Version: {checkResult.version}</p>}
                            <p>Last checked: {new Date(checkResult.checked_at).toLocaleString()}</p>
                            {checkResult.error && <p>Error: {checkResult.error}</p>}
                          </>
                        ) : (
                          <p>Error: {checkState?.error}</p>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </article>
            );
          })}
        </div>
        <div className="overlay-footer">
          <button type="button" onClick={onClose}>
            Close
          </button>
        </div>
      </section>
    </div>
  );
}

// Small reusable modal shell (backdrop + dialog surface): the same
// overlay-backdrop/modal-backdrop + role="dialog" pattern already used by
// DeleteChatModal/the private TargetServerModal/MemoryPanel/DebugLogsOverlay,
// factored out so a new dialog does not need to hand-roll it again.
// Clicking the backdrop closes the dialog, matching MemoryPanel's
// existing convention.
function RunErrorStrip({
  notice,
  detailsButtonRef,
  onOpenDetails,
  onDismiss,
}: {
  notice: RunErrorNotice;
  detailsButtonRef: React.RefObject<HTMLButtonElement>;
  onOpenDetails: () => void;
  onDismiss: () => void;
}) {
  return (
    <div className="run-error-strip" role="status">
      <span className="run-error-strip-indicator" aria-hidden="true">
        !
      </span>
      <span className="run-error-strip-summary" title="Last Run failed">
        {summarizeRunError(notice.message)}
      </span>
      <button type="button" className="run-error-strip-action" ref={detailsButtonRef} onClick={onOpenDetails}>
        Details
      </button>
      <button
        type="button"
        className="run-error-strip-dismiss"
        aria-label="Dismiss Run error"
        title="Dismiss"
        onClick={onDismiss}
      >
        ×
      </button>
    </div>
  );
}

// Full Run error overlay (ADR SS11). Rendered from the live notice, so it never
// fetches; opening/closing it never changes the notice's dismissed state.
function RunErrorOverlay({ notice, onClose }: { notice: RunErrorNotice; onClose: () => void }) {
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLElement>(null);
  const [copyStatus, setCopyStatus] = useState('');

  useEffect(() => {
    closeButtonRef.current?.focus();
  }, []);

  function handleKeyDown(event: React.KeyboardEvent) {
    if (event.key === 'Escape') {
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key !== 'Tab' || !dialogRef.current) return;
    const focusable = Array.from(dialogRef.current.querySelectorAll<HTMLElement>('button:not([disabled]), pre[tabindex]'));
    if (focusable.length === 0) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  async function copyMessage() {
    const copied = await copyTextWithFallback(notice.message, navigator.clipboard, document);
    setCopyStatus(copied ? 'Copied' : 'Copy failed');
  }

  return (
    <div
      className="overlay-backdrop modal-backdrop"
      role="presentation"
      onClick={onClose}
      onKeyDown={handleKeyDown}
    >
      <section
        className="artifacts-modal run-error-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="run-error-modal-title"
        ref={dialogRef}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="artifacts-modal-header">
          <div className="run-error-modal-heading">
            <h2 id="run-error-modal-title">Run failed</h2>
            <span>
              Run {notice.runId}
              {notice.completedAtMs !== null ? ` · ${new Date(notice.completedAtMs).toLocaleString()}` : ''}
            </span>
          </div>
        </div>
        <pre className="run-error-modal-body" tabIndex={0}>
          {notice.message}
        </pre>
        <div className="artifacts-modal-actions">
          <span className="run-error-modal-copy-status" role="status">
            {copyStatus}
          </span>
          <button type="button" onClick={() => void copyMessage()}>
            Copy
          </button>
          <button type="button" ref={closeButtonRef} onClick={onClose}>
            Close
          </button>
        </div>
      </section>
    </div>
  );
}

function DeleteChatModal({
  chat,
  onCancel,
  onDelete,
}: {
  chat: ChatSummary;
  onCancel: () => void;
  onDelete: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation">
      <section className="confirm-modal" role="dialog" aria-modal="true" aria-labelledby="delete-chat-title">
        <h2 id="delete-chat-title">Delete Chat</h2>
        <p>Delete chat "{chat.title}"?</p>
        <span>This action cannot be undone.</span>
        <div className="confirm-actions">
          <button type="button" className="secondary-action" onClick={onCancel}>
            Cancel
          </button>
          <button type="button" className="danger-action" onClick={onDelete}>
            Delete
          </button>
        </div>
      </section>
    </div>
  );
}

function RemoveProjectConfirmModal({
  project,
  workspacePath,
  error,
  isRemoving,
  onCancel,
  onConfirm,
}: {
  project: Project;
  workspacePath: string;
  error: string;
  isRemoving: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation">
      <section className="confirm-modal project-remove-modal" role="dialog" aria-modal="true" aria-labelledby="remove-project-title">
        <h2 id="remove-project-title">Remove Project</h2>
        <p>Remove "{project.name}" from the platform?</p>
        <p>This removes the project from your project list. It does not delete any files.</p>
        <p>Workspace files at {workspacePath} are NOT deleted.</p>
        <p>Chats, chat history, and execution history for this project will no longer be reachable through the platform after this.</p>
        <p>
          Artifacts and Memory documents remain recoverable — create or point another Project at the same workspace
          path to see them again.
        </p>
        <p>This cannot be undone from within the platform.</p>
        {error && (
          <div className="project-remove-error" role="alert">
            {error}
          </div>
        )}
        <div className="confirm-actions">
          <button type="button" className="secondary-action" onClick={onCancel} disabled={isRemoving}>
            Cancel
          </button>
          <button type="button" className="danger-action" onClick={onConfirm} disabled={isRemoving}>
            {isRemoving ? 'Removing…' : 'Remove Project'}
          </button>
        </div>
      </section>
    </div>
  );
}

function DeleteMilestoneConfirmModal({
  milestone,
  error,
  isDeleting,
  onCancel,
  onConfirm,
}: {
  milestone: ProjectMilestone;
  error: string;
  isDeleting: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation">
      <section className="confirm-modal" role="dialog" aria-modal="true" aria-labelledby="delete-milestone-title">
        <h2 id="delete-milestone-title">Delete Milestone</h2>
        <p>Milestone: "{milestone.title}"</p>
        <p>
          Deleting this milestone will permanently remove the milestone. Linked artifacts will NOT be deleted, but
          their association with this milestone will be removed. Are you sure you want to continue?
        </p>
        <p>Are you sure you want to delete this milestone?</p>
        {error && (
          <div className="project-remove-error" role="alert">
            {error}
          </div>
        )}
        <div className="confirm-actions">
          <button type="button" className="secondary-action" onClick={onCancel} disabled={isDeleting}>
            Cancel
          </button>
          <button type="button" className="danger-action" onClick={onConfirm} disabled={isDeleting}>
            {isDeleting ? 'Deleting…' : 'Delete Milestone'}
          </button>
        </div>
      </section>
    </div>
  );
}

function RuntimeSafetyNoticeModal({
  onCancel,
  onStart,
}: {
  onCancel: () => void;
  onStart: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation">
      <section className="confirm-modal runtime-safety-modal" role="dialog" aria-modal="true" aria-labelledby="runtime-safety-title">
        <h2 id="runtime-safety-title">Start Console Session</h2>
        <p>{runtimeSafetyNoticeText}</p>
        <div className="confirm-actions">
          <button type="button" className="secondary-action" onClick={onCancel}>
            Cancel
          </button>
          <button type="button" className="primary-action" onClick={onStart}>
            Start
          </button>
        </div>
      </section>
    </div>
  );
}

function AgentTaskModal({
  prompt,
  error,
  isStarting,
  onPromptChange,
  onCancel,
  onStart,
}: {
  prompt: string;
  error: string;
  isStarting: boolean;
  onPromptChange: (prompt: string) => void;
  onCancel: () => void;
  onStart: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop agent-interaction-backdrop" role="presentation">
      <section
        className="agent-interaction-task-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="agent-interaction-task-title"
      >
        <h2 id="agent-interaction-task-title">Start Agent Task</h2>
        <label className="agent-interaction-prompt-field">
          <span>Task prompt</span>
          <textarea
            autoFocus
            maxLength={20_000}
            value={prompt}
            placeholder="Describe the task Codex should perform."
            disabled={isStarting}
            onChange={(event) => onPromptChange(event.target.value)}
          />
        </label>
        {error && (
          <div className="agent-interaction-error" role="alert">
            {error}
          </div>
        )}
        <div className="agent-interaction-actions">
          <button type="button" className="secondary-action" disabled={isStarting} onClick={onCancel}>
            Cancel
          </button>
          <button
            type="button"
            className="primary-action"
            disabled={isStarting || !prompt.trim()}
            onClick={onStart}
          >
            {isStarting ? 'Starting…' : 'Start'}
          </button>
        </div>
      </section>
    </div>
  );
}

function AgentApprovalOverlay({
  request,
  error,
  isActionPending,
  onDecision,
  onStop,
}: {
  request: AgentInteractionPendingRequest;
  error: string;
  isActionPending: boolean;
  onDecision: (decision: AgentInteractionDecision) => void;
  onStop: () => void;
}) {
  const supports = (decision: AgentInteractionDecision) => request.options.includes(decision);

  return (
    <div className="overlay-backdrop modal-backdrop agent-interaction-backdrop" role="presentation">
      <section
        className="agent-interaction-approval-overlay"
        role="dialog"
        aria-modal="true"
        aria-labelledby="agent-interaction-approval-title"
      >
        <div className="agent-interaction-heading">
          <span>Codex · Permission required</span>
          <h2 id="agent-interaction-approval-title">Agent Approval</h2>
        </div>
        <dl className="agent-interaction-request-details">
          <div>
            <dt>Command</dt>
            <dd><code>{request.command || 'Command unavailable'}</code></dd>
          </div>
          <div>
            <dt>Reason</dt>
            <dd>{request.reason || 'No reason provided.'}</dd>
          </div>
        </dl>
        {error && (
          <div className="agent-interaction-error" role="alert">
            {error}
          </div>
        )}
        <div className="agent-interaction-actions agent-interaction-decision-actions">
          <button
            type="button"
            className="primary-action"
            disabled={isActionPending || !supports('allow_once')}
            onClick={() => onDecision('allow_once')}
          >
            Allow Once
          </button>
          <button
            type="button"
            disabled={isActionPending || !supports('allow_always')}
            onClick={() => onDecision('allow_always')}
          >
            Allow for Session
          </button>
          <button
            type="button"
            className="agent-interaction-reject-action"
            disabled={isActionPending || !supports('reject_once')}
            onClick={() => onDecision('reject_once')}
          >
            Reject
          </button>
          <button
            type="button"
            className="danger-action"
            disabled={isActionPending}
            onClick={onStop}
          >
            Stop
          </button>
        </div>
      </section>
    </div>
  );
}

// Execution Safety State Foundation Phase 1A: the PTY Runtime half of the
// explicit Continue/Cancel decision the ADR requires after a browser
// disconnect or reload -- modeled on AgentApprovalOverlay's shape, but
// deliberately its own component (see AgentInteractionInterruptedOverlay
// below): the two runtimes stay independent implementations, no shared
// generic "recovery" abstraction.
function RuntimeInterruptedOverlay({
  error,
  onResume,
  onCancel,
}: {
  error: string;
  onResume: () => void;
  onCancel: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop agent-interaction-backdrop" role="presentation">
      <section
        className="agent-interaction-approval-overlay"
        role="dialog"
        aria-modal="true"
        aria-labelledby="runtime-interrupted-title"
      >
        <div className="agent-interaction-heading">
          <span>Console · Connection lost</span>
          <h2 id="runtime-interrupted-title">Resume Console Session?</h2>
        </div>
        <p>
          This Console session was still running when this tab lost its connection (a reload or a closed tab). It has
          not been touched since. Continue to reattach, or Cancel to stop it.
        </p>
        {error && (
          <div className="agent-interaction-error" role="alert">
            {error}
          </div>
        )}
        <div className="agent-interaction-actions agent-interaction-decision-actions">
          <button type="button" className="primary-action" onClick={onResume}>
            Continue
          </button>
          <button type="button" className="danger-action" onClick={onCancel}>
            Cancel
          </button>
        </div>
      </section>
    </div>
  );
}

// ACP Agent Interaction half of the same decision -- see
// RuntimeInterruptedOverlay above for why this is a separate component
// rather than a shared one.
function AgentInteractionInterruptedOverlay({
  isActionPending,
  error,
  onResume,
  onCancel,
}: {
  isActionPending: boolean;
  error: string;
  onResume: () => void;
  onCancel: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop agent-interaction-backdrop" role="presentation">
      <section
        className="agent-interaction-approval-overlay"
        role="dialog"
        aria-modal="true"
        aria-labelledby="agent-interaction-interrupted-title"
      >
        <div className="agent-interaction-heading">
          <span>Codex · Connection lost</span>
          <h2 id="agent-interaction-interrupted-title">Resume Agent Task?</h2>
        </div>
        <p>
          This Agent Task was still running when this tab lost its connection. Continue to resume tracking it, or
          Cancel to stop it.
        </p>
        {error && (
          <div className="agent-interaction-error" role="alert">
            {error}
          </div>
        )}
        <div className="agent-interaction-actions agent-interaction-decision-actions">
          <button type="button" className="primary-action" disabled={isActionPending} onClick={onResume}>
            Continue
          </button>
          <button type="button" className="danger-action" disabled={isActionPending} onClick={onCancel}>
            Cancel
          </button>
        </div>
      </section>
    </div>
  );
}

function FilenameConflictDialog({
  state,
  isSaving,
  onFilenameChange,
  onCancel,
  onSave,
}: {
  state: FilenameConflictState;
  isSaving: boolean;
  onFilenameChange: (filename: string) => void;
  onCancel: () => void;
  onSave: (filename: string) => void;
}) {
  const trimmedFilename = state.filename.trim();

  return (
    <Modal titleId="filename-conflict-title" title="File already exists" onClose={onCancel}>
      <p>A document with this name already exists in Workspace Memory.</p>
      <p>Choose a new filename.</p>
      <label className="filename-conflict-field">
        <span>Filename</span>
        <input
          type="text"
          value={state.filename}
          onChange={(event) => onFilenameChange(event.target.value)}
          disabled={isSaving}
          autoFocus
        />
      </label>
      {state.errorMessage && (
        <div className="memory-error" role="alert">
          {state.errorMessage}
        </div>
      )}
      <div className="confirm-actions">
        <button type="button" className="secondary-action" onClick={onCancel} disabled={isSaving}>
          Cancel
        </button>
        <button
          type="button"
          className="primary-action"
          onClick={() => onSave(trimmedFilename)}
          disabled={isSaving || !trimmedFilename}
        >
          {isSaving ? 'Saving…' : 'Save'}
        </button>
      </div>
    </Modal>
  );
}

// Milestone Creation Confirmation Flow: replaces the old immediate-create
// "+ Add Milestone" button. No POST happens until Save; Cancel and a
// backdrop click both close without creating anything. Reuses the generic
// Modal component and the existing milestoneForm state, the same way
// FilenameConflictDialog above already does for a different form.
function AddMilestoneModal({
  form,
  isSubmitting,
  error,
  onChange,
  onCancel,
  onSave,
}: {
  form: MilestoneFormState;
  isSubmitting: boolean;
  error: string;
  onChange: (form: MilestoneFormState) => void;
  onCancel: () => void;
  onSave: () => void;
}) {
  return (
    <Modal titleId="add-milestone-title" title="Add Milestone" onClose={onCancel}>
      <div className="server-form">
        <label>
          <span>Title</span>
          <input
            value={form.title}
            onChange={(event) => onChange({ ...form, title: event.target.value })}
            disabled={isSubmitting}
            autoFocus
          />
        </label>
        <label>
          <span>Description</span>
          <textarea
            value={form.description}
            onChange={(event) => onChange({ ...form, description: event.target.value })}
            disabled={isSubmitting}
          />
        </label>
        <label>
          <span>Status</span>
          <select
            value={form.status}
            onChange={(event) => onChange({ ...form, status: event.target.value as MilestoneStatus })}
            disabled={isSubmitting}
          >
            <option value="planned">Planned</option>
            <option value="completed">Completed</option>
          </select>
        </label>
        <label>
          <span>Notes</span>
          <textarea
            value={form.notes}
            onChange={(event) => onChange({ ...form, notes: event.target.value })}
            disabled={isSubmitting}
          />
        </label>
      </div>
      {error && (
        <div className="milestone-create-error" role="alert">
          {error}
        </div>
      )}
      <div className="confirm-actions">
        <button type="button" className="secondary-action" onClick={onCancel} disabled={isSubmitting}>
          Cancel
        </button>
        <button type="button" className="primary-action" onClick={onSave} disabled={isSubmitting}>
          {isSubmitting ? 'Saving…' : 'Save'}
        </button>
      </div>
    </Modal>
  );
}

function MemoryPanel({
  documents,
  isUploading,
  deletingDocumentId,
  error,
  onUpload,
  onDelete,
  onClose,
}: {
  documents: WorkspaceMemoryDocument[];
  isUploading: boolean;
  deletingDocumentId: string;
  error: string;
  onUpload: (files: FileList, kind: 'temporary' | 'persistent', expiresAt: string | null) => void;
  onDelete: (documentId: string) => void;
  onClose: () => void;
}) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  // Workspace Memory Foundation Phase 2 (docs/decisions/
  // workspace-memory-foundation-phase2-adr.md SS4.5): upload-time choice
  // only -- resolved to an absolute expires_at at the moment of upload, not
  // stored as a relative duration and not editable after upload.
  const [selectedDuration, setSelectedDuration] = useState<MemoryDocumentDurationValue>('persistent');

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="memory-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="memory-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="memory-modal-header">
          <h2 id="memory-modal-title">Memory</h2>
          <button type="button" className="secondary-action" onClick={onClose}>
            Close
          </button>
        </div>
        {/* First-Run Guidance Foundation Phase 1 (ADR SS9): Memory is
            retained workspace context for future work, not a one-off
            message attachment and not an agent-produced output -- shown
            once, regardless of whether the list below is empty or
            populated. */}
        <p className="memory-modal-guidance">
          Files saved to Memory stay available to your agent across future Chats in this Workspace — different from
          a file attached to just one message.
        </p>
        <label className="memory-duration-label">
          Expiration
          <select
            className="memory-duration-select"
            value={selectedDuration}
            onChange={(event) => setSelectedDuration(event.target.value as MemoryDocumentDurationValue)}
            disabled={isUploading}
          >
            {MEMORY_DOCUMENT_DURATION_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="memory-file-input"
          onChange={(event) => {
            if (event.target.files) {
              const selectedOption = MEMORY_DOCUMENT_DURATION_OPTIONS.find(
                (option) => option.value === selectedDuration,
              );
              const durationMs = selectedOption?.durationMs ?? null;
              const kind: 'temporary' | 'persistent' = durationMs === null ? 'persistent' : 'temporary';
              const expiresAt = durationMs === null ? null : new Date(Date.now() + durationMs).toISOString();
              onUpload(event.target.files, kind, expiresAt);
            }
            event.target.value = '';
          }}
        />
        <button
          type="button"
          className="memory-upload-button"
          onClick={() => fileInputRef.current?.click()}
          disabled={isUploading}
        >
          {isUploading ? 'Uploading…' : 'Upload to Memory'}
        </button>
        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}
        <div className="memory-document-list">
          {documents.length === 0 ? (
            <span className="memory-empty">No memory documents yet.</span>
          ) : (
            documents.map((document) => (
              <div key={document.id} className="memory-document-item">
                <span className="memory-document-name">{document.original_filename}</span>
                <span className="memory-document-size">{formatFileSize(document.size)}</span>
                {document.kind === 'temporary' && (
                  <span className="memory-document-expiry">
                    {document.expires_at
                      ? `Expires ${formatMemoryDocumentExpiresAt(document.expires_at)}`
                      : 'Temporary'}
                  </span>
                )}
                <button
                  type="button"
                  className="danger-action"
                  onClick={() => onDelete(document.id)}
                  disabled={deletingDocumentId === document.id}
                >
                  {deletingDocumentId === document.id ? 'Deleting…' : 'Delete'}
                </button>
              </div>
            ))
          )}
        </div>
      </section>
    </div>
  );
}

function lifecycleFilledEntries(lifecycle: ProjectLifecycle) {
  return [
    { label: 'Goal', value: lifecycle.goal.trim() },
    { label: 'Architecture', value: lifecycle.architecture_notes.trim() },
    { label: 'Stage', value: resolveCurrentStageTitle(lifecycle) },
    { label: 'Progress', value: lifecycle.progress.trim() },
    { label: 'Status', value: lifecycle.status.trim() },
  ].filter((entry) => entry.value.length > 0);
}

function missingLifecycleContext(lifecycle: ProjectLifecycle) {
  const missing: string[] = [];
  if (!lifecycle.goal.trim()) missing.push('Goal is not set.');
  if (!lifecycle.architecture_notes.trim()) missing.push('Architecture notes are empty.');
  if (lifecycle.milestones.length === 0) missing.push('No milestones defined.');
  return missing;
}

function groupRecentSnapshotArtifacts(artifacts: ArtifactReference[]): SnapshotArtifactGroup[] {
  const groups = new Map<string, SnapshotArtifactGroup>();
  artifacts.slice(0, snapshotRecentArtifactLimit).forEach((artifact) => {
    const existing = groups.get(artifact.filename);
    if (existing) {
      existing.count += 1;
      existing.totalSize += artifact.size;
      if (!existing.mimeTypes.includes(artifact.mime_type)) existing.mimeTypes.push(artifact.mime_type);
      return;
    }

    groups.set(artifact.filename, {
      filename: artifact.filename,
      count: 1,
      mimeTypes: [artifact.mime_type],
      totalSize: artifact.size,
    });
  });
  return Array.from(groups.values());
}

function formatSnapshotArtifactGroup(group: SnapshotArtifactGroup) {
  return group.count > 1 ? `${group.count}× ${group.filename}` : group.filename;
}

function formatSnapshotCopyText(snapshot: WorkspaceSnapshot) {
  const lifecycleEntries = lifecycleFilledEntries(snapshot.lifecycle);
  const missingContext = missingLifecycleContext(snapshot.lifecycle);
  const artifactGroups = groupRecentSnapshotArtifacts(snapshot.artifacts);
  const lines = [
    'Workspace Context Snapshot',
    `Generated: ${new Date(snapshot.generated_at).toLocaleString()}`,
    `Project: ${snapshot.project_name}`,
    `Workspace: ${snapshot.workspace_name}`,
    `Stage: ${resolveCurrentStageTitle(snapshot.lifecycle) || 'Not set'}`,
    `Status: ${snapshot.lifecycle.status.trim() || 'Not set'}`,
    `Milestones: ${snapshot.lifecycle.milestones.length}`,
    `Memory documents: ${snapshot.memory_document_count}`,
    `Artifacts: ${snapshot.artifact_count}`,
    `Active runtime sessions: ${snapshot.active_runtime_sessions.length}`,
    '',
    'Lifecycle',
  ];

  if (lifecycleEntries.length > 0) {
    lifecycleEntries.forEach((entry) => lines.push(`${entry.label}: ${entry.value}`));
  } else {
    lines.push('No lifecycle fields are filled.');
  }

  if (missingContext.length > 0) {
    lines.push('', 'Missing project context');
    missingContext.forEach((item) => lines.push(`- ${item}`));
  }

  if (snapshot.lifecycle.milestones.length > 0) {
    lines.push('', 'Milestones');
    snapshot.lifecycle.milestones.forEach((milestone) => {
      lines.push(`- ${milestone.title} (${milestone.status})`);
      if (milestone.description.trim()) lines.push(`  Description: ${milestone.description.trim()}`);
      if (milestone.notes.trim()) lines.push(`  Notes: ${milestone.notes.trim()}`);
    });
  }

  lines.push('', `Memory (${snapshot.memory_document_count})`);
  if (snapshot.memory_documents.length > 0) {
    snapshot.memory_documents.forEach((document) =>
      lines.push(`- ${document.original_filename} (${document.mime_type}, ${formatFileSize(document.size)})`),
    );
  } else {
    lines.push('No memory documents.');
  }

  lines.push('', `Artifacts (${snapshot.artifact_count} total, latest ${Math.min(snapshot.artifact_count, snapshotRecentArtifactLimit)} shown)`);
  if (artifactGroups.length > 0) {
    artifactGroups.forEach((group) =>
      lines.push(`- ${formatSnapshotArtifactGroup(group)} (${group.mimeTypes.join(', ')}, ${formatFileSize(group.totalSize)})`),
    );
  } else {
    lines.push('No artifacts.');
  }

  lines.push('', `Active Runtime Sessions (${snapshot.active_runtime_sessions.length})`);
  if (snapshot.active_runtime_sessions.length > 0) {
    snapshot.active_runtime_sessions.forEach((session) =>
      lines.push(`- ${session.agent_id} / ${session.provider_id} (${session.status}, updated ${new Date(session.updated_at).toLocaleString()})`),
    );
  } else {
    lines.push('No active runtime sessions.');
  }

  return lines.join('\n');
}

function SnapshotPanel({
  snapshot,
  isLoading,
  error,
  onRefresh,
  onClose,
  projects,
  selectedProjectId,
  selectedWorkspaceId,
  onSelectProject,
  onSelectWorkspace,
}: {
  snapshot: WorkspaceSnapshot | null;
  isLoading: boolean;
  error: string;
  onRefresh: () => void;
  onClose: () => void;
  // Phase 9 ADR SS5.3/SS4 Option H: Snapshot navigation reuses the
  // already-existing platform selection mechanism verbatim -- these five
  // props are exactly selectProject()/the new selectWorkspace()'s own
  // inputs, not a second, Snapshot-local selector.
  projects: Project[];
  selectedProjectId: string;
  selectedWorkspaceId: string;
  onSelectProject: (project: Project) => void;
  onSelectWorkspace: (workspaceId: string) => void;
}) {
  const lifecycle = snapshot?.lifecycle;
  const lifecycleEntries = lifecycle ? lifecycleFilledEntries(lifecycle) : [];
  const missingContext = lifecycle ? missingLifecycleContext(lifecycle) : [];
  const artifactGroups = snapshot ? groupRecentSnapshotArtifacts(snapshot.artifacts) : [];
  const [copyStatus, setCopyStatus] = useState('');

  const currentProjectIndex = projects.findIndex((project) => project.id === selectedProjectId);
  const currentProject = currentProjectIndex >= 0 ? projects[currentProjectIndex] : undefined;
  const currentWorkspaceIndex = currentProject
    ? currentProject.workspaces.findIndex((workspace) => workspace.id === selectedWorkspaceId)
    : -1;

  function goToProject(offset: number) {
    if (projects.length === 0 || currentProjectIndex < 0) return;
    const nextIndex = (currentProjectIndex + offset + projects.length) % projects.length;
    onSelectProject(projects[nextIndex]);
  }

  function goToWorkspace(offset: number) {
    if (!currentProject || currentProject.workspaces.length === 0 || currentWorkspaceIndex < 0) return;
    const workspaces = currentProject.workspaces;
    const nextIndex = (currentWorkspaceIndex + offset + workspaces.length) % workspaces.length;
    onSelectWorkspace(workspaces[nextIndex].id);
  }

  async function copySnapshot() {
    if (!snapshot) return;
    setCopyStatus('');
    try {
      await copyTextToClipboard(formatSnapshotCopyText(snapshot));
      setCopyStatus('Copied');
    } catch {
      setCopyStatus('Copy failed');
    }
  }

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="snapshot-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="snapshot-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="snapshot-modal-header">
          <div>
            <h2 id="snapshot-modal-title">Snapshot</h2>
            <span>Read-only Workspace Context Snapshot</span>
          </div>
          <div className="snapshot-modal-actions">
            <button type="button" className="secondary-action" onClick={() => void copySnapshot()} disabled={!snapshot}>
              Copy
            </button>
            <button type="button" className="secondary-action" onClick={onRefresh} disabled={isLoading}>
              {isLoading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="secondary-action" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        <div className="snapshot-modal-navigation">
          <div className="snapshot-nav-group" role="group" aria-label="Navigate Project">
            <button
              type="button"
              className="secondary-action"
              onClick={() => goToProject(-1)}
              disabled={projects.length < 2}
              aria-label="Previous project"
            >
              ◀
            </button>
            <span>{currentProject ? currentProject.name : 'No project'}</span>
            <button
              type="button"
              className="secondary-action"
              onClick={() => goToProject(1)}
              disabled={projects.length < 2}
              aria-label="Next project"
            >
              ▶
            </button>
          </div>
          <div className="snapshot-nav-group" role="group" aria-label="Navigate Workspace">
            <button
              type="button"
              className="secondary-action"
              onClick={() => goToWorkspace(-1)}
              disabled={!currentProject || currentProject.workspaces.length < 2}
              aria-label="Previous workspace"
            >
              ◀
            </button>
            <span>
              {currentProject && currentWorkspaceIndex >= 0
                ? currentProject.workspaces[currentWorkspaceIndex].name
                : 'No workspace'}
            </span>
            <button
              type="button"
              className="secondary-action"
              onClick={() => goToWorkspace(1)}
              disabled={!currentProject || currentProject.workspaces.length < 2}
              aria-label="Next workspace"
            >
              ▶
            </button>
          </div>
        </div>

        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}
        {copyStatus && <span className="snapshot-copy-status">{copyStatus}</span>}

        {isLoading && !snapshot ? (
          <div className="snapshot-empty">Loading snapshot.</div>
        ) : snapshot ? (
          <div className="snapshot-content">
            <section className="snapshot-summary" aria-label="Snapshot summary">
              <div className="snapshot-summary-main">
                <span>{snapshot.project_name}</span>
                <strong>{snapshot.workspace_name}</strong>
                <small>Generated {new Date(snapshot.generated_at).toLocaleString()}</small>
              </div>
              <div className="snapshot-summary-grid">
                <div>
                  <dt>Stage</dt>
                  <dd>{resolveCurrentStageTitle(snapshot.lifecycle) || 'Not set'}</dd>
                </div>
                <div>
                  <dt>Status</dt>
                  <dd>{snapshot.lifecycle.status.trim() || 'Not set'}</dd>
                </div>
                <div>
                  <dt>Milestones</dt>
                  <dd>{snapshot.lifecycle.milestones.length}</dd>
                </div>
                <div>
                  <dt>Memory</dt>
                  <dd>{snapshot.memory_document_count}</dd>
                </div>
                <div>
                  <dt>Artifacts</dt>
                  <dd>{snapshot.artifact_count}</dd>
                </div>
                <div>
                  <dt>Runtime</dt>
                  <dd>{snapshot.active_runtime_sessions.length}</dd>
                </div>
              </div>
            </section>

            <section className="snapshot-section">
              <div className="snapshot-section-title">Lifecycle</div>
              {lifecycleEntries.length > 0 && (
                <dl className="snapshot-facts">
                  {lifecycleEntries.map((entry) => (
                    <div key={entry.label}>
                      <dt>{entry.label}</dt>
                      <dd>{entry.value}</dd>
                    </div>
                  ))}
                </dl>
              )}
              {missingContext.length > 0 && (
                <div className="snapshot-missing-context">
                  <strong>Missing project context</strong>
                  {missingContext.map((item) => (
                    <span key={item}>{item}</span>
                  ))}
                </div>
              )}
              {lifecycle && lifecycle.milestones.length > 0 && (
                <div className="snapshot-list">
                  <strong>Milestones</strong>
                  {lifecycle.milestones.map((milestone) => (
                    <article key={milestone.id} className="snapshot-list-item">
                      <span>{milestone.title}</span>
                      <small>{milestone.status}</small>
                      {(milestone.description || milestone.notes) && (
                        <p>{[milestone.description, milestone.notes].filter(Boolean).join(' ')}</p>
                      )}
                    </article>
                  ))}
                </div>
              )}
            </section>

            <section className="snapshot-section">
              <div className="snapshot-section-title">Memory ({snapshot.memory_document_count})</div>
              <div className="snapshot-list">
                {snapshot.memory_documents.length > 0 ? (
                  snapshot.memory_documents.map((document) => (
                    <article key={document.id} className="snapshot-list-item">
                      <span>{document.original_filename}</span>
                      <small>
                        {document.mime_type} · {formatFileSize(document.size)}
                      </small>
                    </article>
                  ))
                ) : (
                  <span className="snapshot-empty">No memory documents.</span>
                )}
              </div>
            </section>

            <section className="snapshot-section">
              <div className="snapshot-section-title">
                Artifacts ({snapshot.artifact_count} total, latest {Math.min(snapshot.artifact_count, snapshotRecentArtifactLimit)} shown)
              </div>
              <div className="snapshot-list">
                {artifactGroups.length > 0 ? (
                  artifactGroups.map((group) => (
                    <article key={group.filename} className="snapshot-list-item">
                      <span>{formatSnapshotArtifactGroup(group)}</span>
                      <small>
                        {group.mimeTypes.join(', ')} · {formatFileSize(group.totalSize)}
                      </small>
                    </article>
                  ))
                ) : (
                  <span className="snapshot-empty">No artifacts.</span>
                )}
              </div>
            </section>

            <section className="snapshot-section">
              <div className="snapshot-section-title">Active Runtime Sessions ({snapshot.active_runtime_sessions.length})</div>
              <div className="snapshot-list">
                {snapshot.active_runtime_sessions.length > 0 ? (
                  snapshot.active_runtime_sessions.map((session) => (
                    <article key={session.session_id} className="snapshot-list-item">
                      <span>{session.agent_id} / {session.provider_id}</span>
                      <small>
                        {session.status} · {new Date(session.updated_at).toLocaleString()}
                      </small>
                    </article>
                  ))
                ) : (
                  <span className="snapshot-empty">No active runtime sessions.</span>
                )}
              </div>
            </section>
          </div>
        ) : (
          <div className="snapshot-empty">No snapshot loaded.</div>
        )}
      </section>
    </div>
  );
}

// Workspace Activity Timeline UI Foundation Phase 1 (docs/decisions/
// workspace-activity-timeline-ui-foundation-phase1-adr.md). entry.metadata
// is typed as a bounded dict on the backend, but is still untrusted API
// data at runtime -- these getters check the actual runtime type before
// a value is ever rendered, and only ever read one explicitly named key
// at a time. No key is ever enumerated or interpolated generically.
function getActivityMetadataString(metadata: WorkspaceActivityItem['metadata'], key: string): string | undefined {
  const value = metadata[key];
  return typeof value === 'string' && value.trim() !== '' ? value : undefined;
}

function getActivityMetadataNumber(metadata: WorkspaceActivityItem['metadata'], key: string): number | undefined {
  const value = metadata[key];
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined;
}

// Defensive: the backend already validates occurred_at before returning
// a successful response, but rendering must never assume that -- an
// unparseable value falls back to a bounded neutral label instead of
// throwing or showing "Invalid Date". No timezone handling is
// introduced; this is the browser's own local time, exactly like every
// other timestamp already rendered in this file (Snapshot, chat list).
function formatActivityOccurredAt(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return 'Unknown time';
  return parsed.toLocaleString();
}

// Managed-Machine Governance and Device Connections ADR SS13 item 11 /
// SS5.11: fixed UI labels for the closed backend capability-group,
// preset, and filesystem-scope identifiers, plus the Device Operation
// History event types (SS5.33.10). Every map keeps a raw-value fallback
// at the call site -- the backend value set is closed but still treated
// as untrusted API data at render time.
// A small switch on activity_type, not a generic renderer registry --
// exactly five known cases (see the UI ADR section 10), each reading
// only its own explicitly allowed metadata fields. Adding a sixth
// activity type means adding one more case here, not extending a
// framework. Only chat_created and artifact_created are actionable;
// onOpenChat/onOpenArtifact are narrowly scoped callbacks, not a generic
// entry-action registry.
function WorkspaceActivityEntry({
  entry,
  onOpenChat,
  onOpenArtifact,
  formatActivityMetadata,
  formatActivityBadge,
}: {
  entry: WorkspaceActivityItem;
  onOpenChat: (chatId: string) => void;
  onOpenArtifact: (artifactId: string, filename: string, mimeType: string | undefined) => void;
  // Optional timeline presentation, supplied through
  // the composition seam; without it a bounded neutral projection is shown.
  formatActivityMetadata?: (
    activityType: string, metadata: Record<string, string | number | null>,
  ) => { label: string; value: string }[] | undefined;
  formatActivityBadge?: (sourceType: string) => string | undefined;
}) {
  const badge = formatActivityBadge?.(entry.source_type) ?? activitySourceBadgeLabels[entry.source_type] ?? 'Unknown source';
  const time = formatActivityOccurredAt(entry.occurred_at);
  const metadataItems: { label: string; value: string }[] = [];

  switch (entry.activity_type) {
    case 'chat_created': {
      const selectedAgent = getActivityMetadataString(entry.metadata, 'selected_agent');
      if (selectedAgent) metadataItems.push({ label: 'Agent', value: selectedAgent });
      break;
    }
    case 'terminal_execution_completed': {
      const agentId = getActivityMetadataString(entry.metadata, 'agent_id');
      const providerId = getActivityMetadataString(entry.metadata, 'provider_id');
      const completionReason = getActivityMetadataString(entry.metadata, 'completion_reason');
      const exitCode = getActivityMetadataNumber(entry.metadata, 'exit_code');
      if (agentId) metadataItems.push({ label: 'Agent', value: agentId });
      if (providerId) metadataItems.push({ label: 'Provider', value: providerId });
      if (completionReason) metadataItems.push({ label: 'Completion', value: completionReason });
      // Only non-zero is meaningful -- a normal exit (0) adds no
      // information a user needs to see (UI ADR section 10).
      if (exitCode !== undefined && exitCode !== 0) {
        metadataItems.push({ label: 'Exit code', value: String(exitCode) });
      }
      break;
    }
    case 'git_execution_completed': {
      const action = getActivityMetadataString(entry.metadata, 'action');
      const status = getActivityMetadataString(entry.metadata, 'status');
      const exitCode = getActivityMetadataNumber(entry.metadata, 'exit_code');
      if (action) metadataItems.push({ label: 'Action', value: action });
      if (status) metadataItems.push({ label: 'Status', value: status });
      if (exitCode !== undefined && exitCode !== 0) {
        metadataItems.push({ label: 'Exit code', value: String(exitCode) });
      }
      break;
    }
    case 'artifact_created': {
      const mimeType = getActivityMetadataString(entry.metadata, 'mime_type');
      const producerAgentId = getActivityMetadataString(entry.metadata, 'producer_agent_id');
      if (mimeType) metadataItems.push({ label: 'Type', value: mimeType });
      if (producerAgentId) metadataItems.push({ label: 'Producer', value: producerAgentId });
      break;
    }
    case 'memory_document_created': {
      const mimeType = getActivityMetadataString(entry.metadata, 'mime_type');
      const size = getActivityMetadataNumber(entry.metadata, 'size');
      if (mimeType) metadataItems.push({ label: 'Type', value: mimeType });
      if (size !== undefined) metadataItems.push({ label: 'Size', value: formatFileSize(size) });
      break;
    }
    default:
      metadataItems.push(...(formatActivityMetadata?.(entry.activity_type, entry.metadata) ?? []));
      break;
  }

  return (
    <article className="activity-entry">
      <div className="activity-entry-header">
        <span className="activity-entry-badge">{badge}</span>
        <span className="activity-entry-title">{entry.title}</span>
        <span className="activity-entry-time">{time}</span>
      </div>
      <p className="activity-entry-summary">{entry.summary}</p>
      {metadataItems.length > 0 && (
        <div className="activity-entry-metadata">
          {metadataItems.map((item) => (
            <span key={item.label} className="activity-entry-meta-item">
              {item.label}: {item.value}
            </span>
          ))}
        </div>
      )}
      {entry.activity_type === 'chat_created' && (
        <div className="activity-entry-actions">
          <button type="button" className="activity-entry-action" onClick={() => onOpenChat(entry.source_id)}>
            Open Chat
          </button>
        </div>
      )}
      {entry.activity_type === 'artifact_created' && (
        <div className="activity-entry-actions">
          <button
            type="button"
            className="activity-entry-action"
            onClick={() =>
              onOpenArtifact(entry.source_id, entry.title, getActivityMetadataString(entry.metadata, 'mime_type'))
            }
          >
            Open Artifact
          </button>
        </div>
      )}
    </article>
  );
}

// Workspace Activity Timeline UI Foundation Phase 1 (docs/decisions/
// workspace-activity-timeline-ui-foundation-phase1-adr.md). Renders the
// flat, already-ordered entry list exactly as the backend returns it --
// no client-side sort/regroup. A non-empty source_errors is a partial
// success, never conflated with the full-request `error` state: it is
// rendered as one bounded warning banner above the (still fully visible)
// entry list, never a replacement for it.
function WorkspaceActivityOverlay({
  activity,
  isLoading,
  error,
  onRefresh,
  onClose,
  onOpenChat,
  onOpenArtifact,
  formatActivityMetadata,
  formatActivityBadge,
  formatSourceError,
}: {
  activity: WorkspaceActivityTimelineResponse | null;
  isLoading: boolean;
  error: string;
  onRefresh: () => void;
  onClose: () => void;
  onOpenChat: (chatId: string) => void;
  onOpenArtifact: (artifactId: string, filename: string, mimeType: string | undefined) => void;
  // Optional timeline presentation seams;
  // absent contributions render bounded neutral text.
  formatActivityMetadata?: (
    activityType: string, metadata: Record<string, string | number | null>,
  ) => { label: string; value: string }[] | undefined;
  formatActivityBadge?: (sourceType: string) => string | undefined;
  formatSourceError?: (sourceError: WorkspaceActivitySourceError) => string | undefined;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="activity-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="activity-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="activity-modal-header">
          <div>
            <h2 id="activity-modal-title">Work History</h2>
            <span>
              Completed work from chats, console sessions, Git actions, artifacts, and memory documents.
            </span>
          </div>
          <div className="activity-modal-actions">
            <button type="button" className="secondary-action" onClick={onRefresh} disabled={isLoading}>
              {isLoading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="secondary-action" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}

        <div className="activity-body">
          {isLoading ? (
            <div className="activity-empty">Loading work history.</div>
          ) : error ? null : activity ? (
            <>
              {activity.source_errors.length > 0 && (
                <div className="activity-warning" role="status">
                  <p>Some work history could not be loaded.</p>
                  <ul className="activity-warning-list">
                    {activity.source_errors.map((sourceError) => (
                      <li key={sourceError.source_type}>
                        {formatSourceError?.(sourceError) ?? formatActivitySourceError(sourceError)}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {activity.entries.length > 0 ? (
                <div className="activity-list">
                  {activity.entries.map((entry) => (
                    <WorkspaceActivityEntry
                      key={entry.activity_id}
                      entry={entry}
                      onOpenChat={onOpenChat}
                      onOpenArtifact={onOpenArtifact}
                      formatActivityMetadata={formatActivityMetadata}
                      formatActivityBadge={formatActivityBadge}
                    />
                  ))}
                </div>
              ) : (
                <div className="activity-empty">
                  No recent work history is available from the current Phase 1 sources.
                </div>
              )}
            </>
          ) : (
            <div className="activity-empty">No work history loaded.</div>
          )}
        </div>
      </section>
    </div>
  );
}

// Workspace Overview and Work Result Projection Foundation (docs/decisions/
// workspace-overview-work-result-projection-foundation-adr.md SS3.3): Work
// Result is a presentation-only projection, never a stored entity, API, or
// UI surface of its own -- these builders exist only to be called at
// render time. Each one reads only fields that already exist on the given
// Execution History record; per the ADR's mandatory truthfulness rule, no
// builder may state anything (file counts, step breakdowns, reasoning)
// that is not literally backed by one of those fields. There is
// deliberately no shared "session" input type across the three builders
// (SS3.4): Terminal, Chat Run, and Agent Interaction Session keep their own
// independent shapes, matching every Execution History Foundation ADR's
// "no generic execution model" decision.
type WorkResultSummary = {
  key: string;
  agentId: string;
  headline: string;
  details: string[];
  occurredAt: string;
  status: 'ok' | 'warning' | 'failed';
  // Chat Run Outcome Foundation Phase 1 (docs/decisions/
  // chat-run-outcome-foundation-phase1-adr.md SS3.9): propagated only when
  // the source record already carries one (Chat Run + Codex today) --
  // never fabricated for a record that has none. Project Intelligence
  // Phase 2 -- Outcome Consumption (docs/decisions/
  // project-intelligence-phase2-outcome-consumption-adr.md) makes this
  // field authoritative for classification of this individual Work
  // Result when non-null; see isOutcomeAttention()/
  // isOutcomeSubstantiveCompletion() below. Project Intelligence still
  // only reads this projection -- it never reads chat_runs directly,
  // never mutates Outcome, and never infers it from text.
  outcome?: ChatRunOutcome | null;
  outcomeSummary?: string | null;
};

// Project Intelligence Phase 2 -- Outcome Consumption (docs/decisions/
// project-intelligence-phase2-outcome-consumption-adr.md SS6): one shared
// predicate, used at both classification sites below
// (workspaceOverviewAttentionItems and WorkspaceOverviewOverlay's local
// Completed bucketing), so a Work Result can never be classified into both
// Needs Attention and Completed at once. Outcome-aware classification is
// gated by the caller's own existing `status === 'ok'` check in both call
// sites -- outcome is structurally null for any failed/cancelled/timed-out
// Chat Run (Chat Run Outcome Foundation Phase 1 SS3.2: Outcome is written
// only in the same terminal UPDATE that sets status = 'completed'), so a
// stale or unexpected non-null Outcome can never make a technically
// unsuccessful run appear Completed.
const OUTCOME_ATTENTION_VALUES: ReadonlySet<ChatRunOutcome> = new Set([
  'clarification_required',
  'confirmation_required',
  'blocked',
]);

const OUTCOME_SUBSTANTIVE_COMPLETION_VALUES: ReadonlySet<ChatRunOutcome> = new Set([
  'resolved',
  'no_changes_required',
]);

function isOutcomeAttention(result: WorkResultSummary): boolean {
  return result.outcome != null && OUTCOME_ATTENTION_VALUES.has(result.outcome);
}

function isOutcomeSubstantiveCompletion(result: WorkResultSummary): boolean {
  return result.outcome != null && OUTCOME_SUBSTANTIVE_COMPLETION_VALUES.has(result.outcome);
}

// Display-only merge: appends outcomeSummary, when present, after the
// classification-pure `details` -- for rendering only. `result.details`
// itself is never mutated and must stay exactly what the Phase 1 heuristic
// (`details.length > 1`) reads, so a null or stale Outcome can never gain
// or lose substantive classification just because a summary happens to be
// present or absent. outcomeSummary is shown here independent of
// `result.outcome`, so it still displays even for an inconsistent
// (outcome null, outcomeSummary non-null) record.
function getDisplayDetails(result: WorkResultSummary): string[] {
  return result.outcomeSummary ? [...result.details, result.outcomeSummary] : result.details;
}

function formatDurationMs(durationMs: number): string {
  if (durationMs < 1000) return `${durationMs} ms`;
  const totalSeconds = Math.round(durationMs / 1000);
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return seconds > 0 ? `${minutes}m ${seconds}s` : `${minutes}m`;
}

// artifactCount is the number of Artifacts whose own produced_by.run_id
// matches this Chat Run's run_id (ArtifactProducedBy.run_id, models.py) --
// an exact-match join the caller performs, never a guess. run_id is
// optional on an Artifact, so a Chat Run with real produced output can
// still honestly show 0 here if that field was never populated.
function buildChatRunWorkResult(record: ChatRunHistoryRecord, artifactCount: number): WorkResultSummary {
  const details: string[] = [];
  let headline: string;
  let status: WorkResultSummary['status'];

  // Run Completion Contract ADR SS20.2: `status === 'completed'` only says
  // the Run ended normally -- whether it SUCCEEDED is `run_result`. A record
  // from an older backend (no run_result) keeps the previous reading.
  const runResult = record.run_result ?? null;
  // The provider's outcome claim is only consumed for classification when
  // the backend's own reading backs it: `turn_completed` and
  // `completed_unverified` are exactly the Runs where a claimed
  // `resolved`/`no_changes_required` was NOT accepted as success.
  const outcomeBackedByRunResult = runResult !== 'turn_completed' && runResult !== 'completed_unverified';

  if (record.status === 'failed') {
    status = 'failed';
    if (record.executor_timed_out || runResult === 'timed_out') {
      headline = `${record.agent_id} chat run timed out.`;
    } else if (record.executor_cancelled || runResult === 'cancelled') {
      headline = `${record.agent_id} chat run was cancelled.`;
    } else if (runResult === 'interrupted') {
      headline = `${record.agent_id} chat run was interrupted by a restart.`;
    } else {
      headline = `${record.agent_id} chat run failed.`;
    }
  } else if (record.status === 'completed') {
    if (runResult === 'awaiting_user') {
      status = 'warning';
      headline = `${record.agent_id} is waiting for your reply.`;
    } else if (runResult === 'blocked') {
      status = 'warning';
      headline = `${record.agent_id} reported it is blocked.`;
    } else if (runResult === 'plan_rejected') {
      // Plan Reject Terminalization ADR SS15: an operator decision, not an
      // agent failure and not a success.
      status = 'warning';
      headline = 'Plan rejected by operator; run stopped';
    } else if (runResult === 'turn_completed') {
      status = 'warning';
      headline = `${record.agent_id} finished a chat run without a confirmed result.`;
    } else if (runResult === 'completed_unverified') {
      status = 'warning';
      headline = `${record.agent_id} finished a chat run, but its completion could not be verified.`;
    } else {
      status = 'ok';
      headline = `${record.agent_id} completed a chat run.`;
    }
  } else if (record.status === 'waiting_for_human_approval') {
    // PEO Enforcement Foundation SS5.26/SS7: a paused run is an active,
    // non-terminal execution -- never "completed", never "failed".
    status = 'warning';
    headline = `${record.agent_id} is waiting for approval to continue.`;
  } else {
    status = 'warning';
    headline = `${record.agent_id} chat run is ${record.status}.`;
  }

  if (record.executor_duration_ms !== null && record.executor_duration_ms !== undefined) {
    details.push(`Duration: ${formatDurationMs(record.executor_duration_ms)}`);
  }
  if (artifactCount > 0) {
    details.push(`Created ${artifactCount} artifact${artifactCount === 1 ? '' : 's'}.`);
  }
  // `details` intentionally stops here and never includes outcomeSummary --
  // it is also read as `details.length` by the Phase 1 fallback heuristic
  // below (see getDisplayDetails() for the display-only merge), so anything
  // pushed here would silently change classification for records with a
  // null or stale Outcome. outcomeSummary is returned as its own field
  // below and never mixed into this array.

  return {
    key: `chat_run:${record.run_id}`,
    agentId: record.agent_id,
    headline,
    details,
    occurredAt: record.completed_at ?? record.started_at ?? record.created_at,
    status,
    outcome: outcomeBackedByRunResult ? record.outcome : null,
    outcomeSummary: record.outcome_summary,
  };
}

// decisionCount is null only when the caller did not fetch decisions for
// this specific session (workspaceOverviewDecisionsSessionLimit bounds how
// many sessions get a decisions fetch) -- never a fabricated 0.
function buildAgentInteractionWorkResult(
  record: AgentInteractionSessionHistoryRecord,
  decisionCount: number | null,
): WorkResultSummary {
  const details: string[] = [`Duration: ${formatDurationMs(record.duration_ms)}`];
  let headline: string;
  let status: WorkResultSummary['status'];

  if (record.status === 'completed') {
    status = 'ok';
    headline = `${record.agent_id} completed an Agent Task session.`;
  } else if (record.status === 'cancelled') {
    status = 'warning';
    headline = `${record.agent_id} Agent Task session was cancelled.`;
  } else {
    status = 'failed';
    headline = `${record.agent_id} Agent Task session failed.`;
  }

  if (decisionCount !== null) {
    details.push(`${decisionCount} approval decision${decisionCount === 1 ? '' : 's'} processed.`);
  }
  if (record.stop_reason) details.push(`Stop reason: ${record.stop_reason}`);

  return {
    key: `agent_interaction:${record.session_id}`,
    agentId: record.agent_id,
    headline,
    details,
    occurredAt: record.completed_at,
    status,
  };
}

// Reads the same terminal_execution_completed entries Work History already
// renders (GET /api/workspace-timeline) -- Terminal Execution History has
// no list endpoint of its own (only this aggregation), so this is the only
// existing read path over it. Never invents a duration: only
// completion_reason/exit_code, the same two fields Work History's own
// entry renderer already limits itself to for this activity type.
function buildTerminalWorkResult(entry: WorkspaceActivityItem): WorkResultSummary | null {
  if (entry.activity_type !== 'terminal_execution_completed') return null;
  const agentId = getActivityMetadataString(entry.metadata, 'agent_id');
  if (!agentId) return null;
  const completionReason = getActivityMetadataString(entry.metadata, 'completion_reason');
  const exitCode = getActivityMetadataNumber(entry.metadata, 'exit_code');
  const details: string[] = [];
  if (completionReason) details.push(`Ended: ${completionReason.replace(/_/g, ' ')}`);
  if (exitCode !== undefined && exitCode !== 0) details.push(`Exit code: ${exitCode}`);

  return {
    key: `terminal:${entry.source_id}`,
    agentId,
    headline: `${agentId} console session ended.`,
    details,
    occurredAt: entry.occurred_at,
    status: exitCode !== undefined && exitCode !== 0 ? 'warning' : 'ok',
  };
}

function WorkspaceOverviewOverlay({
  isLoading,
  error,
  snapshot,
  workResults,
  runningChatRuns,
  decisions,
  artifactCount,
  recentArtifacts,
  attentionItems,
  activeAgentId,
  isOrchestratorRecommendationLoading,
  orchestratorRecommendationError,
  orchestratorRecommendationText,
  orchestratorRecommendationAgentId,
  onRefresh,
  onClose,
  onOpenArtifacts,
  onRequestOrchestratorRecommendation,
}: {
  isLoading: boolean;
  error: string;
  snapshot: WorkspaceSnapshot | null;
  workResults: WorkResultSummary[];
  runningChatRuns: ChatRunHistoryRecord[];
  decisions: WorkspaceOverviewDecisionEntry[];
  artifactCount: number;
  recentArtifacts: ArtifactMetadata[];
  attentionItems: WorkResultSummary[];
  activeAgentId: string;
  isOrchestratorRecommendationLoading: boolean;
  orchestratorRecommendationError: string;
  orchestratorRecommendationText: string | null;
  orchestratorRecommendationAgentId: string | null;
  onRefresh: () => void;
  onClose: () => void;
  onOpenArtifacts: () => void;
  onRequestOrchestratorRecommendation: () => void;
}) {
  // Project Intelligence Foundation Phase 1 (docs/decisions/
  // project-intelligence-foundation-phase1-adr.md SS3.8): isDetailsExpanded
  // replaces the former three-way WorkspaceOverviewTab -- component-scoped
  // only, never lifted to App(), never persisted. The overlay always
  // remounts on open (conditional render in App()), so this always resets
  // to collapsed on each open with no explicit reset code needed.
  const [isDetailsExpanded, setIsDetailsExpanded] = useState(false);
  const sortedResults = [...workResults].sort((a, b) => b.occurredAt.localeCompare(a.occurredAt));
  const completedMilestoneCount = snapshot
    ? snapshot.lifecycle.milestones.filter((milestone) => milestone.status === 'completed').length
    : 0;

  // SS3.4: a mechanical lookup, never a ranked or reasoned choice -- the
  // first Milestone whose status is not 'completed', in the existing list
  // order already returned by the Snapshot API. Renders as plain text only
  // (see JSX below); never a button, link, or approval/mutation affordance.
  const nextMilestone = snapshot
    ? (snapshot.lifecycle.milestones.find((milestone) => milestone.status !== 'completed') ?? null)
    : null;

  // SS3.3/SS3.4: "currently working on" is read directly from the same
  // running Chat Runs and active Runtime Sessions already fetched for
  // Details below -- no new fetch, no invented text. Falls back to the
  // Current Stage Milestone's title (Project Plan Consistency Foundation
  // Phase 1 ADR SS5.3/SS5.7: resolved fresh from `current_stage_milestone_id`,
  // never a stored label), and only then to a plain factual statement,
  // never a fabricated description.
  const activeAgentIds = Array.from(
    new Set([
      ...runningChatRuns.map((run) => run.agent_id),
      ...(snapshot?.active_runtime_sessions.map((session) => session.agent_id) ?? []),
    ]),
  );
  const currentStageTitle = resolveCurrentStageTitle(snapshot?.lifecycle);
  const situationText =
    activeAgentIds.length > 1
      ? 'Multiple agents are currently working on this project.'
      : activeAgentIds.length === 1
        ? `${activeAgentIds[0]} is currently working on this project.`
        : currentStageTitle
          ? currentStageTitle
          : "This project hasn't been described yet.";

  // Completed (main layer), corrected after architectural review: gating
  // by Artifact/Milestone presence was rejected as an unsound filter (it
  // creates false negatives for real but entity-less outcomes). Neither
  // extreme is used: every 'ok' Work Result still counts (nothing is
  // excluded), but only results that already carry more than the bare
  // execution-lifecycle fact -- i.e. an already-computed artifact or
  // approval-decision count, via result.details, never inferred from
  // message/transcript text -- are shown individually as a specific
  // accomplishment. The full, unfiltered list is unchanged and still
  // available in Details below.
  //
  // TD-011 fix: the first pass capped substantive results at 3 for direct
  // display, but the "no additional recorded output" generic count was
  // computed independently, so a 4th+ substantive result (real recorded
  // output, just past the display limit) was neither shown nor counted
  // anywhere on this layer. Every 'ok' result must now be accounted for
  // exactly once: individually shown (top 3 substantive), counted as
  // "additional recorded output" (substantive overflow past the display
  // limit -- never described as having no output), or counted as fully
  // generic (no additional detail beyond duration).
  //
  // Project Intelligence Phase 2 -- Outcome Consumption SS6/SS9: Needs
  // Attention (workspaceOverviewAttentionItems, below in App()) selects a
  // Work Result when `status !== 'ok'` OR isOutcomeAttention() is true --
  // it has no `status === 'ok'` requirement of its own. Completed, here,
  // is the mirror: `status === 'ok'` is this site's own hard precondition
  // (unchanged from Phase 1) AND isOutcomeAttention() must be false, so a
  // Work Result the Needs Attention predicate already claims (whether via
  // non-ok status or an attention Outcome) can never also appear here.
  // Because Completed already requires `status === 'ok'`, Outcome can only
  // ever affect the classification of a technically successful result.
  // Within the remaining results, `resolved`/`no_changes_required` are
  // substantive completion on their own (isOutcomeSubstantiveCompletion()),
  // even with zero recorded details -- an OR-extension of the existing
  // `details.length > 1` heuristic, which remains the only signal for
  // every record without a non-null Outcome.
  const okWorkResults = sortedResults.filter((result) => result.status === 'ok' && !isOutcomeAttention(result));
  const allSubstantiveCompletedResults = okWorkResults.filter(
    (result) => result.details.length > 1 || isOutcomeSubstantiveCompletion(result),
  );
  const substantiveCompletedResults = allSubstantiveCompletedResults.slice(0, 3);
  const additionalSubstantiveCompletedCount = allSubstantiveCompletedResults.length - substantiveCompletedResults.length;
  const genericCompletedCount = okWorkResults.length - allSubstantiveCompletedResults.length;

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="workspace-overview-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="workspace-overview-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="workspace-overview-modal-header">
          <div>
            <h2 id="workspace-overview-modal-title">Project Intelligence</h2>
            <span>{situationText}</span>
          </div>
          <div className="workspace-overview-modal-actions">
            <button type="button" className="secondary-action" onClick={onRefresh} disabled={isLoading}>
              {isLoading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="secondary-action" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}

        {isLoading && !snapshot ? (
          <div className="workspace-overview-empty">Loading Project Intelligence…</div>
        ) : error ? null : (
          <div className="workspace-overview-body">
            {/* Persistent area: visible regardless of Details expansion --
                an unresolved attention item must never be hidden behind a
                click. Unchanged from the prior Workspace Overview.
                Scroll-container regression fix: this element (and not just
                the Details block below) must own scrolling, since the
                persistent area alone can already exceed the modal's fixed
                max-height (workspace-overview-modal has overflow: hidden by
                design, so it never scrolls itself). Before this fix, only
                the conditional Details block below carried this class,
                leaving the always-visible sections above it with no
                scroll path of their own -- see git history on this
                function for the prior, narrower wrapping. */}
            <div
              className={
                attentionItems.length > 0
                  ? 'workspace-overview-attention-banner has-items'
                  : 'workspace-overview-attention-banner'
              }
            >
              <div className="workspace-overview-section-title">Needs attention</div>
              <div className="workspace-overview-list">
                {attentionItems.length > 0 ? (
                  attentionItems.map((item) => (
                    <article key={item.key} className="workspace-overview-list-item">
                      <span>{item.headline}</span>
                      {(() => {
                        const displayDetails = getDisplayDetails(item);
                        return displayDetails.length > 0 && <small>{displayDetails.join(' · ')}</small>;
                      })()}
                    </article>
                  ))
                ) : (
                  <span className="workspace-overview-empty">Nothing needs attention right now.</span>
                )}
              </div>
            </div>

            <section className="workspace-overview-section">
              <div className="workspace-overview-section-title">Completed</div>
              <div className="workspace-overview-list">
                {substantiveCompletedResults.length > 0 ||
                artifactCount > 0 ||
                additionalSubstantiveCompletedCount > 0 ||
                genericCompletedCount > 0 ? (
                  <>
                    {substantiveCompletedResults.map((result) => (
                      <article key={result.key} className="workspace-overview-list-item">
                        <span>{result.headline}</span>
                        {(() => {
                          const displayDetails = getDisplayDetails(result);
                          return displayDetails.length > 0 && <small>{displayDetails.join(' · ')}</small>;
                        })()}
                      </article>
                    ))}
                    {artifactCount > 0 && (
                      <article className="workspace-overview-list-item">
                        <span>
                          {artifactCount} artifact{artifactCount === 1 ? '' : 's'} produced.
                        </span>
                      </article>
                    )}
                    {additionalSubstantiveCompletedCount > 0 && (
                      <article className="workspace-overview-list-item">
                        <span>
                          {additionalSubstantiveCompletedCount} more completed result
                          {additionalSubstantiveCompletedCount === 1 ? '' : 's'} with recorded output — see Details.
                        </span>
                      </article>
                    )}
                    {genericCompletedCount > 0 && (
                      <article className="workspace-overview-list-item">
                        <span>
                          {genericCompletedCount} more chat run{genericCompletedCount === 1 ? '' : 's'} finished with no
                          additional recorded output.
                        </span>
                      </article>
                    )}
                  </>
                ) : (
                  <span className="workspace-overview-empty">Nothing completed yet.</span>
                )}
              </div>
            </section>

            <section className="workspace-overview-section">
              <div className="workspace-overview-section-title">Next step</div>
              {nextMilestone ? (
                <p className="workspace-overview-goal">{nextMilestone.title}</p>
              ) : (
                <span className="workspace-overview-empty">No upcoming milestone.</span>
              )}
            </section>

            {/* User-invoked Orchestrator Foundation Phase 1 (docs/decisions/
                user-invoked-orchestrator-foundation-phase1-adr.md): populates the
                slot project-intelligence-foundation-phase1-adr.md SS3.6 reserved.
                Read-only, explicit user action only (ADR SS4.4) -- never fetched
                as a side effect of opening or refreshing this overlay; visually
                and semantically distinct from the mechanical "Next step" section
                above via .workspace-overview-orchestrator, never
                .workspace-overview-goal. Revision 3 (docs/decisions/
                project-workflow-product-model-clarification-adr.md SS5.6):
                heading text renamed `Orchestrator` -> `Help`, presentation-only
                -- this section's own className, every internal identifier, and
                the unchanged backend contract are untouched. */}
            <section className="workspace-overview-section">
              <div className="workspace-overview-section-title">Help</div>
              {orchestratorRecommendationText ? (
                <div className="workspace-overview-orchestrator">
                  <p>{orchestratorRecommendationText}</p>
                  {orchestratorRecommendationAgentId && (
                    <span className="workspace-overview-empty">
                      From {orchestratorRecommendationAgentId}.
                    </span>
                  )}
                  <button
                    type="button"
                    className="secondary-action"
                    onClick={onRequestOrchestratorRecommendation}
                    disabled={isOrchestratorRecommendationLoading}
                  >
                    {isOrchestratorRecommendationLoading ? 'Asking…' : 'Ask again'}
                  </button>
                </div>
              ) : (
                <>
                  {orchestratorRecommendationError && (
                    <div className="memory-error" role="alert">
                      {orchestratorRecommendationError}
                    </div>
                  )}
                  <button
                    type="button"
                    className="secondary-action"
                    onClick={onRequestOrchestratorRecommendation}
                    disabled={isOrchestratorRecommendationLoading}
                  >
                    {isOrchestratorRecommendationLoading
                      ? 'Asking…'
                      : activeAgentId
                        ? `Ask ${activeAgentId} what's next`
                        : "Ask what's next"}
                  </button>
                </>
              )}
            </section>

            <button
              type="button"
              className="secondary-action"
              aria-expanded={isDetailsExpanded}
              onClick={() => setIsDetailsExpanded((expanded) => !expanded)}
            >
              {isDetailsExpanded ? 'Hide details' : 'Show details'}
            </button>

            {isDetailsExpanded && (
              <>
                <section className="workspace-overview-section">
                  <div className="workspace-overview-section-title">Recent Work Results</div>
                  <div className="workspace-overview-list">
                    {sortedResults.length > 0 ? (
                      sortedResults.map((result) => (
                        <article key={result.key} className="workspace-overview-list-item">
                          <span>{result.headline}</span>
                          {(() => {
                            const displayDetails = getDisplayDetails(result);
                            return displayDetails.length > 0 && <small>{displayDetails.join(' · ')}</small>;
                          })()}
                        </article>
                      ))
                    ) : (
                      <span className="workspace-overview-empty">No recent completed work.</span>
                    )}
                  </div>
                </section>

                <section className="workspace-overview-section">
                  <div className="workspace-overview-section-title">Artifacts ({artifactCount})</div>
                  <div className="workspace-overview-list">
                    {recentArtifacts.length > 0 ? (
                      recentArtifacts.map((artifact) => (
                        <article key={artifact.id} className="workspace-overview-list-item">
                          <span>{artifact.filename}</span>
                          <small>{artifact.mime_type}</small>
                        </article>
                      ))
                    ) : (
                      <span className="workspace-overview-empty">No artifacts yet.</span>
                    )}
                  </div>
                  <button type="button" className="secondary-action" onClick={onOpenArtifacts}>
                    Open Artifacts
                  </button>
                </section>

                <section className="workspace-overview-section">
                  <div className="workspace-overview-section-title">Decisions</div>
                  <div className="workspace-overview-list">
                    {decisions.length > 0 ? (
                      decisions.map((decisionEntry) =>
                        decisionEntry.record_kind === 'workspace_update_proposal_decision' ? (
                          // Decision Episode Completion Phase 1 (ADR SS14):
                          // decision is now explicit and rendered -- this
                          // list is no longer implicitly all-approvals, and
                          // the disposition must be named, not inferred.
                          // `reason` is always the agent's own proposal
                          // rationale, never a human-authored rejection
                          // reason (ADR SS3.8/SS21) -- worded so a
                          // "Rejected" entry cannot be misread as if
                          // `reason` explains the rejection itself.
                          <article key={decisionEntry.decision_id} className="workspace-overview-list-item">
                            <span>
                              {decisionEntry.decision === 'approved' ? 'Approved' : 'Rejected'} ·{' '}
                              {decisionEntry.agent_id} · {decisionEntry.proposal_type.replace(/_/g, ' ')}
                            </span>
                            <small>
                              {formatWorkspaceUpdateProposalDecisionTarget(decisionEntry)}
                              {decisionEntry.reason ? ` — proposal reason: ${decisionEntry.reason}` : ''} ·{' '}
                              {new Date(decisionEntry.decided_at).toLocaleString()}
                            </small>
                          </article>
                        ) : (
                          <article key={decisionEntry.decision_id} className="workspace-overview-list-item">
                            <span>
                              {decisionEntry.agent_id} · {decisionEntry.decision.replace(/_/g, ' ')}
                            </span>
                            {decisionEntry.command && <small>{decisionEntry.command}</small>}
                          </article>
                        ),
                      )
                    ) : (
                      <span className="workspace-overview-empty">No recorded decisions.</span>
                    )}
                  </div>
                </section>

                <section className="workspace-overview-section">
                  <div className="workspace-overview-section-title">
                    Active Runtime Sessions ({snapshot?.active_runtime_sessions.length ?? 0})
                  </div>
                  <div className="workspace-overview-list">
                    {snapshot && snapshot.active_runtime_sessions.length > 0 ? (
                      snapshot.active_runtime_sessions.map((session) => (
                        <article key={session.session_id} className="workspace-overview-list-item">
                          <span>
                            {session.agent_id} / {session.provider_id}
                          </span>
                          <small>
                            {session.status} · {new Date(session.updated_at).toLocaleString()}
                          </small>
                        </article>
                      ))
                    ) : (
                      <span className="workspace-overview-empty">No active runtime sessions.</span>
                    )}
                  </div>
                </section>

                <section className="workspace-overview-section">
                  <div className="workspace-overview-section-title">Running Chat Runs ({runningChatRuns.length})</div>
                  <div className="workspace-overview-list">
                    {runningChatRuns.length > 0 ? (
                      runningChatRuns.map((run) => (
                        <article key={run.run_id} className="workspace-overview-list-item">
                          <span>
                            {run.agent_id} · {run.status}
                          </span>
                          <small>
                            Started{' '}
                            {new Date(run.started_at ?? run.created_at).toLocaleString()}
                          </small>
                        </article>
                      ))
                    ) : (
                      <span className="workspace-overview-empty">No chat run is currently in progress.</span>
                    )}
                  </div>
                </section>

                <section className="workspace-overview-section">
                  <div className="workspace-overview-section-title">Current Status</div>
                  <dl className="workspace-overview-facts">
                    <div>
                      <dt>Stage</dt>
                      <dd>{resolveCurrentStageTitle(snapshot?.lifecycle) || 'Not set'}</dd>
                    </div>
                    <div>
                      <dt>Status</dt>
                      <dd>{snapshot?.lifecycle.status.trim() || 'Not set'}</dd>
                    </div>
                  </dl>
                </section>

                <section className="workspace-overview-section">
                  <div className="workspace-overview-section-title">Goal</div>
                  {snapshot?.lifecycle.goal.trim() ? (
                    <p className="workspace-overview-goal">{snapshot.lifecycle.goal}</p>
                  ) : (
                    <span className="workspace-overview-empty">No goal recorded yet.</span>
                  )}
                </section>

                <section className="workspace-overview-section">
                  <div className="workspace-overview-section-title">Milestones</div>
                  <dl className="workspace-overview-facts">
                    <div>
                      <dt>Progress</dt>
                      <dd>
                        {snapshot
                          ? `${completedMilestoneCount} of ${snapshot.lifecycle.milestones.length} completed`
                          : 'Not set'}
                      </dd>
                    </div>
                  </dl>
                </section>
              </>
            )}
          </div>
        )}
      </section>
    </div>
  );
}

// Workspace Artifacts Management Foundation Phase 2 (docs/decisions/
// workspace-artifacts-management-foundation-phase2-adr.md). Same
// defensive-timestamp convention as formatActivityOccurredAt() -- an
// unparseable created_at falls back to a bounded neutral label instead
// of throwing or showing "Invalid Date".
// One Artifact row. A separate top-level component (unlike the identical
// markup inlined in the Chat message renderer) because it is reused
// across every row of the overlay's list; thumbnailUrl/onOpen/onDownload
// are passed in rather than closing over artifactUrl()/openArtifact()
// directly, since those are declared inside App() and this component is
// not.
// Milestone Activity Linkage Foundation Phase 1: resolves the badge text
// for a linked Artifact from the current Project's own already-loaded
// lifecycle.milestones (no separate Milestone fetch, ADR SS7). A link
// whose milestone_id is absent from that list -- deleted, foreign, or
// simply not loaded yet -- degrades to a fixed, bounded fallback rather
// than rendering a raw id or crashing.
function resolveMilestoneTitle(milestoneId: string, milestones: ProjectMilestone[]): string {
  const milestone = milestones.find((candidate) => candidate.id === milestoneId);
  return milestone ? milestone.title || 'Untitled milestone' : 'Unknown milestone';
}

// Milestone Activity Linkage Foundation Phase 1: prune-only reconciliation
// against a freshly server-confirmed, complete Artifact inventory --
// shared by loadWorkspaceArtifacts() and deleteWorkspaceArtifact()'s
// success path (both receive the same ArtifactListResponse shape). An
// Artifact that no longer appears in that inventory -- deleted through
// this action, or discovered by a manual Refresh to be gone through some
// other means -- must not keep contributing a phantom Milestone count,
// even though its own card already correctly stops rendering on its own.
// Never adds an entry, only removes ones referencing a since-vanished
// Artifact; returns the same object reference when nothing changed, so it
// is safe to call unconditionally after every fresh inventory load.
function pruneArtifactMilestoneLinksToExisting(
  current: Record<string, ArtifactMilestoneLink>,
  existingArtifacts: ArtifactMetadata[],
): Record<string, ArtifactMilestoneLink> {
  const existingIds = new Set(existingArtifacts.map((artifact) => artifact.id));
  let changed = false;
  const next: Record<string, ArtifactMilestoneLink> = {};
  for (const [artifactId, link] of Object.entries(current)) {
    if (existingIds.has(artifactId)) {
      next[artifactId] = link;
    } else {
      changed = true;
    }
  }
  return changed ? next : current;
}

function ArtifactCard({
  artifact,
  isDeleting,
  deleteDisabled,
  thumbnailUrl,
  link,
  milestones,
  isAnyLinkMutationPending,
  isUnlinkPendingForThisArtifact,
  onOpen,
  onDownload,
  onRequestDelete,
  onRequestLink,
  onRequestUnlink,
}: {
  artifact: ArtifactMetadata;
  isDeleting: boolean;
  deleteDisabled: boolean;
  thumbnailUrl: string;
  link: ArtifactMilestoneLink | undefined;
  milestones: ProjectMilestone[];
  isAnyLinkMutationPending: boolean;
  isUnlinkPendingForThisArtifact: boolean;
  onOpen: (artifact: ArtifactMetadata) => void;
  onDownload: (artifact: ArtifactMetadata) => void;
  onRequestDelete: (artifact: ArtifactMetadata) => void;
  onRequestLink: (artifact: ArtifactMetadata) => void;
  onRequestUnlink: (artifact: ArtifactMetadata) => void;
}) {
  return (
    <div className="artifact-card">
      {artifact.mime_type.startsWith('image/') && (
        <img className="artifact-card-thumbnail" src={thumbnailUrl} alt={artifact.filename} loading="lazy" />
      )}
      <div className="artifact-card-info">
        <span className="artifact-card-filename">{artifact.filename}</span>
        <span className="artifact-card-meta">
          {artifact.mime_type} · {formatFileSize(artifact.size)} · {formatArtifactCreatedAt(artifact.created_at)}
          {artifact.produced_by.agent_id ? ` · ${artifact.produced_by.agent_id}` : ''}
        </span>
        {link && (
          <span className="artifact-milestone-badge">{resolveMilestoneTitle(link.milestone_id, milestones)}</span>
        )}
      </div>
      <div className="artifact-card-actions">
        <button type="button" onClick={() => onOpen(artifact)}>
          Open
        </button>
        <button type="button" onClick={() => onDownload(artifact)}>
          Download
        </button>
        {link ? (
          <>
            <button type="button" onClick={() => onRequestLink(artifact)} disabled={isAnyLinkMutationPending}>
              Change milestone
            </button>
            <button type="button" onClick={() => onRequestUnlink(artifact)} disabled={isAnyLinkMutationPending}>
              {isUnlinkPendingForThisArtifact ? 'Removing…' : 'Remove link'}
            </button>
          </>
        ) : (
          <button type="button" onClick={() => onRequestLink(artifact)} disabled={isAnyLinkMutationPending}>
            Link to milestone
          </button>
        )}
        <button type="button" className="danger-action" onClick={() => onRequestDelete(artifact)} disabled={deleteDisabled}>
          {isDeleting ? 'Deleting…' : 'Delete'}
        </button>
      </div>
    </div>
  );
}

// Follows the Snapshot/Activity/Tools overlay pattern exactly: lazy
// fetch on open, explicit Refresh, no polling/cache/persistence. Refresh
// and every row's Delete button are disabled while any delete is in
// flight (deletingArtifactId !== ''), matching the concurrency rules in
// the accepted ADR/discovery -- Open/Download remain available on every
// row throughout. Milestone Activity Linkage Foundation Phase 1: the link
// map/milestones list are Project/Workspace-owned state passed in from
// above (never fetched by this component itself) -- linksError is a
// second, independent bounded banner, since a link-list failure must
// never hide the Artifact inventory this overlay exists to show.
function ArtifactsOverlay({
  response,
  isLoading,
  error,
  deletingArtifactId,
  thumbnailUrl,
  links,
  milestones,
  linksError,
  mutationError,
  mutatingLinkArtifactId,
  onRefresh,
  onClose,
  onOpen,
  onDownload,
  onRequestDelete,
  onRequestLink,
  onRequestUnlink,
}: {
  response: ArtifactListResponse | null;
  isLoading: boolean;
  error: string;
  deletingArtifactId: string;
  thumbnailUrl: (artifact: ArtifactMetadata) => string;
  links: Record<string, ArtifactMilestoneLink>;
  milestones: ProjectMilestone[];
  linksError: string;
  mutationError: string;
  mutatingLinkArtifactId: string;
  onRefresh: () => void;
  onClose: () => void;
  onOpen: (artifact: ArtifactMetadata) => void;
  onDownload: (artifact: ArtifactMetadata) => void;
  onRequestDelete: (artifact: ArtifactMetadata) => void;
  onRequestLink: (artifact: ArtifactMetadata) => void;
  onRequestUnlink: (artifact: ArtifactMetadata) => void;
}) {
  const isDeleteInProgress = deletingArtifactId !== '';
  const isAnyLinkMutationPending = mutatingLinkArtifactId !== '';

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="artifacts-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="artifacts-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="artifacts-modal-header">
          <div>
            <h2 id="artifacts-modal-title">Artifacts</h2>
            <span>Complete Workspace Artifact inventory: filename, type, size, and when it was produced.</span>
            {/* First-Run Guidance Foundation Phase 1 (ADR SS9): Artifacts
                are produced/saved outputs, not Chat inputs -- additive to
                the existing description above, not a rewrite of it. */}
            <p className="artifacts-modal-guidance">
              These are files your agent created or saved during work in this Workspace — not files you attached to
              a message.
            </p>
          </div>
          <div className="artifacts-modal-actions">
            <button type="button" className="secondary-action" onClick={onRefresh} disabled={isLoading || isDeleteInProgress}>
              {isLoading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="secondary-action" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}
        {linksError && (
          <div className="memory-error" role="alert">
            Milestone links unavailable: {linksError}
          </div>
        )}
        {mutationError && (
          <div className="memory-error" role="alert">
            {mutationError}
          </div>
        )}

        <div className="artifacts-list">
          {isLoading ? (
            <div className="artifacts-empty">Loading artifacts.</div>
          ) : error ? null : response && Array.isArray(response.artifacts) ? (
            response.artifacts.length > 0 ? (
              response.artifacts.map((artifact) => (
                <ArtifactCard
                  key={artifact.id}
                  artifact={artifact}
                  isDeleting={deletingArtifactId === artifact.id}
                  deleteDisabled={isDeleteInProgress}
                  thumbnailUrl={thumbnailUrl(artifact)}
                  link={links[artifact.id]}
                  milestones={milestones}
                  isAnyLinkMutationPending={isAnyLinkMutationPending}
                  isUnlinkPendingForThisArtifact={mutatingLinkArtifactId === artifact.id}
                  onOpen={onOpen}
                  onDownload={onDownload}
                  onRequestDelete={onRequestDelete}
                  onRequestLink={onRequestLink}
                  onRequestUnlink={onRequestUnlink}
                />
              ))
            ) : (
              <div className="artifacts-empty">No artifacts in this Workspace yet.</div>
            )
          ) : (
            <div className="artifacts-empty">No artifacts loaded.</div>
          )}
        </div>
      </section>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Project Files (docs/decisions/project-files-adr.md SS5.17): a human-operator
// view of the ordinary working contents of the ONE selected Workspace, with
// manual, explicitly confirmed deletion. Workspace-scoped like the Builds
// overlay: it is mounted with key=`projectId:workspaceId`, closed by the App on
// a scope switch, and never applies a response whose scope/path is no longer
// current. It is not a Tool, not an agent surface and has no PEO.
// ---------------------------------------------------------------------------

type ProjectFileKind = 'file' | 'directory' | 'symlink' | 'other';

type ProjectFileEntry = {
  name: string;
  kind: ProjectFileKind;
  size: number | null;
  modified: string;
  identity: string;
};

type ProjectFilesListing = {
  path: string;
  entries: ProjectFileEntry[];
  omitted_entries: number;
  truncated: boolean;
};

type ProjectFilesDeleteResult = { deleted_kind: ProjectFileKind; deleted_entries: number };

class ProjectFilesApiError extends Error {
  status: number;
  code: string;
  deletedEntries: number | null;

  constructor(status: number, code: string, message: string, deletedEntries: number | null) {
    super(message);
    this.name = 'ProjectFilesApiError';
    this.status = status;
    this.code = code;
    this.deletedEntries = deletedEntries;
  }
}

async function parseProjectFilesApiError(response: Response, fallback: string): Promise<ProjectFilesApiError> {
  const body = (await response.json().catch(() => null)) as { detail?: unknown } | null;
  const detail = body?.detail;
  if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
    const structured = detail as { error?: unknown; message?: unknown; deleted_entries?: unknown };
    return new ProjectFilesApiError(
      response.status,
      typeof structured.error === 'string' ? structured.error : 'unknown',
      typeof structured.message === 'string' ? structured.message : `${fallback} (${response.status})`,
      typeof structured.deleted_entries === 'number' ? structured.deleted_entries : null,
    );
  }
  if (typeof detail === 'string' && detail) {
    return new ProjectFilesApiError(response.status, 'unknown', detail, null);
  }
  return new ProjectFilesApiError(response.status, 'unknown', `${fallback} (${response.status})`, null);
}

async function fetchProjectFilesListing(
  projectId: string,
  workspaceId: string,
  path: string,
): Promise<ProjectFilesListing> {
  const query = new URLSearchParams({ project_id: projectId, workspace_id: workspaceId, path });
  const response = await fetch(`${apiBase}/api/project-files?${query.toString()}`);
  if (!response.ok) throw await parseProjectFilesApiError(response, 'Could not load Files');
  return (await response.json()) as ProjectFilesListing;
}

async function deleteProjectFilesEntry(
  projectId: string,
  workspaceId: string,
  path: string,
  entry: ProjectFileEntry,
): Promise<ProjectFilesDeleteResult> {
  const query = new URLSearchParams({
    project_id: projectId,
    workspace_id: workspaceId,
    path,
    expected_kind: entry.kind,
    expected_identity: entry.identity,
    recursive: entry.kind === 'directory' ? 'true' : 'false',
  });
  const response = await fetch(`${apiBase}/api/project-files?${query.toString()}`, { method: 'DELETE' });
  if (!response.ok) throw await parseProjectFilesApiError(response, 'Could not delete');
  return (await response.json()) as ProjectFilesDeleteResult;
}

function formatProjectFileSize(size: number | null): string {
  if (size === null) return '';
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  if (size < 1024 * 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  return `${(size / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

const projectFileKindLabels: Record<ProjectFileKind, string> = {
  file: 'file',
  directory: 'folder',
  symlink: 'link',
  other: 'special',
};

function ProjectFilesOverlay({
  projectId,
  workspaceId,
  onClose,
}: {
  projectId: string;
  workspaceId: string;
  onClose: () => void;
}) {
  const [pathComponents, setPathComponents] = useState<string[]>([]);
  const [listing, setListing] = useState<ProjectFilesListing | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [deleteTarget, setDeleteTarget] = useState<{ entry: ProjectFileEntry; path: string } | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);

  const mountedRef = useRef(true);
  const requestTokenRef = useRef(0);
  // Scope + path of the most recent request. A response is applied only when
  // its (projectId, workspaceId, path) still equals this, and no newer request
  // has superseded it -- so a stale response can never replace current state.
  const currentRequestRef = useRef({ scope: `${projectId}:${workspaceId}`, path: '' });
  const cancelButtonRef = useRef<HTMLButtonElement | null>(null);

  function isCurrent(token: number, scope: string, path: string) {
    return (
      mountedRef.current &&
      token === requestTokenRef.current &&
      scope === `${projectId}:${workspaceId}` &&
      scope === currentRequestRef.current.scope &&
      path === currentRequestRef.current.path
    );
  }

  async function load(components: string[]) {
    const path = components.join('/');
    const scope = `${projectId}:${workspaceId}`;
    const token = ++requestTokenRef.current;
    currentRequestRef.current = { scope, path };
    setIsLoading(true);
    try {
      const next = await fetchProjectFilesListing(projectId, workspaceId, path);
      if (!isCurrent(token, scope, path)) return;
      setListing(next);
      setPathComponents(components);
      setIsLoading(false);
    } catch (caught) {
      if (!isCurrent(token, scope, path)) return;
      if (caught instanceof ProjectFilesApiError && caught.code === 'path_not_found' && components.length > 0) {
        setNotice('That folder no longer exists. Showing the Workspace root.');
        void load([]);
        return;
      }
      setError(caught instanceof Error ? caught.message : 'Could not load Files.');
      setIsLoading(false);
    }
  }

  useEffect(() => {
    mountedRef.current = true;
    void load([]);
    return () => {
      mountedRef.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (deleteTarget) cancelButtonRef.current?.focus();
  }, [deleteTarget]);

  function reloadCurrent() {
    setError('');
    void load(pathComponents);
  }

  function navigateTo(components: string[]) {
    setNotice('');
    setError('');
    void load(components);
  }

  async function confirmDelete() {
    if (!deleteTarget || isDeleting) return;
    const { entry, path } = deleteTarget;
    setIsDeleting(true);
    setNotice('');
    let nextNotice = '';
    let nextError = '';
    let backToRoot = false;
    try {
      const result = await deleteProjectFilesEntry(projectId, workspaceId, path, entry);
      nextNotice = `Deleted ${projectFileKindLabels[result.deleted_kind]} "${entry.name}" (${result.deleted_entries} ${
        result.deleted_entries === 1 ? 'entry' : 'entries'
      }).`;
    } catch (caught) {
      if (caught instanceof ProjectFilesApiError) {
        if (caught.code === 'entry_not_found') {
          nextNotice = `"${entry.name}" was already gone.`;
        } else if (caught.code === 'path_not_found') {
          nextNotice = 'That folder no longer exists. Showing the Workspace root.';
          backToRoot = true;
        } else if (caught.deletedEntries !== null) {
          nextError = `${caught.message} Deletion was stopped and may be partial: ${caught.deletedEntries} ${
            caught.deletedEntries === 1 ? 'entry was' : 'entries were'
          } already removed and cannot be restored.`;
        } else {
          nextError = caught.message;
        }
      } else {
        nextError = caught instanceof Error ? caught.message : 'Could not delete.';
      }
    }
    // The overlay is keyed by scope, so an unmounted instance never applies this.
    if (!mountedRef.current) return;
    setIsDeleting(false);
    setDeleteTarget(null);
    setNotice(nextNotice);
    setError(nextError);
    void load(backToRoot ? [] : pathComponents);
  }

  function requestDelete(entry: ProjectFileEntry) {
    if (!listing || isDeleting) return;
    setDeleteTarget({ entry, path: [...pathComponents, entry.name].join('/') });
  }

  const busy = isLoading || isDeleting;

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="artifacts-modal project-files-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="project-files-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="artifacts-modal-header">
          <div>
            <h2 id="project-files-modal-title">Project Files</h2>
            <span>Ordinary working contents of the selected Workspace.</span>
            <p className="artifacts-modal-guidance">
              Deleting is permanent. Do not delete files while an agent, Run, or Tool is working with them.
            </p>
          </div>
          <div className="artifacts-modal-actions">
            <button type="button" className="secondary-action" onClick={reloadCurrent} disabled={busy}>
              {isLoading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="secondary-action" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        <div className="project-files-path">
          <button
            type="button"
            className="secondary-action"
            onClick={() => navigateTo(pathComponents.slice(0, -1))}
            disabled={busy || pathComponents.length === 0}
          >
            Up
          </button>
          <nav aria-label="Path" className="project-files-breadcrumbs">
            <button type="button" className="project-files-crumb" onClick={() => navigateTo([])} disabled={busy}>
              Workspace
            </button>
            {pathComponents.map((component, index) => (
              <React.Fragment key={`${index}:${component}`}>
                <span aria-hidden="true">/</span>
                <button
                  type="button"
                  className="project-files-crumb"
                  onClick={() => navigateTo(pathComponents.slice(0, index + 1))}
                  disabled={busy || index === pathComponents.length - 1}
                >
                  {component}
                </button>
              </React.Fragment>
            ))}
          </nav>
        </div>

        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}
        {notice && <div className="project-files-notice">{notice}</div>}

        <div className="artifacts-list project-files-list">
          {isLoading && !listing ? (
            <div className="artifacts-empty">Loading files.</div>
          ) : listing && listing.entries.length > 0 ? (
            listing.entries.map((entry) => (
              <div className="project-files-row" key={entry.name}>
                <span className={`project-files-kind project-files-kind-${entry.kind}`}>
                  {projectFileKindLabels[entry.kind]}
                </span>
                {entry.kind === 'directory' ? (
                  <button
                    type="button"
                    className="project-files-name project-files-name-link"
                    onClick={() => navigateTo([...pathComponents, entry.name])}
                    disabled={busy}
                  >
                    {entry.name}
                  </button>
                ) : (
                  <span className="project-files-name">{entry.name}</span>
                )}
                <span className="project-files-size">{formatProjectFileSize(entry.size)}</span>
                <span className="project-files-modified">{new Date(entry.modified).toLocaleString()}</span>
                <button
                  type="button"
                  className="secondary-action project-files-delete"
                  onClick={() => requestDelete(entry)}
                  disabled={busy}
                  aria-label={`Delete ${entry.name}`}
                >
                  Delete
                </button>
              </div>
            ))
          ) : listing && !error ? (
            <div className="artifacts-empty">This folder is empty.</div>
          ) : null}
          {listing && listing.truncated && (
            <div className="artifacts-empty">Only the first {listing.entries.length} entries are shown.</div>
          )}
          {listing && listing.omitted_entries > 0 && (
            <div className="artifacts-empty">
              {listing.omitted_entries} {listing.omitted_entries === 1 ? 'entry is' : 'entries are'} not shown
              (unsupported name or beyond the list limit).
            </div>
          )}
        </div>
      </section>

      {deleteTarget && (
        <div
          className="overlay-backdrop modal-backdrop project-files-confirm-backdrop"
          role="presentation"
          onClick={(event) => event.stopPropagation()}
          onKeyDown={(event) => {
            if (event.key === 'Escape' && !isDeleting) setDeleteTarget(null);
          }}
        >
          <section
            className="confirm-modal"
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="project-files-delete-title"
            onClick={(event) => event.stopPropagation()}
          >
            <h2 id="project-files-delete-title">
              {deleteTarget.entry.kind === 'directory'
                ? `Delete folder "${deleteTarget.entry.name}" and everything inside it?`
                : deleteTarget.entry.kind === 'symlink'
                  ? `Delete link "${deleteTarget.entry.name}"?`
                  : deleteTarget.entry.kind === 'other'
                    ? `Delete special entry "${deleteTarget.entry.name}"?`
                    : `Delete file "${deleteTarget.entry.name}"?`}
            </h2>
            <p>{deleteTarget.path}</p>
            <span>
              {deleteTarget.entry.kind === 'symlink'
                ? 'Only the link itself is removed; whatever it points to is not touched. '
                : ''}
              This cannot be undone.
            </span>
            <div className="confirm-actions">
              <button
                type="button"
                className="secondary-action"
                ref={cancelButtonRef}
                onClick={() => setDeleteTarget(null)}
                disabled={isDeleting}
              >
                Cancel
              </button>
              <button type="button" className="danger-action" onClick={() => void confirmDelete()} disabled={isDeleting}>
                {isDeleting ? 'Deleting…' : 'Delete'}
              </button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Build Infrastructure ADR Phase 6 (UI / operator workflow, §6.23/§6.26.8):
// the operator's entry into the Build backend. A Workspace-scoped overlay,
// opened from the "Workspace information" action group like Artifacts/Devices.
// It mirrors apps/server/app/build_operator_api.py's explicit DTOs
// field-for-field; it never sees log paths, registration internals or any
// server filesystem path. The operator chooses only a typed target -- the
// source commit is derived by the server (§6.5) and only DISPLAYED here.
// A finished package is served by the EXISTING Artifact routes and download
// action; nothing here copies bytes anywhere else.
// ---------------------------------------------------------------------------

function MilestoneLinkSelectorModal({
  artifactFilename,
  milestones,
  selectedMilestoneId,
  isSubmitting,
  error,
  onSelect,
  onCancel,
  onConfirm,
}: {
  artifactFilename: string;
  milestones: ProjectMilestone[];
  selectedMilestoneId: string;
  isSubmitting: boolean;
  error: string;
  onSelect: (milestoneId: string) => void;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onCancel}>
      <section
        className="confirm-modal milestone-link-selector"
        role="dialog"
        aria-modal="true"
        aria-labelledby="milestone-link-selector-title"
        onClick={(event) => event.stopPropagation()}
      >
        <h2 id="milestone-link-selector-title">Link to Milestone</h2>
        <p>{artifactFilename}</p>
        {milestones.length === 0 ? (
          <span className="milestone-empty">This Project has no milestones yet.</span>
        ) : (
          <label className="milestone-link-selector-field">
            <span>Milestone</span>
            <select
              value={selectedMilestoneId}
              onChange={(event) => onSelect(event.target.value)}
              disabled={isSubmitting}
              aria-label="Milestone"
            >
              <option value="">Select a milestone…</option>
              {milestones.map((milestone) => (
                <option key={milestone.id} value={milestone.id}>
                  {milestone.title || 'Untitled milestone'}
                </option>
              ))}
            </select>
          </label>
        )}
        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}
        <div className="confirm-actions">
          <button type="button" className="secondary-action" onClick={onCancel} disabled={isSubmitting}>
            Cancel
          </button>
          <button
            type="button"
            className="primary-action"
            onClick={onConfirm}
            disabled={isSubmitting || milestones.length === 0 || !selectedMilestoneId}
          >
            {isSubmitting ? 'Saving…' : 'Save'}
          </button>
        </div>
      </section>
    </div>
  );
}

// Mirrors DeleteChatModal's exact structural pattern (.confirm-modal /
// .confirm-actions), per the accepted ADR: no backdrop-click-to-cancel
// (an accidental outside click must never dismiss a destructive
// confirmation), fixed non-computed warning text, filename shown
// separately from -- never folded into -- the warning itself.
function ArtifactDeleteConfirmModal({
  artifact,
  isDeleting,
  onCancel,
  onConfirm,
}: {
  artifact: ArtifactMetadata;
  isDeleting: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop artifacts-delete-backdrop" role="presentation">
      <section className="confirm-modal" role="dialog" aria-modal="true" aria-labelledby="delete-artifact-title">
        <h2 id="delete-artifact-title">Delete Artifact</h2>
        <p>{artifact.filename}</p>
        <span>
          Delete this artifact? Existing Chat references will stop opening. Memory copies will not be deleted. If
          another Workspace uses the same directory, the artifact will also disappear there. This cannot be undone.
        </span>
        <div className="confirm-actions">
          <button type="button" className="secondary-action" onClick={onCancel} disabled={isDeleting}>
            Cancel
          </button>
          <button type="button" className="danger-action" onClick={onConfirm} disabled={isDeleting}>
            {isDeleting ? 'Deleting…' : 'Delete'}
          </button>
        </div>
      </section>
    </div>
  );
}

// Role-Aware Prompt Builder Phase 1 (ADR SS5.8): mirrors
// ArtifactDeleteConfirmModal's exact structural pattern (.confirm-modal /
// .confirm-actions) -- no backdrop-click-to-cancel, since an accidental
// outside click must never discard unsaved buffer text.
function PromptGeneratorOverwriteConfirmModal({
  onCancel,
  onConfirm,
}: {
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation">
      <section className="confirm-modal" role="dialog" aria-modal="true" aria-labelledby="generate-prompt-overwrite-title">
        <h2 id="generate-prompt-overwrite-title">Replace unsaved Prompt text?</h2>
        <span>
          The Prompt editor buffer has unsaved changes. Generating a new draft will replace them. This cannot be
          undone.
        </span>
        <div className="confirm-actions">
          <button type="button" className="secondary-action" onClick={onCancel}>
            Cancel
          </button>
          <button type="button" className="danger-action" onClick={onConfirm}>
            Generate anyway
          </button>
        </div>
      </section>
    </div>
  );
}

function formatToolStatus(status: ToolInfo['status']) {
  return status.replace(/_/g, ' ');
}

function formatWordPressReadinessStatus(status: WordPressReadinessResult['status']) {
  return status.replace(/_/g, ' ');
}

function formatToolAuthMethod(authMethod: string) {
  return authMethod.replace(/_/g, ' ');
}

function formatToolAction(action: ToolAction) {
  if (action === 'status') return 'Status';
  if (action === 'log') return 'Log';
  if (action === 'containers') return 'Containers';
  if (action === 'overview') return 'Overview';
  if (action === 'tables') return 'Tables';
  if (action === 'site_info') return 'Site information';
  if (action === 'list_posts') return 'List posts';
  if (action === 'bot_info') return 'Bot information';
  if (action === 'webhook_info') return 'Webhook information';
  return 'Images';
}

// Runtime Sessions Concurrency and Live System Panel Foundation Phase 1 ADR
// SS8: the Processes overlay. A read/action projection over the existing
// TerminalSession entity (SS13 of the ADR) -- not a new registry, not a
// generic Linux process manager. Bounded by construction to at most 2 rows
// (SS5-SS6's own cap), so this stays a compact list, never a paginated
// table (SS8's own non-goal).
function RuntimeSessionsOverlay({
  sessions,
  isLoading,
  error,
  terminatingSessionId,
  attachedSessionId,
  onRefresh,
  onClose,
  onTerminate,
}: {
  sessions: RuntimeSessionSummary[];
  isLoading: boolean;
  error: string;
  terminatingSessionId: string;
  attachedSessionId: string;
  onRefresh: () => void;
  onClose: () => void;
  onTerminate: (session: RuntimeSessionSummary) => void;
}) {
  const isAnyTerminationPending = terminatingSessionId !== '';

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="artifacts-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="runtime-sessions-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="artifacts-modal-header">
          <div>
            <h2 id="runtime-sessions-modal-title">Runtime Sessions</h2>
            <span>
              Non-terminated Terminal Runtime sessions across this CraftCore instance — at most 2 may be live at
              once. This is a visibility and recovery surface; normal Console control stays Stop or CLI exit.
            </span>
          </div>
          <div className="artifacts-modal-actions">
            <button
              type="button"
              className="secondary-action"
              onClick={onRefresh}
              disabled={isLoading || isAnyTerminationPending}
            >
              {isLoading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="secondary-action" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}

        <div className="artifacts-list">
          {isLoading && sessions.length === 0 ? (
            <div className="artifacts-empty">Loading Runtime sessions.</div>
          ) : sessions.length > 0 ? (
            sessions.map((session) => (
              <div key={session.session_id} className="tool-result">
                <div className="tool-result-header">
                  <strong>
                    {session.agent_id} / {session.provider_id}
                  </strong>
                  <span>{session.status}</span>
                </div>
                <dl className="tool-result-meta">
                  <div>
                    <dt>Session</dt>
                    <dd>
                      {session.session_id.slice(0, 8)}
                      {session.session_id === attachedSessionId ? ' · this tab’s Console' : ''}
                    </dd>
                  </div>
                  <div>
                    <dt>Project / Workspace</dt>
                    <dd>
                      {session.project_id} / {session.workspace_id}
                    </dd>
                  </div>
                  <div>
                    <dt>Created</dt>
                    <dd>{new Date(session.created_at).toLocaleString()}</dd>
                  </div>
                  <div>
                    <dt>Updated</dt>
                    <dd>{new Date(session.updated_at).toLocaleString()}</dd>
                  </div>
                </dl>
                <div className="artifacts-modal-actions">
                  <button
                    type="button"
                    className="secondary-action"
                    onClick={() => onTerminate(session)}
                    disabled={terminatingSessionId === session.session_id}
                  >
                    {terminatingSessionId === session.session_id ? 'Terminating…' : 'Terminate'}
                  </button>
                </div>
              </div>
            ))
          ) : (
            <div className="artifacts-empty">No live Terminal Runtime sessions.</div>
          )}
        </div>
      </section>
    </div>
  );
}

// Managed-Machine Governance and Device Connections ADR SS13 item 11 /
// SS5.11 / SS5.29: READ-ONLY presentation of the effective capability set
// the Device reported. There is deliberately no checkbox, Apply button,
// or "request reduction" action -- capability authority is LOCAL and hard
// on the Device; CraftCore only displays the last reported set.
function ToolResultView({ result }: { result: ToolExecutionResult }) {
  return (
    <div className="tool-result">
      <div className="tool-result-header">
        <strong>{formatToolAction(result.action)} result</strong>
        <span>{result.status}</span>
      </div>
      <dl className="tool-result-meta">
        <div>
          <dt>Exit code</dt>
          <dd>{result.exit_code ?? 'none'}</dd>
        </div>
        {result.truncated && (
          <div>
            <dt>Output</dt>
            <dd>truncated</dd>
          </div>
        )}
      </dl>
      <div className="tool-output-block">
        <strong>stdout</strong>
        <pre>{result.stdout || '(empty)'}</pre>
      </div>
      <div className="tool-output-block">
        <strong>stderr</strong>
        <pre>{result.stderr || '(empty)'}</pre>
      </div>
    </div>
  );
}

function ToolsOverlay({
  tools,
  isLoading,
  error,
  gitResult,
  gitRunError,
  runningGitAction,
  canRunGitActions,
  onGitAction,
  dockerResult,
  dockerRunError,
  runningDockerAction,
  onDockerAction,
  postgresResult,
  postgresRunError,
  runningPostgresAction,
  onPostgresAction,
  wordpressResult,
  wordpressReadiness,
  wordpressRunError,
  runningWordPressAction,
  isCheckingWordPress,
  onWordPressCheck,
  onWordPressAction,
  telegramBotResult,
  telegramBotReadiness,
  telegramBotRunError,
  runningTelegramBotAction,
  isCheckingTelegramBot,
  onTelegramBotCheck,
  onTelegramBotAction,
  telegramMtprotoStatus,
  telegramMtprotoError,
  isTelegramMtprotoBusy,
  telegramMtprotoPhone,
  telegramMtprotoCode,
  telegramMtprotoPassword,
  onTelegramMtprotoPhoneChange,
  onTelegramMtprotoCodeChange,
  onTelegramMtprotoPasswordChange,
  onTelegramMtprotoCheck,
  onTelegramMtprotoSubmitPhone,
  onTelegramMtprotoSubmitCode,
  onTelegramMtprotoSubmitPassword,
  onTelegramMtprotoCancel,
  onRefresh,
  onClose,
}: {
  tools: ToolInfo[];
  isLoading: boolean;
  error: string;
  gitResult: ToolExecutionResult | null;
  gitRunError: string;
  runningGitAction: GitToolAction | '';
  canRunGitActions: boolean;
  onGitAction: (action: GitToolAction) => void;
  dockerResult: ToolExecutionResult | null;
  dockerRunError: string;
  runningDockerAction: DockerToolAction | '';
  onDockerAction: (action: DockerToolAction) => void;
  postgresResult: ToolExecutionResult | null;
  postgresRunError: string;
  runningPostgresAction: PostgresToolAction | '';
  onPostgresAction: (action: PostgresToolAction) => void;
  wordpressResult: ToolExecutionResult | null;
  wordpressReadiness: WordPressReadinessResult | null;
  wordpressRunError: string;
  runningWordPressAction: WordPressToolAction | '';
  isCheckingWordPress: boolean;
  onWordPressCheck: () => void;
  onWordPressAction: (action: WordPressToolAction) => void;
  telegramBotResult: ToolExecutionResult | null;
  telegramBotReadiness: TelegramBotReadinessResult | null;
  telegramBotRunError: string;
  runningTelegramBotAction: TelegramBotToolAction | '';
  isCheckingTelegramBot: boolean;
  onTelegramBotCheck: () => void;
  onTelegramBotAction: (action: TelegramBotToolAction) => void;
  telegramMtprotoStatus: TelegramMtprotoStatusResult | null;
  telegramMtprotoError: string;
  isTelegramMtprotoBusy: boolean;
  telegramMtprotoPhone: string;
  telegramMtprotoCode: string;
  telegramMtprotoPassword: string;
  onTelegramMtprotoPhoneChange: (value: string) => void;
  onTelegramMtprotoCodeChange: (value: string) => void;
  onTelegramMtprotoPasswordChange: (value: string) => void;
  onTelegramMtprotoCheck: () => void;
  onTelegramMtprotoSubmitPhone: () => void;
  onTelegramMtprotoSubmitCode: () => void;
  onTelegramMtprotoSubmitPassword: () => void;
  onTelegramMtprotoCancel: () => void;
  onRefresh: () => void;
  onClose: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section className="tools-modal" role="dialog" aria-modal="true" aria-labelledby="tools-modal-title" onClick={(event) => event.stopPropagation()}>
        <div className="tools-modal-header">
          <div>
            <h2 id="tools-modal-title">Tools</h2>
            <span>Read-only Tool Registry</span>
          </div>
          <div className="snapshot-modal-actions">
            <button type="button" className="secondary-action" onClick={onRefresh} disabled={isLoading}>
              {isLoading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="secondary-action" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        <div className="tools-policy">
          Git, Docker, PostgreSQL, WordPress, and Telegram Bot expose explicit read-only checks. External-service credentials remain operator-managed.
          Telegram (Personal Account) additionally supports interactive phone/code/2FA authentication from this UI; submitted values are never stored
          or displayed back.
        </div>

        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}

        {isLoading && tools.length === 0 ? (
          <div className="snapshot-empty">Loading tools.</div>
        ) : tools.length > 0 ? (
          <div className="tool-card-grid">
            {tools.map((tool) => (
              <article key={tool.id} className="tool-card">
                <div className="tool-card-header">
                  <div>
                    <h3>{tool.name}</h3>
                    <span>{tool.category}</span>
                  </div>
                  <strong>{formatToolStatus(tool.status)}</strong>
                </div>
                <p>{tool.description}</p>
                <dl className="tool-meta">
                  <div>
                    <dt>Risk</dt>
                    <dd>{tool.risk}</dd>
                  </div>
                  <div>
                    <dt>Auth</dt>
                    <dd>{formatToolAuthMethod(tool.auth_method)}</dd>
                  </div>
                </dl>
                <div className="tool-detail">
                  <strong>Capabilities</strong>
                  <div className="tool-chip-list">
                    {tool.capabilities.map((capability) => (
                      <span key={capability}>{capability}</span>
                    ))}
                  </div>
                </div>
                {tool.id === 'git' && tool.status === 'available' && (
                  <div className="tool-actions" aria-label="Git actions">
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onGitAction('status')}
                      disabled={!canRunGitActions || runningGitAction !== ''}
                    >
                      {runningGitAction === 'status' ? 'Checking…' : 'Status'}
                    </button>
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onGitAction('log')}
                      disabled={!canRunGitActions || runningGitAction !== ''}
                    >
                      {runningGitAction === 'log' ? 'Loading…' : 'Log'}
                    </button>
                  </div>
                )}
                {tool.id === 'git' && gitRunError && (
                  <div className="memory-error" role="alert">
                    {gitRunError}
                  </div>
                )}
                {tool.id === 'git' && gitResult && (
                  <ToolResultView result={gitResult} />
                )}
                {tool.id === 'docker' && tool.status === 'available' && (
                  <div className="tool-actions" aria-label="Docker actions">
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onDockerAction('containers')}
                      disabled={runningDockerAction !== ''}
                    >
                      {runningDockerAction === 'containers' ? 'Loading…' : 'Containers'}
                    </button>
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onDockerAction('images')}
                      disabled={runningDockerAction !== ''}
                    >
                      {runningDockerAction === 'images' ? 'Loading…' : 'Images'}
                    </button>
                  </div>
                )}
                {tool.id === 'docker' && dockerRunError && (
                  <div className="memory-error" role="alert">
                    {dockerRunError}
                  </div>
                )}
                {tool.id === 'docker' && dockerResult && (
                  <ToolResultView result={dockerResult} />
                )}
                {tool.id === 'postgres' && tool.status === 'available' && (
                  <div className="tool-actions" aria-label="PostgreSQL actions">
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onPostgresAction('overview')}
                      disabled={runningPostgresAction !== ''}
                    >
                      {runningPostgresAction === 'overview' ? 'Loading…' : 'Overview'}
                    </button>
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onPostgresAction('tables')}
                      disabled={runningPostgresAction !== ''}
                    >
                      {runningPostgresAction === 'tables' ? 'Loading…' : 'Tables'}
                    </button>
                  </div>
                )}
                {tool.id === 'postgres' && postgresRunError && (
                  <div className="memory-error" role="alert">
                    {postgresRunError}
                  </div>
                )}
                {tool.id === 'postgres' && postgresResult && (
                  <ToolResultView result={postgresResult} />
                )}
                {tool.id === 'wordpress' && tool.status === 'available' && (
                  <div className="tool-actions" aria-label="WordPress actions">
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={onWordPressCheck}
                      disabled={isCheckingWordPress || runningWordPressAction !== ''}
                    >
                      {isCheckingWordPress ? 'Checking…' : 'Check'}
                    </button>
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onWordPressAction('site_info')}
                      disabled={isCheckingWordPress || runningWordPressAction !== ''}
                    >
                      {runningWordPressAction === 'site_info' ? 'Loading…' : 'Site information'}
                    </button>
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onWordPressAction('list_posts')}
                      disabled={isCheckingWordPress || runningWordPressAction !== ''}
                    >
                      {runningWordPressAction === 'list_posts' ? 'Loading…' : 'List posts'}
                    </button>
                  </div>
                )}
                {tool.id === 'wordpress' && wordpressRunError && (
                  <div className="memory-error" role="alert">
                    {wordpressRunError}
                  </div>
                )}
                {tool.id === 'wordpress' && wordpressReadiness && (
                  <div className="tool-detail" aria-label="WordPress readiness result">
                    <strong>Readiness: {formatWordPressReadinessStatus(wordpressReadiness.status)}</strong>
                    <span>{wordpressReadiness.message}</span>
                  </div>
                )}
                {tool.id === 'wordpress' && wordpressResult && (
                  <ToolResultView result={wordpressResult} />
                )}
                {tool.id === 'telegram_bot' && tool.status === 'available' && (
                  <div className="tool-actions" aria-label="Telegram Bot actions">
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={onTelegramBotCheck}
                      disabled={isCheckingTelegramBot || runningTelegramBotAction !== ''}
                    >
                      {isCheckingTelegramBot ? 'Checking…' : 'Check'}
                    </button>
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onTelegramBotAction('bot_info')}
                      disabled={isCheckingTelegramBot || runningTelegramBotAction !== ''}
                    >
                      {runningTelegramBotAction === 'bot_info' ? 'Loading…' : 'Bot information'}
                    </button>
                    <button
                      type="button"
                      className="secondary-action"
                      onClick={() => onTelegramBotAction('webhook_info')}
                      disabled={isCheckingTelegramBot || runningTelegramBotAction !== ''}
                    >
                      {runningTelegramBotAction === 'webhook_info' ? 'Loading…' : 'Webhook information'}
                    </button>
                  </div>
                )}
                {tool.id === 'telegram_bot' && telegramBotRunError && (
                  <div className="memory-error" role="alert">
                    {telegramBotRunError}
                  </div>
                )}
                {tool.id === 'telegram_bot' && telegramBotReadiness && (
                  <div className="tool-detail" aria-label="Telegram Bot readiness result">
                    <strong>Readiness: {telegramBotReadiness.status.replace(/_/g, ' ')}</strong>
                    <span>{telegramBotReadiness.message}</span>
                  </div>
                )}
                {tool.id === 'telegram_bot' && telegramBotResult && (
                  <ToolResultView result={telegramBotResult} />
                )}
                {tool.id === 'telegram_mtproto' && tool.status === 'available' && (
                  <TelegramMtprotoLoginPanel
                    status={telegramMtprotoStatus}
                    error={telegramMtprotoError}
                    isBusy={isTelegramMtprotoBusy}
                    phone={telegramMtprotoPhone}
                    code={telegramMtprotoCode}
                    password={telegramMtprotoPassword}
                    onPhoneChange={onTelegramMtprotoPhoneChange}
                    onCodeChange={onTelegramMtprotoCodeChange}
                    onPasswordChange={onTelegramMtprotoPasswordChange}
                    onCheck={onTelegramMtprotoCheck}
                    onSubmitPhone={onTelegramMtprotoSubmitPhone}
                    onSubmitCode={onTelegramMtprotoSubmitCode}
                    onSubmitPassword={onTelegramMtprotoSubmitPassword}
                    onCancel={onTelegramMtprotoCancel}
                  />
                )}
                {tool.install_instructions.length > 0 && (
                  <div className="tool-detail">
                    <strong>Setup</strong>
                    {tool.install_instructions.map((instruction) => (
                      <span key={instruction}>{instruction}</span>
                    ))}
                  </div>
                )}
                {tool.auth_instructions.length > 0 && (
                  <div className="tool-detail">
                    <strong>Authentication</strong>
                    {tool.auth_instructions.map((instruction) => (
                      <span key={instruction}>{instruction}</span>
                    ))}
                  </div>
                )}
                {tool.notes && (
                  <div className="tool-detail">
                    <strong>Notes</strong>
                    <span>{tool.notes}</span>
                  </div>
                )}
              </article>
            ))}
          </div>
        ) : (
          <div className="snapshot-empty">No tools registered.</div>
        )}
      </section>
    </div>
  );
}

// Telegram MTProto Tool Execution Phase 1 (docs/decisions/
// telegram-mtproto-tool-execution-phase1-adr.md SS5.12, Revision 1, closes
// Finding 3): phone/code/password are controlled inputs backed only by the
// parent App component's in-memory useState (never localStorage/
// sessionStorage/URL); every step is a POST with a JSON body (never a
// query string, ADR SS5.8); this component never calls Diagnostics.log and
// never logs the raw request/response to the console.
function TelegramMtprotoLoginPanel({
  status,
  error,
  isBusy,
  phone,
  code,
  password,
  onPhoneChange,
  onCodeChange,
  onPasswordChange,
  onCheck,
  onSubmitPhone,
  onSubmitCode,
  onSubmitPassword,
  onCancel,
}: {
  status: TelegramMtprotoStatusResult | null;
  error: string;
  isBusy: boolean;
  phone: string;
  code: string;
  password: string;
  onPhoneChange: (value: string) => void;
  onCodeChange: (value: string) => void;
  onPasswordChange: (value: string) => void;
  onCheck: () => void;
  onSubmitPhone: () => void;
  onSubmitCode: () => void;
  onSubmitPassword: () => void;
  onCancel: () => void;
}) {
  const state = status?.state ?? null;
  return (
    <div className="tool-detail" aria-label="Telegram MTProto authentication">
      <strong>Authentication{state ? `: ${state.replace(/_/g, ' ')}` : ''}</strong>
      {status && <span>{status.message}</span>}
      {error && (
        <div className="memory-error" role="alert">
          {error}
        </div>
      )}
      {(state === null || state === 'not_configured' || state === 'authenticated') && (
        <div className="tool-actions">
          <button type="button" className="secondary-action" onClick={onCheck} disabled={isBusy}>
            {isBusy ? 'Checking…' : state === null ? 'Check status' : 'Refresh status'}
          </button>
        </div>
      )}
      {state === 'authentication_required' && (
        <form
          className="server-form"
          onSubmit={(event) => {
            event.preventDefault();
            onSubmitPhone();
          }}
        >
          <label>
            <span>Phone number</span>
            <input type="tel" autoComplete="off" value={phone} onChange={(event) => onPhoneChange(event.target.value)} disabled={isBusy} />
          </label>
          <div className="tool-actions">
            <button type="submit" className="secondary-action" disabled={isBusy || phone.trim() === ''}>
              {isBusy ? 'Starting…' : 'Start login'}
            </button>
          </div>
        </form>
      )}
      {state === 'code_required' && (
        <form
          className="server-form"
          onSubmit={(event) => {
            event.preventDefault();
            onSubmitCode();
          }}
        >
          <label>
            <span>Login code</span>
            <input
              type="text"
              inputMode="numeric"
              autoComplete="off"
              value={code}
              onChange={(event) => onCodeChange(event.target.value)}
              disabled={isBusy}
            />
          </label>
          <div className="tool-actions">
            <button type="submit" className="secondary-action" disabled={isBusy || code.trim() === ''}>
              {isBusy ? 'Submitting…' : 'Submit code'}
            </button>
            <button type="button" className="secondary-action" onClick={onCancel} disabled={isBusy}>
              Cancel
            </button>
          </div>
        </form>
      )}
      {state === 'password_required' && (
        <form
          className="server-form"
          onSubmit={(event) => {
            event.preventDefault();
            onSubmitPassword();
          }}
        >
          <label>
            <span>Cloud password (2FA)</span>
            <input type="password" autoComplete="off" value={password} onChange={(event) => onPasswordChange(event.target.value)} disabled={isBusy} />
          </label>
          <div className="tool-actions">
            <button type="submit" className="secondary-action" disabled={isBusy || password === ''}>
              {isBusy ? 'Submitting…' : 'Submit password'}
            </button>
            <button type="button" className="secondary-action" onClick={onCancel} disabled={isBusy}>
              Cancel
            </button>
          </div>
        </form>
      )}
      {state === 'ready' && status?.identity && (
        <dl className="tool-meta">
          <div>
            <dt>Telegram user id</dt>
            <dd>{status.identity.telegram_user_id}</dd>
          </div>
          {status.identity.username && (
            <div>
              <dt>Username</dt>
              <dd>@{status.identity.username}</dd>
            </div>
          )}
          {(status.identity.first_name || status.identity.last_name) && (
            <div>
              <dt>Name</dt>
              <dd>{[status.identity.first_name, status.identity.last_name].filter(Boolean).join(' ')}</dd>
            </div>
          )}
        </dl>
      )}
    </div>
  );
}

// Project Workflow Product Model Clarification Revision 3 (docs/decisions/
// project-workflow-product-model-clarification-adr.md §5.5): the Prompt
// editor is a large, standalone text-preparation surface, architecturally
// distinct from the Chat composer. `text`/`onTextChange` is the editor's own
// working buffer (App()'s `promptEditorText`), never the Chat composer's own
// `prompt` state -- no prop here ever reads or writes that state. Save/
// Cancel/Clean are App()-level handlers (persistence, discard-on-close, and
// buffer-only clear respectively); Copy/Paste are self-contained here since
// they only ever touch this component's own textarea and the system
// clipboard, reusing copyTextToClipboard() and the same
// navigator.clipboard.readText() permission-denied/unavailable handling the
// terminal's Paste button already established (main.tsx pasteClipboardIntoTerminal).
function PromptEditorOverlay({
  text,
  onTextChange,
  onSave,
  onCancel,
  onClean,
  isSaving,
  isLoading,
  error,
  availableRoles,
  targetRole,
  onTargetRoleChange,
  intent,
  onIntentChange,
  isGenerating,
  generatorError,
  onGenerate,
}: {
  text: string;
  onTextChange: (value: string) => void;
  onSave: () => void;
  onCancel: () => void;
  onClean: () => void;
  isSaving: boolean;
  isLoading: boolean;
  error: string;
  availableRoles: string[];
  targetRole: string;
  onTargetRoleChange: (value: string) => void;
  intent: string;
  onIntentChange: (value: string) => void;
  isGenerating: boolean;
  generatorError: string;
  onGenerate: () => void;
}) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [clipboardNotice, setClipboardNotice] = useState('');

  async function copyBuffer() {
    try {
      const result = await copyTextToClipboard(text);
      setClipboardNotice('');
      Diagnostics.log({
        category: 'UI',
        component: 'PromptEditor',
        action: 'PROMPT_EDITOR_COPIED',
        reason: 'manual_button',
        message: 'Prompt editor text copied',
        details: { length: text.length, ...result },
      });
    } catch (copyError) {
      setClipboardNotice('Copy failed.');
      Diagnostics.log({
        category: 'ERROR',
        component: 'PromptEditor',
        action: 'PROMPT_EDITOR_COPY_FAILED',
        reason: 'manual_button',
        message: 'Prompt editor copy failed',
        details: formatUnknownDetails(copyError),
      });
    }
  }

  // Unlike the terminal's Paste button (a functional necessity xterm.js
  // requires), a plain <textarea> already accepts native browser paste
  // (focus + Ctrl+V) for free -- this button is a deliberate convenience
  // affordance only (ADR §5.5). It inserts at the current caret position
  // (or selection), matching what native paste would do, rather than always
  // appending to the end of the buffer.
  async function pasteIntoBuffer() {
    const clipboardRead = navigator.clipboard?.readText;
    if (!clipboardRead) {
      setClipboardNotice('Clipboard read is not available in this browser.');
      return;
    }
    let clipboardText: string;
    try {
      clipboardText = await clipboardRead.call(navigator.clipboard);
    } catch {
      setClipboardNotice('Paste failed: clipboard permission denied.');
      return;
    }
    if (!clipboardText) {
      setClipboardNotice('Clipboard is empty.');
      return;
    }
    setClipboardNotice('');
    const textarea = textareaRef.current;
    const selectionStart = textarea?.selectionStart ?? text.length;
    const selectionEnd = textarea?.selectionEnd ?? text.length;
    onTextChange(text.slice(0, selectionStart) + clipboardText + text.slice(selectionEnd));
  }

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onCancel}>
      <section
        className="prompt-editor-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="prompt-editor-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="prompt-editor-modal-header">
          <div>
            <h2 id="prompt-editor-modal-title">Prompt</h2>
            <span>
              A large staging surface for drafting text upstream of the Chat composer -- not synchronized with it.
              Copy from here, Paste into the composer, when ready.
            </span>
          </div>
          <button type="button" className="overlay-close-icon" aria-label="Close Prompt editor" onClick={onCancel}>
            ×
          </button>
        </div>
        {error && (
          <div className="prompt-editor-error" role="alert">
            {error}
          </div>
        )}
        {clipboardNotice && (
          <div className="prompt-editor-notice" role="status">
            {clipboardNotice}
          </div>
        )}
        <textarea
          ref={textareaRef}
          className="prompt-editor-textarea"
          value={text}
          onChange={(event) => onTextChange(event.target.value)}
          placeholder="Draft a large prompt here, then Copy it into the Chat composer when ready."
          disabled={isLoading}
        />
        <div className="prompt-generator-panel">
          {availableRoles.length === 0 ? (
            <span className="prompt-generator-unavailable">
              No platform roles are installed -- role-backed prompt generation is unavailable.
            </span>
          ) : (
            <>
              <select
                value={targetRole}
                onChange={(event) => onTargetRoleChange(event.target.value)}
                disabled={isLoading || isGenerating}
              >
                <option value="">Select target role...</option>
                {availableRoles.map((role) => (
                  <option key={role} value={role}>
                    {role}
                  </option>
                ))}
              </select>
              <input
                type="text"
                value={intent}
                onChange={(event) => onIntentChange(event.target.value)}
                placeholder="Describe the task for that role..."
                disabled={isLoading || isGenerating}
              />
              <button
                type="button"
                onClick={onGenerate}
                disabled={isLoading || isGenerating || !targetRole || !intent.trim()}
              >
                {isGenerating ? 'Generating…' : 'Generate Prompt'}
              </button>
            </>
          )}
        </div>
        {generatorError && (
          <div className="prompt-editor-error" role="alert">
            {generatorError}
          </div>
        )}
        <div className="prompt-editor-modal-actions">
          <button type="button" onClick={onClean} disabled={isLoading}>
            Clean
          </button>
          <button type="button" onClick={() => void pasteIntoBuffer()} disabled={isLoading}>
            Paste
          </button>
          <button type="button" onClick={() => void copyBuffer()} disabled={isLoading}>
            Copy
          </button>
          <button type="button" onClick={onCancel} disabled={isSaving}>
            Cancel
          </button>
          <button type="button" onClick={onSave} disabled={isLoading || isSaving}>
            {isSaving ? 'Saving…' : 'Save'}
          </button>
        </div>
      </section>
    </div>
  );
}

// Settings -- Platform Roles Management Phase 3 (docs/decisions/
// role-aware-prompt-builder-product-capability-foundation-phase3-adr.md
// SS5.1): Settings is a neutral shell; "Roles" is its first, currently
// only section, not the whole surface (superseding Phase 2's SS5.7
// flat-modal shape, SS10.1). Reuses the same .overlay-backdrop/
// .modal-backdrop pattern every other overlay in this file already uses.
// Still no manual edit of an existing role's text (SS6 Non-Goals) -- list,
// view, import, and (new in Phase 3) delete an Added role.
function SettingsOverlay({
  independentConsoleSettings,
  roles,
  isRolesLoading,
  rolesError,
  selectedRoleId,
  selectedRoleDetail,
  isRoleDetailLoading,
  roleDetailError,
  isImporting,
  importError,
  onSelectRole,
  onImport,
  onRequestDeleteRole,
  onClose,
}: {
  independentConsoleSettings?: FrontendComposition['independentConsoleSettings'];
  roles: PlatformRoleSummary[];
  isRolesLoading: boolean;
  rolesError: string;
  selectedRoleId: string;
  selectedRoleDetail: PlatformRoleDetail | null;
  isRoleDetailLoading: boolean;
  roleDetailError: string;
  isImporting: boolean;
  importError: string;
  onSelectRole: (roleId: string) => void;
  onImport: (file: File, name: string) => void;
  onRequestDeleteRole: (role: PlatformRoleSummary) => void;
  onClose: () => void;
}) {
  const [activeSection, setActiveSection] = useState<
    'roles' | 'secrets' | 'mcp' | 'platform-capabilities' | 'additional' | 'platform-control'
  >('roles');
  const [importName, setImportName] = useState('');
  const [importFile, setImportFile] = useState<File | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  function handleImportSubmit() {
    if (!importFile) return;
    onImport(importFile, importName);
    setImportName('');
    setImportFile(null);
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  }

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="settings-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="settings-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="settings-modal-header">
          <h2 id="settings-modal-title">Settings</h2>
          <button type="button" className="overlay-close-icon" aria-label="Close Settings" onClick={onClose}>
            ×
          </button>
        </div>
        <div className="settings-modal-layout">
          <nav className="settings-sections-nav" aria-label="Settings sections">
            <ul>
              <li>
                <button
                  type="button"
                  className={activeSection === 'roles' ? 'settings-section-item selected' : 'settings-section-item'}
                  aria-current={activeSection === 'roles' ? 'page' : undefined}
                  onClick={() => setActiveSection('roles')}
                >
                  Roles
                </button>
              </li>
              <li>
                <button
                  type="button"
                  className={activeSection === 'secrets' ? 'settings-section-item selected' : 'settings-section-item'}
                  aria-current={activeSection === 'secrets' ? 'page' : undefined}
                  onClick={() => setActiveSection('secrets')}
                >
                  Secrets
                </button>
              </li>
              <li><button type="button" className={activeSection === 'mcp' ? 'settings-section-item selected' : 'settings-section-item'} aria-current={activeSection === 'mcp' ? 'page' : undefined} onClick={() => setActiveSection('mcp')}>MCP</button></li>
              <li>
                <button
                  type="button"
                  className={
                    activeSection === 'platform-capabilities' ? 'settings-section-item selected' : 'settings-section-item'
                  }
                  aria-current={activeSection === 'platform-capabilities' ? 'page' : undefined}
                  onClick={() => setActiveSection('platform-capabilities')}
                >
                  Platform Capabilities
                </button>
              </li>
              {independentConsoleSettings && (
                <li>
                  <button
                    type="button"
                    className={
                      activeSection === 'additional' ? 'settings-section-item selected' : 'settings-section-item'
                    }
                    aria-current={activeSection === 'additional' ? 'page' : undefined}
                    onClick={() => setActiveSection('additional')}
                  >
                    {independentConsoleSettings.label}
                  </button>
                </li>
              )}
              <li>
                <button
                  type="button"
                  className={
                    activeSection === 'platform-control' ? 'settings-section-item selected' : 'settings-section-item'
                  }
                  aria-current={activeSection === 'platform-control' ? 'page' : undefined}
                  onClick={() => setActiveSection('platform-control')}
                >
                  Platform Control
                </button>
              </li>
            </ul>
          </nav>
          {activeSection === 'secrets' && <SecretsSettingsPanel />}
          {activeSection === 'mcp' && <McpSettingsPanel />}
          {activeSection === 'platform-capabilities' && <PlatformCapabilitiesSettingsPanel />}
          {activeSection === 'additional' && independentConsoleSettings?.panel}
          {activeSection === 'platform-control' && <PlatformControlSettingsPanel />}
          {activeSection === 'roles' && (
          <div className="settings-section-panel">
            <div className="settings-section-panel-header">
              <h3>Roles</h3>
              <span>Platform Roles Library -- role contracts available to Prompt Builder from every Project/Workspace.</span>
            </div>
            <div className="settings-modal-body">
              <div className="settings-roles-list">
                {isRolesLoading ? (
                  <span className="settings-roles-loading">Loading…</span>
                ) : rolesError ? (
                  <span className="settings-roles-error" role="alert">
                    {rolesError}
                  </span>
                ) : roles.length === 0 ? (
                  <span className="settings-roles-empty">No platform roles are installed.</span>
                ) : (
                  <ul>
                    {roles.map((role) => (
                      <li key={role.id} className="settings-role-list-item">
                        <button
                          type="button"
                          className={
                            role.id === selectedRoleId ? 'settings-role-item selected' : 'settings-role-item'
                          }
                          onClick={() => onSelectRole(role.id)}
                        >
                          <span>{role.name}</span>
                          <span
                            className={role.is_builtin ? 'settings-role-badge builtin' : 'settings-role-badge added'}
                          >
                            {role.is_builtin ? 'Built-in' : 'Added'}
                          </span>
                        </button>
                        {!role.is_builtin && (
                          <button
                            type="button"
                            className="settings-role-delete-button"
                            aria-label={`Delete role "${role.name}"`}
                            onClick={() => onRequestDeleteRole(role)}
                          >
                            Delete
                          </button>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              <div className="settings-role-detail">
                {isRoleDetailLoading ? (
                  <span>Loading…</span>
                ) : roleDetailError ? (
                  <span className="settings-roles-error" role="alert">
                    {roleDetailError}
                  </span>
                ) : selectedRoleDetail ? (
                  <>
                    <div className="settings-role-detail-header">
                      <h3>{selectedRoleDetail.name}</h3>
                      <span
                        className={
                          selectedRoleDetail.is_builtin ? 'settings-role-badge builtin' : 'settings-role-badge added'
                        }
                      >
                        {selectedRoleDetail.is_builtin ? 'Built-in' : 'Added'}
                      </span>
                    </div>
                    <pre className="settings-role-contract-text">{selectedRoleDetail.contract_text}</pre>
                  </>
                ) : (
                  <span className="settings-role-detail-placeholder">Select a role to view its contract.</span>
                )}
              </div>
            </div>
            <div className="settings-import-panel">
              <input
                ref={fileInputRef}
                type="file"
                accept=".md,text/markdown,text/plain"
                onChange={(event) => setImportFile(event.target.files?.[0] ?? null)}
                disabled={isImporting}
              />
              <input
                type="text"
                value={importName}
                onChange={(event) => setImportName(event.target.value)}
                placeholder="Role name (defaults to the file name)"
                disabled={isImporting}
              />
              <button type="button" onClick={handleImportSubmit} disabled={isImporting || !importFile}>
                {isImporting ? 'Importing…' : 'Import role (.md)'}
              </button>
            </div>
            {importError && (
              <div className="settings-import-error" role="alert">
                {importError}
              </div>
            )}
          </div>
          )}
        </div>
      </section>
    </div>
  );
}

// Settings -> Platform Capabilities (docs/decisions/platform-capabilities-adr.md
// SS4.5): a self-contained, read-only section. It renders only what
// GET /api/platform-capabilities (domain index) and, on first expansion of a
// domain, GET /api/platform-capabilities/{domain_id} return -- no capability
// prose lives in the frontend. Descriptive only: it grants no permission.
type PlatformCapabilityIndexDomain = {
  id: string;
  title: string;
  capabilities: { id: string; name: string }[];
};

type PlatformCapability = {
  id: string;
  name: string;
  description: string;
  access: Record<string, string[]>;
  limits?: string[];
};

type PlatformCapabilityDomainState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'loaded'; capabilities: PlatformCapability[] };

const PLATFORM_CAPABILITY_CHANNEL_LABELS: Record<string, string> = {
  ui: 'UI',
  mcp: 'MCP',
  agent: 'Agent',
  api: 'API',
};

function PlatformCapabilitiesSettingsPanel() {
  const [domains, setDomains] = useState<PlatformCapabilityIndexDomain[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [expandedIds, setExpandedIds] = useState<string[]>([]);
  const [domainStates, setDomainStates] = useState<Record<string, PlatformCapabilityDomainState>>({});

  useEffect(() => {
    let cancelled = false;
    async function loadIndex() {
      try {
        const response = await fetch(`${apiBase}/api/platform-capabilities`);
        if (!response.ok) {
          throw new Error(`Could not load platform capabilities (${response.status}).`);
        }
        const data = (await response.json()) as { domains: PlatformCapabilityIndexDomain[] };
        if (!cancelled) setDomains(data.domains);
      } catch (error) {
        const message = error instanceof Error ? error.message : 'Could not load platform capabilities.';
        if (!cancelled) setLoadError(message);
        Diagnostics.log({
          category: 'ERROR',
          component: 'Settings',
          action: 'PLATFORM_CAPABILITIES_LOAD_FAILED',
          reason: 'api_response',
          message: 'Platform capabilities index failed to load',
          details: { error: message },
        });
      } finally {
        if (!cancelled) setIsLoading(false);
      }
    }
    void loadIndex();
    return () => {
      cancelled = true;
    };
  }, []);

  async function loadDomain(domainId: string) {
    setDomainStates((current) => ({ ...current, [domainId]: { status: 'loading' } }));
    try {
      const response = await fetch(`${apiBase}/api/platform-capabilities/${encodeURIComponent(domainId)}`);
      if (!response.ok) {
        throw new Error(`Could not load this domain (${response.status}).`);
      }
      const data = (await response.json()) as { capabilities: PlatformCapability[] };
      setDomainStates((current) => ({ ...current, [domainId]: { status: 'loaded', capabilities: data.capabilities } }));
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not load this domain.';
      setDomainStates((current) => ({ ...current, [domainId]: { status: 'error', message } }));
      Diagnostics.log({
        category: 'ERROR',
        component: 'Settings',
        action: 'PLATFORM_CAPABILITY_DOMAIN_LOAD_FAILED',
        reason: 'api_response',
        message: 'Platform capability domain failed to load',
        details: { domainId, error: message },
      });
    }
  }

  function toggleDomain(domainId: string) {
    const isExpanded = expandedIds.includes(domainId);
    setExpandedIds((current) => (isExpanded ? current.filter((id) => id !== domainId) : [...current, domainId]));
    // First expansion (or a retry after an error) fetches the domain; a
    // loaded domain is not refetched on later toggles.
    const state = domainStates[domainId];
    if (!isExpanded && (!state || state.status === 'error')) {
      void loadDomain(domainId);
    }
  }

  return (
    <div className="settings-section-panel">
      <div className="settings-section-panel-header">
        <h3>Platform Capabilities</h3>
        <span>
          What CraftCore can currently do and how to reach it. Descriptive only -- not a permission; approvals and
          access checks still apply.
        </span>
      </div>
      {isLoading ? (
        <span className="settings-roles-loading">Loading…</span>
      ) : loadError ? (
        <span className="settings-roles-error" role="alert">
          {loadError}
        </span>
      ) : (
        <div className="settings-capabilities-body">
          {domains.map((domain) => {
            const isExpanded = expandedIds.includes(domain.id);
            const state = domainStates[domain.id];
            const panelId = `platform-capability-domain-${domain.id}`;
            return (
              <div key={domain.id} className="settings-capability-domain">
                <button
                  type="button"
                  className="settings-capability-domain-toggle"
                  aria-expanded={isExpanded}
                  aria-controls={panelId}
                  onClick={() => toggleDomain(domain.id)}
                >
                  <span className="settings-capability-domain-title">{domain.title}</span>
                  <span className="settings-capability-domain-count">{domain.capabilities.length}</span>
                </button>
                {isExpanded && (
                  <div id={panelId} className="settings-capability-domain-body">
                    {!state || state.status === 'loading' ? (
                      <span className="settings-roles-loading">Loading…</span>
                    ) : state.status === 'error' ? (
                      <span className="settings-roles-error" role="alert">
                        {state.message}
                      </span>
                    ) : (
                      <ul className="settings-capability-list">
                        {state.capabilities.map((capability) => (
                          <li key={capability.id} className="settings-capability">
                            <div className="settings-capability-name">{capability.name}</div>
                            <div className="settings-capability-description">{capability.description}</div>
                            <dl className="settings-capability-access" aria-label={`${capability.name} access`}>
                              {Object.entries(capability.access).map(([channel, identifiers]) => (
                                <div key={channel} className="settings-capability-access-row">
                                  <dt>{PLATFORM_CAPABILITY_CHANNEL_LABELS[channel] ?? channel}</dt>
                                  <dd>{identifiers.length > 0 ? identifiers.join(', ') : '—'}</dd>
                                </div>
                              ))}
                            </dl>
                            {capability.limits && capability.limits.length > 0 && (
                              <ul className="settings-capability-limits" aria-label={`${capability.name} limits`}>
                                {capability.limits.map((limit) => (
                                  <li key={limit}>{limit}</li>
                                ))}
                              </ul>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// Settings -> Secrets (Secure Credentials Vault Foundation Phase 1 ADR
// SS5.7): a self-contained section. It shows labels and Configured / Not
// configured status only -- there is no Reveal control, no Delete control,
// and no `migration_ready` indicator anywhere (ADR SS5.7, SS14 item 3).
// Add and Replace ask only for the new secret value (plus a Name for a new
// Custom Secret); the value lives in local state only until submit/cancel
// and is never written to Diagnostics or any log.
type SecretsEditTarget =
  | { kind: 'standard'; standardKey: string; label: string; isReplace: boolean }
  | { kind: 'custom-replace'; id: string; label: string }
  | { kind: 'custom-add' };

async function readVaultErrorMessage(response: Response, fallback: string): Promise<string> {
  const body = (await response.json().catch(() => null)) as
    | { detail?: { message?: unknown } | string }
    | null;
  const detail = body?.detail;
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
    return detail.message;
  }
  return `${fallback} (${response.status}).`;
}

function SecretsSettingsPanel() {
  const [standardSecrets, setStandardSecrets] = useState<StandardSecretStatus[]>([]);
  const [customSecrets, setCustomSecrets] = useState<CustomSecretMetadata[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [editTarget, setEditTarget] = useState<SecretsEditTarget | null>(null);
  const [mcpConcurrency, setMcpConcurrency] = useState<{ revision: number; secret_versions: Record<string, number | null> } | null>(null);
  const [nameInput, setNameInput] = useState('');
  const [valueInput, setValueInput] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState('');

  async function loadSecrets() {
    setLoadError('');
    try {
      const [standardResponse, customResponse, mcpResponse] = await Promise.all([
        fetch(`${apiBase}/api/secrets/standard`),
        fetch(`${apiBase}/api/secrets/custom`),
        fetch(`${apiBase}/api/settings/mcp`),
      ]);
      if (!standardResponse.ok) {
        throw new Error(await readVaultErrorMessage(standardResponse, 'Could not load standard secrets'));
      }
      if (!customResponse.ok) {
        throw new Error(await readVaultErrorMessage(customResponse, 'Could not load custom secrets'));
      }
      const standardData = (await standardResponse.json()) as { secrets: StandardSecretStatus[] };
      const customData = (await customResponse.json()) as { secrets: CustomSecretMetadata[] };
      setMcpConcurrency(mcpResponse.ok ? await mcpResponse.json() : null);
      setStandardSecrets(standardData.secrets);
      setCustomSecrets(customData.secrets);
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not load secrets.';
      setLoadError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'Settings',
        action: 'VAULT_SECRETS_LOAD_FAILED',
        reason: 'api_response',
        message: 'Vault secrets list failed to load',
        details: { error: message },
      });
    } finally {
      setIsLoading(false);
    }
  }

  useEffect(() => {
    void loadSecrets();
  }, []);

  function beginEdit(target: SecretsEditTarget) {
    setEditTarget(target);
    setNameInput('');
    setValueInput('');
    setSubmitError('');
  }

  function cancelEdit() {
    setEditTarget(null);
    setNameInput('');
    setValueInput('');
    setSubmitError('');
  }

  async function submitSecret() {
    if (!editTarget || isSubmitting) return;
    setIsSubmitting(true);
    setSubmitError('');
    try {
      let response: Response;
      if (editTarget.kind === 'standard') {
        response = await fetch(`${apiBase}/api/secrets/standard/${encodeURIComponent(editTarget.standardKey)}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ value: valueInput, ...(editTarget.standardKey.startsWith('mcp_') ? {
            expected_mcp_revision: mcpConcurrency?.revision, expected_mcp_versions: mcpConcurrency?.secret_versions,
          } : {}) }),
        });
      } else if (editTarget.kind === 'custom-add') {
        response = await fetch(`${apiBase}/api/secrets/custom`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: nameInput, value: valueInput }),
        });
      } else {
        response = await fetch(`${apiBase}/api/secrets/custom/${encodeURIComponent(editTarget.id)}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ value: valueInput }),
        });
      }
      if (!response.ok) {
        throw new Error(await readVaultErrorMessage(response, 'Could not save this secret'));
      }
      Diagnostics.log({
        category: 'INFO',
        component: 'Settings',
        action: 'VAULT_SECRET_SAVED',
        reason: 'user_click',
        message: 'Vault secret saved',
        details: { kind: editTarget.kind },
      });
      cancelEdit();
      await loadSecrets();
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not save this secret.';
      setSubmitError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'Settings',
        action: 'VAULT_SECRET_SAVE_FAILED',
        reason: 'api_response',
        message: 'Vault secret save failed',
        details: { kind: editTarget.kind, error: message },
      });
    } finally {
      setValueInput('');
      setIsSubmitting(false);
    }
  }

  function renderEditForm(target: SecretsEditTarget) {
    const isReplace =
      target.kind === 'custom-replace' || (target.kind === 'standard' && target.isReplace);
    const canSubmit =
      valueInput.trim() !== '' && (target.kind !== 'custom-add' || nameInput.trim() !== '');
    return (
      <form
        className="settings-secret-form"
        onSubmit={(event) => {
          event.preventDefault();
          void submitSecret();
        }}
      >
        {target.kind === 'custom-add' && (
          <label>
            <span>Name</span>
            <input
              type="text"
              aria-label="Custom secret name"
              value={nameInput}
              autoComplete="off"
              spellCheck={false}
              onChange={(event) => setNameInput(event.target.value)}
            />
          </label>
        )}
        <label>
          <span>{isReplace ? 'New secret' : 'Secret'}</span>
          <input
            type="password"
            aria-label={isReplace ? 'New secret value' : 'Secret value'}
            value={valueInput}
            autoComplete="new-password"
            spellCheck={false}
            placeholder={isReplace ? 'stored — enter a new value to replace' : 'Enter secret value'}
            onChange={(event) => setValueInput(event.target.value)}
          />
        </label>
        {submitError && (
          <div className="settings-roles-error" role="alert">
            {submitError}
          </div>
        )}
        <div className="settings-secret-form-actions">
          <button type="button" onClick={cancelEdit} disabled={isSubmitting}>
            Cancel
          </button>
          <button type="submit" disabled={isSubmitting || !canSubmit}>
            {isSubmitting ? 'Saving…' : isReplace ? 'Replace' : 'Add'}
          </button>
        </div>
      </form>
    );
  }

  return (
    <div className="settings-section-panel">
      <div className="settings-section-panel-header">
        <h3>Secrets</h3>
        <span>Encrypted server-side secrets. Stored values are never shown.</span>
      </div>
      {isLoading ? (
        <span className="settings-roles-loading">Loading…</span>
      ) : loadError ? (
        <span className="settings-roles-error" role="alert">
          {loadError}
        </span>
      ) : (
        <div className="settings-secrets-body">
          <h4>Standard Secrets</h4>
          <ul className="settings-secrets-list" aria-label="Standard Secrets">
            {standardSecrets.map((secret) => {
              const isEditing = editTarget?.kind === 'standard' && editTarget.standardKey === secret.standard_key;
              return (
                <li key={secret.standard_key} className="settings-secret-row">
                  <div className="settings-secret-row-main">
                    <span className="settings-secret-label">{secret.label}</span>
                    <span
                      className={
                        secret.configured ? 'settings-secret-status configured' : 'settings-secret-status'
                      }
                    >
                      {secret.configured ? 'Configured' : 'Not configured'}
                    </span>
                    <button
                      type="button"
                      onClick={() =>
                        beginEdit({
                          kind: 'standard',
                          standardKey: secret.standard_key,
                          label: secret.label,
                          isReplace: secret.configured,
                        })
                      }
                      disabled={isSubmitting}
                    >
                      {secret.configured ? 'Replace' : 'Add'}
                    </button>
                  </div>
                  {isEditing && editTarget && renderEditForm(editTarget)}
                </li>
              );
            })}
          </ul>
          <h4>Custom Secrets</h4>
          {customSecrets.length === 0 ? (
            <span className="settings-roles-empty">No custom secrets.</span>
          ) : (
            <ul className="settings-secrets-list" aria-label="Custom Secrets">
              {customSecrets.map((secret) => {
                const isEditing = editTarget?.kind === 'custom-replace' && editTarget.id === secret.id;
                return (
                  <li key={secret.id} className="settings-secret-row">
                    <div className="settings-secret-row-main">
                      <span className="settings-secret-label">{secret.name}</span>
                      <span className="settings-secret-status configured">Configured</span>
                      <button
                        type="button"
                        onClick={() => beginEdit({ kind: 'custom-replace', id: secret.id, label: secret.name })}
                        disabled={isSubmitting}
                      >
                        Replace
                      </button>
                    </div>
                    {isEditing && editTarget && renderEditForm(editTarget)}
                  </li>
                );
              })}
            </ul>
          )}
          {editTarget?.kind === 'custom-add' ? (
            renderEditForm(editTarget)
          ) : (
            <div>
              <button type="button" onClick={() => beginEdit({ kind: 'custom-add' })} disabled={isSubmitting}>
                + Add Custom
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// Mirrors RemoveProjectConfirmModal/ArtifactDeleteConfirmModal's exact
// structural pattern (.confirm-modal/.confirm-actions), per the accepted
// Phase 3 ADR SS5.5: no backdrop-click-to-cancel (an accidental outside
// click must never dismiss a destructive confirmation).
function DeletePlatformRoleConfirmModal({
  role,
  error,
  isDeleting,
  onCancel,
  onConfirm,
}: {
  role: PlatformRoleSummary;
  error: string;
  isDeleting: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation">
      <section
        className="confirm-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="delete-platform-role-title"
      >
        <h2 id="delete-platform-role-title">Delete Role</h2>
        <p>Delete platform role "{role.name}"?</p>
        <span>
          This cannot be undone. Any Project/Workspace that selects this role in Prompt Builder after this will see
          it as unavailable.
        </span>
        {error && (
          <div className="settings-roles-error" role="alert">
            {error}
          </div>
        )}
        <div className="confirm-actions">
          <button type="button" className="secondary-action" onClick={onCancel} disabled={isDeleting}>
            Cancel
          </button>
          <button type="button" className="danger-action" onClick={onConfirm} disabled={isDeleting}>
            {isDeleting ? 'Deleting…' : 'Delete'}
          </button>
        </div>
      </section>
    </div>
  );
}

function DebugLogsOverlay({
  entries,
  onClear,
  onClose,
}: {
  entries: DiagnosticsEvent[];
  onClear: () => void;
  onClose: () => void;
}) {
  async function copyLogs() {
    try {
      const result = await copyTextToClipboard(Diagnostics.exportJson());
      Diagnostics.log({
        category: 'UI',
        component: 'DebugMode',
        action: 'DEBUG_LOGS_COPIED',
        reason: 'manual_button',
        message: 'Debug logs copied',
        details: { count: entries.length, ...result },
      });
    } catch (error) {
      Diagnostics.log({
        category: 'ERROR',
        component: 'DebugMode',
        action: 'DEBUG_LOGS_COPY_FAILED',
        reason: 'manual_button',
        message: 'Failed to copy debug logs',
        details: formatUnknownDetails(error),
      });
    }
  }

  function exportLogs() {
    const filename = `debug-log-${safeExportTimestamp()}.json`;
    downloadJsonFile(filename, Diagnostics.exportJson());
    Diagnostics.log({
      category: 'UI',
      component: 'DebugMode',
      action: 'DEBUG_LOGS_EXPORTED',
      reason: 'manual_button',
      message: 'Debug logs exported',
      details: { count: entries.length, filename },
    });
  }

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation">
      <section className="debug-overlay" role="dialog" aria-modal="true" aria-label="Debug Logs">
        <div className="debug-header">
          <div>
            <h2>Debug Logs</h2>
            <p>Recent frontend diagnostics from this browser session.</p>
          </div>
          <button type="button" className="overlay-close-icon" aria-label="Close Debug Logs" onClick={onClose}>
            ×
          </button>
        </div>
        <div className="debug-toolbar">
          <button type="button" onClick={onClear}>
            Clear logs
          </button>
          <button type="button" onClick={() => void copyLogs()}>
            Copy logs
          </button>
          <button type="button" onClick={exportLogs}>
            Export Logs
          </button>
          <button type="button" onClick={onClose}>
            Close panel
          </button>
        </div>
        <div className="debug-log-list">
          {entries.length === 0 ? (
            <div className="debug-empty">No debug logs yet.</div>
          ) : (
            entries.map((entry) => (
              <article key={entry.id} className="debug-log-entry">
                <div>
                  <time>{entry.timestamp}</time>
                  <strong>{entry.category}</strong>
                  <span>{entry.component}</span>
                </div>
                <p>
                  <span>{entry.action}</span>
                  {entry.reason && <em>{entry.reason}</em>}
                  {entry.message}
                </p>
                {entry.details !== undefined && (
                  <details>
                    <summary>Details</summary>
                    <pre>{JSON.stringify(entry.details, null, 2)}</pre>
                  </details>
                )}
              </article>
            ))
          )}
        </div>
      </section>
    </div>
  );
}

const diagnosticsTimelineFilters: { value: DiagnosticsTimelineFilter; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'chat_run', label: 'Chat Runs' },
  { value: 'terminal_session', label: 'Runtime Sessions' },
  { value: 'failed', label: 'Failed / Timeout' },
];

function matchesDiagnosticsTimelineFilter(event: BackendDiagnosticsEvent, filter: DiagnosticsTimelineFilter): boolean {
  if (filter === 'all') return true;
  if (filter === 'chat_run') return event.subject_type === 'chat_run';
  if (filter === 'terminal_session') return event.subject_type === 'terminal_session';
  return event.event_type === 'failed';
}

// Concise, one-line summary for a row -- the full raw payload is still
// available via the row's own <details> disclosure. Only ever reads keys
// already known to appear in real chat_run/terminal_session payloads
// (see main.py's default_event_bus.publish call sites); anything else
// falls back to a truncated raw JSON preview.
function summarizeDiagnosticsEventPayload(event: BackendDiagnosticsEvent): string {
  const payload = event.payload;
  if (!payload || Object.keys(payload).length === 0) return 'no payload';

  const knownKeys = [
    'error',
    'reason',
    'execution_mode',
    'agent_id',
    'provider_id',
    'assistant_message_id',
    'actionable',
    'request_id',
  ];
  const parts: string[] = [];
  for (const key of knownKeys) {
    const value = payload[key];
    if (value === undefined || value === null || value === '') continue;
    parts.push(`${key}: ${String(value)}`);
  }
  if (parts.length > 0) return parts.join(' · ');

  const raw = JSON.stringify(payload);
  return raw.length > 140 ? `${raw.slice(0, 140)}…` : raw;
}

function DiagnosticsTimelineOverlay({
  events,
  isLoading,
  error,
  filter,
  onFilterChange,
  onRefresh,
  onExportDiagnostics,
  onClose,
}: {
  events: BackendDiagnosticsEvent[];
  isLoading: boolean;
  error: string;
  filter: DiagnosticsTimelineFilter;
  onFilterChange: (filter: DiagnosticsTimelineFilter) => void;
  onRefresh: () => void;
  onExportDiagnostics: () => Promise<void>;
  onClose: () => void;
}) {
  const [isExporting, setIsExporting] = useState(false);
  const [exportError, setExportError] = useState('');
  const filteredEvents = events.filter((event) => matchesDiagnosticsTimelineFilter(event, filter));

  async function exportDiagnostics() {
    setIsExporting(true);
    setExportError('');
    try {
      await onExportDiagnostics();
    } catch (error) {
      setExportError(error instanceof Error ? error.message : 'Diagnostics export failed.');
    } finally {
      setIsExporting(false);
    }
  }

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation">
      <section className="debug-overlay" role="dialog" aria-modal="true" aria-label="Events Timeline">
        <div className="debug-header">
          <div>
            <h2>Events Timeline</h2>
            <p>Recent backend diagnostics events (chat runs, Runtime sessions) from GET /api/events.</p>
          </div>
          <button type="button" className="overlay-close-icon" aria-label="Close Events Timeline" onClick={onClose}>
            ×
          </button>
        </div>
        <div className="debug-toolbar">
          {diagnosticsTimelineFilters.map((option) => (
            <button
              key={option.value}
              type="button"
              className={filter === option.value ? 'selected' : undefined}
              onClick={() => onFilterChange(option.value)}
            >
              {option.label}
            </button>
          ))}
          <button type="button" onClick={onRefresh} disabled={isLoading}>
            {isLoading ? 'Refreshing…' : 'Refresh'}
          </button>
          <button type="button" onClick={() => void exportDiagnostics()} disabled={isExporting}>
            {isExporting ? 'Exporting…' : 'Export Diagnostics'}
          </button>
          <button type="button" onClick={onClose}>
            Close panel
          </button>
        </div>
        <p className="diagnostics-export-warning">
          Export may include sensitive data from logs, errors, command previews, and event payloads.
        </p>
        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}
        {exportError && (
          <div className="memory-error" role="alert">
            {exportError}
          </div>
        )}
        <div className="debug-log-list">
          {isLoading && events.length === 0 ? (
            <div className="debug-empty">Loading events…</div>
          ) : filteredEvents.length === 0 ? (
            <div className="debug-empty">
              {events.length === 0 ? 'No events recorded yet.' : 'No events match this filter.'}
            </div>
          ) : (
            filteredEvents.map((event) => (
              <article
                key={event.event_id}
                className={event.event_type === 'failed' ? 'debug-log-entry debug-log-entry-failed' : 'debug-log-entry'}
              >
                <div>
                  <time>{event.occurred_at}</time>
                  <strong>{event.event_type}</strong>
                  <span>{event.subject_type}</span>
                </div>
                <p>
                  <span>{event.subject_id}</span>
                  {summarizeDiagnosticsEventPayload(event)}
                </p>
                {event.payload && (
                  <details>
                    <summary>Payload</summary>
                    <pre>{JSON.stringify(event.payload, null, 2)}</pre>
                  </details>
                )}
              </article>
            ))
          )}
        </div>
      </section>
    </div>
  );
}

// Project Workflow Product Model Clarification (docs/decisions/
// project-workflow-product-model-clarification-adr.md SS5.7): Project View
// is the sole full editor for every ProjectLifecycle/ProjectMilestone field
// a user can change. As of Project Plan Consistency Foundation Phase 1
// (docs/decisions/project-plan-consistency-foundation-phase1-adr.md), that
// set is narrower than it once was: `goal`, `architecture_notes`, and
// Current Stage (a structured choice among Milestones, stored as
// `current_stage_milestone_id`) remain user-editable here; Progress and
// Status are now server-computed and read-only everywhere, including here.
// It relocates, rather than reimplements, the exact form state and
// save/validation logic the right-panel `lifecycle-panel` editor already
// had (ADR SS9) -- every prop below is an existing App()-level piece of
// state or handler, passed down the same way every other overlay in this
// file already receives its data (see WorkspaceOverviewOverlay above). No
// new endpoint is introduced; saving still goes through the existing
// Lifecycle PATCH and milestone CRUD endpoints unchanged.
function ProjectViewOverlay({
  project,
  projects,
  selectedProjectId,
  onSelectProject,
  isRenamingProject,
  renameProjectValue,
  renameProjectError,
  onRenameProjectValueChange,
  onStartRenameProject,
  onCancelRenameProject,
  onConfirmRenameProject,
  isCreateProjectOpen,
  onCreateProjectOpenChange,
  newProjectName,
  onNewProjectNameChange,
  newProjectPath,
  onNewProjectPathChange,
  newProjectError,
  onCreateProject,
  onRequestRemoveProject,
  lifecycleForm,
  onLifecycleFieldChange,
  onSaveLifecycle,
  milestoneForms,
  onMilestoneFormChange,
  onSaveMilestone,
  onRequestDeleteMilestone,
  onOpenCreateMilestoneModal,
  artifactMilestoneLinkCounts,
  artifactMilestoneLinksError,
  workspaceUpdateHighlight,
  focusSection,
  onUseArchitecturePlanAsContext,
  onUseProjectPlanAsContext,
  onClose,
}: {
  project: Project | undefined;
  // Revision 2 (docs/decisions/project-workflow-product-model-
  // clarification-adr.md SS5.7): Project Management -- select/create/
  // rename/remove -- relocated here verbatim from the right panel's Quick
  // Overview. Every prop below is the exact same App()-level state/handler
  // the right panel already used; no new state, validation, or endpoint.
  projects: Project[];
  selectedProjectId: string;
  onSelectProject: (project: Project) => void;
  isRenamingProject: boolean;
  renameProjectValue: string;
  renameProjectError: string;
  onRenameProjectValueChange: (value: string) => void;
  onStartRenameProject: () => void;
  onCancelRenameProject: () => void;
  onConfirmRenameProject: () => void;
  isCreateProjectOpen: boolean;
  onCreateProjectOpenChange: (open: boolean) => void;
  newProjectName: string;
  onNewProjectNameChange: (value: string) => void;
  newProjectPath: string;
  onNewProjectPathChange: (value: string) => void;
  newProjectError: string;
  onCreateProject: (event: React.FormEvent<HTMLFormElement>) => void;
  onRequestRemoveProject: () => void;
  lifecycleForm: LifecycleFormState;
  onLifecycleFieldChange: (field: keyof LifecycleFormState, value: string) => void;
  onSaveLifecycle: () => void;
  milestoneForms: Record<string, MilestoneFormState>;
  onMilestoneFormChange: (milestoneId: string, form: MilestoneFormState) => void;
  onSaveMilestone: (milestoneId: string) => void;
  onRequestDeleteMilestone: (milestone: ProjectMilestone) => void;
  onOpenCreateMilestoneModal: () => void;
  artifactMilestoneLinkCounts: Record<string, number>;
  artifactMilestoneLinksError: string;
  workspaceUpdateHighlight: { kind: 'lifecycle' } | { kind: 'milestone'; milestoneId: string } | null;
  focusSection: 'architecture' | 'plan' | null;
  onUseArchitecturePlanAsContext: () => void;
  onUseProjectPlanAsContext: () => void;
  onClose: () => void;
}) {
  const architectureSectionRef = useRef<HTMLElement>(null);
  const planSectionRef = useRef<HTMLElement>(null);

  // ADR SS5.7: opened "focused on the relevant section" -- a scroll, not a
  // second navigation model; every field on every section remains reachable
  // regardless of which button opened this overlay.
  useEffect(() => {
    const target =
      focusSection === 'architecture'
        ? architectureSectionRef.current
        : focusSection === 'plan'
          ? planSectionRef.current
          : null;
    target?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }, [focusSection]);

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="project-view-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="project-view-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="project-view-modal-header">
          <div>
            <h2 id="project-view-modal-title">Project View</h2>
            <span>{project ? project.name : 'No project selected'}</span>
          </div>
          <div className="project-view-modal-actions">
            <button type="button" className="primary-action" onClick={onSaveLifecycle} disabled={!project}>
              Save
            </button>
            <button type="button" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        {/* ADR SS5.1/SS5.2/SS5.7 (Revision 2): Project Information &
            Management -- "what is this project, and how do I manage it as a
            record?" project name + `goal` (shared context for both Planning
            sections below), plus the Project entity's own management
            actions. Usable with zero Projects selected: Create Project
            below is never disabled by `!project` -- this section is the
            user-facing route for creating the first Project. */}
        <section className="project-view-section project-card">
          <div className="section-title">Project Information</div>
          <p className="project-view-section-hint">What is this project, and how do I manage it?</p>

          {/* Revision 2: Project Management, relocated verbatim from the
              right panel -- same state, same handlers, same validation,
              same POST/PATCH/DELETE /api/projects endpoints, same
              RemoveProjectConfirmModal (rendered by App(), unchanged). */}
          <div className="project-select-panel">
            <div className="section-title">Saved Projects</div>
            <select
              value={selectedProjectId}
              onChange={(event) => {
                const found = projects.find((item) => item.id === event.target.value);
                if (found) onSelectProject(found);
              }}
            >
              {projects.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                </option>
              ))}
            </select>
          </div>

          <details
            className="project-create-panel"
            open={isCreateProjectOpen}
            onToggle={(event) => onCreateProjectOpenChange(event.currentTarget.open)}
          >
            <summary>Create Project</summary>
            <form className="project-create-form" onSubmit={onCreateProject}>
              <input
                value={newProjectName}
                onChange={(event) => onNewProjectNameChange(event.target.value)}
                placeholder="Project name"
                aria-label="Project name"
              />
              <details className="project-create-advanced">
                <summary>Advanced</summary>
                <label>
                  <span>Custom workspace path (optional)</span>
                  <input
                    value={newProjectPath}
                    onChange={(event) => onNewProjectPathChange(event.target.value)}
                    placeholder="/path/to/existing/project"
                  />
                </label>
              </details>
              {newProjectError && (
                <div className="project-create-error" role="alert">
                  {newProjectError}
                </div>
              )}
              <button type="submit" className="project-create-action">
                + Create Project
              </button>
            </form>
          </details>

          <div className="project-view-readonly-field">
            <span>Project name</span>
            {isRenamingProject ? (
              <div className="project-rename-form">
                <input
                  value={renameProjectValue}
                  onChange={(event) => onRenameProjectValueChange(event.target.value)}
                  aria-label="Project name"
                  autoFocus
                />
                <div className="project-rename-actions">
                  <button type="button" onClick={onConfirmRenameProject}>
                    Save
                  </button>
                  <button type="button" onClick={onCancelRenameProject}>
                    Cancel
                  </button>
                </div>
                {renameProjectError && (
                  <div className="project-create-error" role="alert">
                    {renameProjectError}
                  </div>
                )}
              </div>
            ) : (
              <div className="project-rename-display">
                <strong>{project ? project.name : 'No project selected'}</strong>
                <button type="button" onClick={onStartRenameProject} disabled={!project}>
                  Rename
                </button>
              </div>
            )}
          </div>

          <label className="project-view-full-field">
            <span>Goal</span>
            <textarea
              value={lifecycleForm.goal}
              onChange={(event) => onLifecycleFieldChange('goal', event.target.value)}
              disabled={!project}
            />
          </label>

          <button type="button" className="danger-action" onClick={onRequestRemoveProject} disabled={!project}>
            Remove Project
          </button>
        </section>

        {/* ADR SS5.3: Architecture Plan is the user-facing name for
            `architecture_notes`; the field remains the only
            lifecycle_field_update target, so this section visibly marks it
            as agent-proposable. */}
        <section
          ref={architectureSectionRef}
          className={
            focusSection === 'architecture'
              ? 'project-view-section project-card project-view-section-focused'
              : 'project-view-section project-card'
          }
        >
          <div className="project-view-section-header">
            <div>
              <div className="section-title">Architecture Plan</div>
              <p className="project-view-section-hint">Where are we going and how will we build it?</p>
            </div>
            <button type="button" onClick={onUseArchitecturePlanAsContext} disabled={!project}>
              Use as Chat context
            </button>
          </div>
          <label
            className={
              workspaceUpdateHighlight?.kind === 'lifecycle'
                ? 'project-view-full-field workspace-update-highlight'
                : 'project-view-full-field'
            }
          >
            <span className="project-view-field-label">
              Architecture Notes
              <span
                className="agent-proposal-badge"
                title="The agent can propose updates to this field from Chat; each proposal still requires your explicit approval."
              >
                Agent can propose updates
              </span>
            </span>
            <textarea
              value={lifecycleForm.architecture_notes}
              onChange={(event) => onLifecycleFieldChange('architecture_notes', event.target.value)}
              disabled={!project}
            />
          </label>
        </section>

        {/* Project Plan Consistency Foundation Phase 1 (docs/decisions/
            project-plan-consistency-foundation-phase1-adr.md SS5.3/SS5.4/
            SS5.5): Project Plan is the user-facing name for Current Stage +
            Progress + Status + Milestones together. Current Stage is now a
            structured choice among this Project's own Milestones, never
            free text; Progress/Status are server-computed, read-only, and
            no longer part of the editable form at all. */}
        <section
          ref={planSectionRef}
          className={
            focusSection === 'plan'
              ? 'project-view-section project-card project-view-section-focused'
              : 'project-view-section project-card'
          }
        >
          <div className="project-view-section-header">
            <div>
              <div className="section-title">Project Plan</div>
              <p className="project-view-section-hint">Stage, progress, status, and milestones.</p>
            </div>
            <button type="button" onClick={onUseProjectPlanAsContext} disabled={!project}>
              Use as Chat context
            </button>
          </div>
          <div className="lifecycle-form lifecycle-form-scalars-only">
            <label>
              <span>Current Stage</span>
              <select
                value={lifecycleForm.current_stage_milestone_id}
                onChange={(event) => onLifecycleFieldChange('current_stage_milestone_id', event.target.value)}
                disabled={!project}
              >
                <option value="">Not set</option>
                {project?.lifecycle.milestones.map((milestone) => (
                  <option key={milestone.id} value={milestone.id}>
                    {milestone.title}
                  </option>
                ))}
              </select>
            </label>
            <div className="lifecycle-readonly-field">
              <span>Progress</span>
              <p>{project?.lifecycle.progress ?? ''}</p>
            </div>
            <div className="lifecycle-readonly-field">
              <span>Status</span>
              <p>{project?.lifecycle.status ?? ''}</p>
            </div>
          </div>

          <div className="milestone-section-header">
            <div className="section-title">Milestones</div>
            <button type="button" onClick={onOpenCreateMilestoneModal} disabled={!project}>
              + Add Milestone
            </button>
          </div>
          {artifactMilestoneLinksError && (
            <div className="milestone-linked-count-error" role="alert">
              Linked artifact counts unavailable: {artifactMilestoneLinksError}
            </div>
          )}
          <div className="milestone-list">
            {project && project.lifecycle.milestones.length === 0 ? (
              <div className="milestone-empty">No milestones yet.</div>
            ) : (
              project?.lifecycle.milestones.map((milestone) => {
                const form = milestoneForms[milestone.id] ?? milestoneToForm(milestone);
                const linkedArtifactCount = artifactMilestoneLinkCounts[milestone.id] ?? 0;
                return (
                  <article
                    key={milestone.id}
                    className={
                      workspaceUpdateHighlight?.kind === 'milestone' &&
                      workspaceUpdateHighlight.milestoneId === milestone.id
                        ? 'milestone-item workspace-update-highlight'
                        : 'milestone-item'
                    }
                  >
                    <div className="milestone-row">
                      <input
                        className="milestone-title-input"
                        value={form.title}
                        onChange={(event) => onMilestoneFormChange(milestone.id, { ...form, title: event.target.value })}
                      />
                      <select
                        className="milestone-status-input"
                        value={form.status}
                        onChange={(event) =>
                          onMilestoneFormChange(milestone.id, { ...form, status: event.target.value as MilestoneStatus })
                        }
                      >
                        <option value="planned">Planned</option>
                        <option value="completed">Completed</option>
                      </select>
                      <button type="button" onClick={() => onSaveMilestone(milestone.id)}>
                        Save
                      </button>
                      <button type="button" className="danger-action" onClick={() => onRequestDeleteMilestone(milestone)}>
                        Delete
                      </button>
                    </div>
                    {linkedArtifactCount > 0 && (
                      <span className="milestone-linked-count">
                        {linkedArtifactCount === 1 ? '1 linked artifact' : `${linkedArtifactCount} linked artifacts`}
                      </span>
                    )}
                    <details className="milestone-details">
                      <summary>Details</summary>
                      <textarea
                        className="milestone-description-input"
                        value={form.description}
                        onChange={(event) =>
                          onMilestoneFormChange(milestone.id, { ...form, description: event.target.value })
                        }
                      />
                      <textarea
                        className="milestone-notes-input"
                        value={form.notes}
                        onChange={(event) => onMilestoneFormChange(milestone.id, { ...form, notes: event.target.value })}
                      />
                    </details>
                  </article>
                );
              })
            )}
          </div>
        </section>
      </section>
    </div>
  );
}

export function App({ composition }: { composition?: FrontendComposition }) {
  const [projects, setProjects] = useState<Project[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState<string>(() => readPersistentValue(uiPersistentKeys.selectedProjectId));
  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string>(() => readPersistentValue(uiPersistentKeys.selectedWorkspaceId));
  const [chats, setChats] = useState<ChatSummary[]>([]);
  const [agents, setAgents] = useState<AgentInfo[]>([]);
  // First-Run Guidance Foundation Phase 1 (ADR SS6): true from mount until
  // the first loadAgents() call resolves (success or failure). Needed
  // because `agents` starts as [] and is otherwise indistinguishable from
  // "confirmed zero usable agents" -- never persisted, never reset back to
  // true after the initial load completes.
  const [isAgentsLoading, setIsAgentsLoading] = useState(true);
  const [agentCheckStates, setAgentCheckStates] = useState<Record<string, AgentCheckState>>({});
  // '' means no agent has been explicitly chosen yet for the next (not yet
  // persisted) chat. It must never default to a concrete agent id: the
  // Agent selector should show "Select agent..." until the user picks one.
  // Model Selection Persistence: hydrated from the session-scoped pre-Chat
  // draft record (uiSessionKeys.nextChatSelection) so an F5 before a real
  // Chat exists no longer resets this to blank -- see
  // readPersistedNextChatSelection() and the write-back effect below.
  const [nextChatAgentId, setNextChatAgentId] = useState<string>(() => readPersistedNextChatSelection().agentId);
  const [newChatDraftIds, setNewChatDraftIds] = useState<Set<string>>(() => new Set());
  // Managed Chat Agent Model + Reasoning Selection ADR section 28: the
  // draft (not-yet-persisted) Chat's Model/Reasoning selection -- '' means
  // Provider Default / no explicit effort, mirroring nextChatAgentId's own
  // shape and lifetime exactly. Sent as selected_model/
  // selected_reasoning_effort at createChat() time; irrelevant once a real
  // Chat exists (its own selected_model/selected_reasoning_effort take
  // over, mutable via PATCH /api/chats/{id}/model). Model Selection
  // Persistence: hydrated together with nextChatAgentId above, from the
  // same coherent persisted record -- never independently.
  const [nextChatModel, setNextChatModel] = useState<string>(() => readPersistedNextChatSelection().model);
  const [nextChatReasoningEffort, setNextChatReasoningEffort] = useState<string>(
    () => readPersistedNextChatSelection().reasoningEffort,
  );
  const [modelCatalogsByAgent, setModelCatalogsByAgent] = useState<Record<string, ProviderModelCatalog>>({});
  const [isModelCatalogLoading, setIsModelCatalogLoading] = useState(false);
  const [isRefreshingModelCatalog, setIsRefreshingModelCatalog] = useState(false);
  const [modelSelectionError, setModelSelectionError] = useState('');
  const [contextResetError, setContextResetError] = useState('');
  // The Chat a Reset Context request is in flight for (null = none), so the
  // pending state and any error belong to that Chat only.
  const [resettingContextChatId, setResettingContextChatId] = useState<string | null>(null);
  // Role Execution Foundation (docs/decisions/
  // role-execution-foundation-adr.md SS3.2/SS3.10): per-Run, client-side
  // convenience state only (retained across messages as an ordinary React
  // state, never persisted server-side as a Chat default). Defaults to an
  // explicit "No role" (state B) rather than the legacy absent state C,
  // so the new composer control always sends an explicit, discriminated
  // decision once it exists in the UI.
  const [roleSelectionState, setRoleSelectionState] = useState<RoleSelectionState>('no_role');
  const [selectedRoleName, setSelectedRoleName] = useState<string>('');
  const [executionRoles, setExecutionRoles] = useState<CanonicalExecutionRole[]>([]);
  const [isRoleSelectorExpanded, setIsRoleSelectorExpanded] = useState(false);
  // Browser Verification correction: the expanded role-selector listbox is
  // absolutely positioned and necessarily opens *upward* (`.role-selector`
  // sits flush against the bottom of the viewport, directly below the
  // composer, with no room to open downward -- confirmed live). Left open,
  // it visually and functionally overlaps the composer's textarea/Send
  // button above it and intercepts pointer events there, which is exactly
  // what produced the reported "Send remains disabled" defect: the click
  // meant for the composer never reached it, so `prompt` never received
  // the typed text. This ref backs a document-level outside-click handler
  // (below) that closes the listbox the moment the user interacts outside
  // it -- the standard, minimal fix for a popover that cannot itself be
  // repositioned out of the composer's way.
  const roleSelectorRef = useRef<HTMLDivElement>(null);
  const [selectedChatId, setSelectedChatId] = useState<string>(() => readSessionValue(uiSessionKeys.selectedChatId));
  const [messages, setMessages] = useState<Message[]>([]);
  const [prompt, setPrompt] = useState('');
  const [isSending, setIsSending] = useState(false);
  // Transient composer error: message and chat scope are one atomic value
  // (Chat-scoped Run Error Notifications ADR SS8.3). chatId null = global.
  const [transientError, setTransientError] = useState<TransientError>(EMPTY_TRANSIENT_ERROR);
  const reportTransientError = (message: string, chatId?: string | null) =>
    setTransientError(makeTransientError(message, chatId));
  const clearTransientError = () => setTransientError(EMPTY_TRANSIENT_ERROR);
  // Latest terminal Run failure per Chat, observed by this page only
  // (ADR SS6/SS7). In-memory; never persisted.
  const [runErrorsByChatId, setRunErrorsByChatId] = useState<RunErrorsByChatId>({});
  const [runErrorOverlayOpen, setRunErrorOverlayOpen] = useState(false);
  const runErrorDetailsButtonRef = useRef<HTMLButtonElement>(null);
  const visibleRunErrorNotice = visibleRunError(runErrorsByChatId, selectedChatId);
  const closeRunErrorOverlay = () => {
    setRunErrorOverlayOpen(false);
    window.requestAnimationFrame(() => runErrorDetailsButtonRef.current?.focus());
  };
  useEffect(() => {
    // The overlay belongs to the selected Chat's notice only.
    setRunErrorOverlayOpen(false);
  }, [selectedChatId]);
  const noteTerminalRunFailure = (run: ChatRunStatus) =>
    setRunErrorsByChatId((current) => recordRunFailure(current, run));
  // First-Run Guidance Foundation Phase 1 (ADR SS7): transient, render-only
  // live status for the one in-flight Chat Run. Owned exclusively by
  // sendPrompt()/waitForChatRun(); never persisted, never written into any
  // Message. Cleared unconditionally in sendPrompt()'s finally block, so
  // every exit path (completed, failed, timeout, thrown error) resolves it.
  const [activeChatRun, setActiveChatRun] = useState<ActiveChatRunStatus | undefined>(undefined);
  // PEO Enforcement Foundation ADR Amendment 1 (docs/decisions/
  // peo-enforcement-foundation-adr.md SS1d/SS5.26a): the approval boundary
  // a Chat Run is currently paused at. Set from durable state -- either
  // observed live by waitForChatRun(), or re-derived on chat open/reload
  // from the durable Pending Operations model correlated to the exact Chat
  // Run (resolveWaitingApprovalForChat) -- never from an in-memory EventBus
  // event (SS5.26a requirement 7). Drives the
  // non-ephemeral "paused, awaiting your decision" banner and its path to
  // the canonical Pending Operations surface, independent of the transient
  // streaming placeholder. Cleared when the run leaves
  // waiting_for_human_approval (resume or terminal) and in sendPrompt()'s
  // finally block.
  const [pausedApprovalRun, setPausedApprovalRun] = useState<{ runId: string; chatId: string } | undefined>(undefined);
  // Browser Verification FAIL (reconstructed pause + Reject/Approve on the
  // reload path): the Chat Run to keep OBSERVING after a reconstructed
  // approval pause, independent of whether an undecided approval boundary
  // still exists. `pausedApprovalRun` is approval-decision state (drives the
  // "awaiting your decision" banner) and is legitimately cleared the moment
  // the operator decides / the boundary resolves. But the *same* Chat Run
  // then continues `waiting_for_human_approval -> running -> completed`, and
  // on the reload path there is no live waitForChatRun() to watch it. This
  // Run-scoped observer survives the PEO becoming terminal so the reload
  // poll below keeps polling GET /api/chat/runs/{sameRunId} until the Run
  // reaches a durable terminal state and its durable continuation messages
  // are hydrated. Same run_id -- never a synthetic second Chat Run. Cleared
  // by the reload poll once terminal + hydrated, on a Chat switch, and in
  // sendPrompt()'s finally.
  const [reloadRunObserver, setReloadRunObserver] = useState<{ runId: string; chatId: string } | undefined>(undefined);
  // Implementation Review "new blocker" (reload/reconnect transient
  // failure): the outcome of the most recent resolveWaitingApprovalForChat()
  // for the visible Chat. `resolved` (either a waiting boundary or an
  // authoritative no-boundary) is terminal -- no retry. `error` is a
  // transient failure; a bounded retry effect reschedules another resolve
  // at the polling cadence until it resolves or the attempt cap is hit, so
  // a freshly reloaded tab recovers the persistent banner without the
  // operator having to act.
  const [waitingApprovalResolve, setWaitingApprovalResolve] = useState<
    { phase: 'idle' } | { phase: 'resolved'; chatId: string } | { phase: 'error'; chatId: string; attempt: number }
  >({ phase: 'idle' });
  // Chat Run Cancellation Foundation Phase 1: true only for the brief
  // window between clicking Stop and that request settling -- disables
  // the Stop button so a second click cannot fire a duplicate cancel
  // request for the same run. Reset unconditionally in sendPrompt()'s
  // finally block alongside activeChatRun itself.
  const [isCancellingChatRun, setIsCancellingChatRun] = useState(false);
  // Drives the elapsed-time display independently of the 1500ms poll
  // cadence -- a render-only clock tick, never a network request. Only
  // ticks while a run is active; the effect below tears the interval down
  // the instant activeChatRun clears, so it can never update state after
  // this component unmounts or after the status is resolved.
  const [elapsedClockMs, setElapsedClockMs] = useState(() => Date.now());
  const [isLoadingMessages, setIsLoadingMessages] = useState(false);
  const [logs, setLogs] = useState<string[]>([]);
  // Live System panel (docs/decisions/runtime-sessions-concurrency-and-
  // live-system-panel-foundation-phase1-adr.md SS11): current-value-only,
  // no history is kept client-side -- each poll simply replaces this.
  const [liveSystemMetrics, setLiveSystemMetrics] = useState<LiveSystemMetrics | null>(null);
  const [liveSystemMetricsError, setLiveSystemMetricsError] = useState('');
  // Runtime Sessions Concurrency and Live System Panel Foundation Phase 1
  // ADR SS8: the Processes button's overlay. Sourced from the existing
  // instance-wide GET /api/terminal/sessions (no new list endpoint) --
  // mirrors the isPendingOperationsOverlayOpen/pendingOperations state
  // shape above, one overlay-scoped list, not a persisted registry.
  const [isRuntimeSessionsOverlayOpen, setIsRuntimeSessionsOverlayOpen] = useState(false);
  const [runtimeSessionsOverlayList, setRuntimeSessionsOverlayList] = useState<RuntimeSessionSummary[]>([]);
  const [isRuntimeSessionsOverlayLoading, setIsRuntimeSessionsOverlayLoading] = useState(false);
  const [runtimeSessionsOverlayError, setRuntimeSessionsOverlayError] = useState('');
  const [terminatingRuntimeSessionId, setTerminatingRuntimeSessionId] = useState('');
  // Implementation Review correction (Must Fix 1): the same generation-
  // token discipline promptEditorRequestTokenRef/closePromptEditor()
  // already use above -- bumped by every refreshRuntimeSessionsOverlay()
  // call, by a successful terminateRuntimeSessionFromOverlay() (so a
  // Refresh GET already in flight when Terminate completes can never
  // reinsert the just-terminated session), and by closing the overlay (so
  // a request from an obsolete overlay lifecycle can never mutate a later
  // one). Every state mutation derived from an async response checks this
  // ref before applying, exactly like promptEditorRequestTokenRef's own
  // call sites do.
  const runtimeSessionsOverlayRequestTokenRef = useRef(0);
  const [savingArtifactId, setSavingArtifactId] = useState('');
  const [savedArtifactIds, setSavedArtifactIds] = useState<Set<string>>(() => new Set());
  const [filenameConflict, setFilenameConflict] = useState<FilenameConflictState | null>(null);
  const [isSavingFilenameConflict, setIsSavingFilenameConflict] = useState(false);
  const [newProjectName, setNewProjectName] = useState('');
  const [newProjectPath, setNewProjectPath] = useState('');
  const [newProjectError, setNewProjectError] = useState('');
  const [isCreateProjectOpen, setIsCreateProjectOpen] = useState(false);
  const [isRenamingProject, setIsRenamingProject] = useState(false);
  const [renameProjectValue, setRenameProjectValue] = useState('');
  const [renameProjectError, setRenameProjectError] = useState('');
  const [pendingProjectRemoval, setPendingProjectRemoval] = useState<Project | undefined>();
  const [isRemovingProject, setIsRemovingProject] = useState(false);
  const [removeProjectError, setRemoveProjectError] = useState('');
  const [pendingAttachments, setPendingAttachments] = useState<PendingAttachment[]>([]);
  // Artifact Inputs Foundation Phase 1 (Codex): transient composer state
  // only -- never persisted, never a new domain entity (see
  // docs/decisions/artifact-inputs-foundation-phase1-codex-adr.md §15).
  const [pendingArtifactInputs, setPendingArtifactInputs] = useState<ArtifactReference[]>([]);
  const [artifactInputWarning, setArtifactInputWarning] = useState('');
  const [isDragActive, setIsDragActive] = useState(false);
  const [workspaceMemoryDocuments, setWorkspaceMemoryDocuments] = useState<WorkspaceMemoryDocument[]>([]);
  const [isUploadingWorkspaceMemory, setIsUploadingWorkspaceMemory] = useState(false);
  const [workspaceMemoryError, setWorkspaceMemoryError] = useState('');
  const [isMemoryPanelOpen, setIsMemoryPanelOpen] = useState(false);
  const [deletingMemoryDocumentId, setDeletingMemoryDocumentId] = useState('');
  const [workspaceSnapshot, setWorkspaceSnapshot] = useState<WorkspaceSnapshot | null>(null);
  const [isSnapshotPanelOpen, setIsSnapshotPanelOpen] = useState(false);
  const [isSnapshotLoading, setIsSnapshotLoading] = useState(false);
  const [workspaceSnapshotError, setWorkspaceSnapshotError] = useState('');
  // Workspace Activity Timeline UI Foundation Phase 1: infrastructure
  // only in this slice -- no button, overlay, or rendering yet (see the
  // UI ADR). isActivityPanelOpen is declared now so it exists alongside
  // its sibling state, even though nothing sets it to true yet.
  const [isActivityPanelOpen, setIsActivityPanelOpen] = useState(false);
  const [workspaceActivity, setWorkspaceActivity] = useState<WorkspaceActivityTimelineResponse | null>(null);
  const [isActivityLoading, setIsActivityLoading] = useState(false);
  const [activityError, setActivityError] = useState('');
  // Workspace Overview and Work Result Projection Foundation (docs/decisions/
  // workspace-overview-work-result-projection-foundation-adr.md): a
  // read-only synthesis overlay, distinct from Snapshot/Work
  // History/Tools/Artifacts. Reuses workspaceSnapshot/workspaceArtifacts
  // (fetchWorkspaceSnapshot()/loadWorkspaceArtifacts() below) directly
  // rather than duplicating that state -- only the two sources no existing
  // overlay reads yet (Chat Run History, Agent Interaction Session +
  // Decision History) get their own state here.
  const [isWorkspaceOverviewOpen, setIsWorkspaceOverviewOpen] = useState(false);
  // Project Workflow Product Model Clarification (docs/decisions/
  // project-workflow-product-model-clarification-adr.md SS5.7): opened only
  // by explicit user action (clicking Architecture Plan or Project Plan in
  // the composer toolbar) -- never automatically. projectViewFocusSection
  // is which of the two named sections the opening click asked for, purely
  // to scroll it into view; it does not gate which fields are editable.
  const [isProjectViewOpen, setIsProjectViewOpen] = useState(false);
  const [projectViewFocusSection, setProjectViewFocusSection] = useState<'architecture' | 'plan' | null>(null);
  // Project Workflow Product Model Clarification Revision 3 (docs/decisions/
  // project-workflow-product-model-clarification-adr.md §5.5): the Prompt
  // editor's own working buffer -- the only non-committed state that ever
  // exists for the saved Prompt, and only while the editor is open. It is
  // never initialized from, and never written into, the Chat composer's own
  // `prompt` state (declared separately, unchanged).
  const [isPromptEditorOpen, setIsPromptEditorOpen] = useState(false);
  const [promptEditorText, setPromptEditorText] = useState('');
  const [isPromptEditorLoading, setIsPromptEditorLoading] = useState(false);
  const [isPromptEditorSaving, setIsPromptEditorSaving] = useState(false);
  const [promptEditorError, setPromptEditorError] = useState('');
  // Role-Aware Prompt Builder -- Product Capability Foundation Phase 1/2
  // (docs/decisions/role-aware-prompt-builder-product-capability-
  // foundation-phase2-adr.md): Generate Prompt additions to the existing
  // Prompt editor. Role-backed generation only (Phase 1 SS5.4) --
  // promptGeneratorRoles is the platform-wide role list (Phase 2 SS5.6),
  // the same list for every Project/Workspace; empty means no platform
  // roles are installed, not an error (SS5.10).
  const [promptGeneratorRoles, setPromptGeneratorRoles] = useState<string[]>([]);
  const [promptGeneratorTargetRole, setPromptGeneratorTargetRole] = useState('');
  const [promptGeneratorIntent, setPromptGeneratorIntent] = useState('');
  const [isGeneratingPrompt, setIsGeneratingPrompt] = useState(false);
  const [promptGeneratorError, setPromptGeneratorError] = useState('');
  // SS5.8: Generate Prompt must not silently overwrite unsaved working-buffer
  // text -- reuses Revision 3's own Alternative O2 rejection reasoning
  // (Cancel/Save are the only ways unsaved text is ever discarded). This
  // flag gates the explicit confirmation step, mounted like
  // pendingArtifactDelete below.
  const [pendingPromptGeneratorOverwrite, setPendingPromptGeneratorOverwrite] = useState(false);
  // Settings -- Platform Roles Management Phase 3 (docs/decisions/
  // role-aware-prompt-builder-product-capability-foundation-phase3-adr.md
  // SS5.1/SS5.2): first real Settings content, "Roles" section -- a
  // plain, modal-style overlay (useState(false), matching
  // isProjectViewOpen/isPromptEditorOpen, not the session-persisted
  // isAgentsOpen/isDebugMode toggles). List + view + import + (new in
  // Phase 3) delete an Added role. Still no manual edit of contract text
  // (SS6 Non-Goals, unchanged from Phase 2).
  const [isSettingsOpen, setIsSettingsOpen] = useState(false);
  const [settingsRoles, setSettingsRoles] = useState<PlatformRoleSummary[]>([]);
  const [isSettingsRolesLoading, setIsSettingsRolesLoading] = useState(false);
  const [settingsRolesError, setSettingsRolesError] = useState('');
  const [settingsSelectedRoleId, setSettingsSelectedRoleId] = useState('');
  const [settingsSelectedRoleDetail, setSettingsSelectedRoleDetail] = useState<PlatformRoleDetail | null>(null);
  const [isSettingsRoleDetailLoading, setIsSettingsRoleDetailLoading] = useState(false);
  const [settingsRoleDetailError, setSettingsRoleDetailError] = useState('');
  const [isImportingSettingsRole, setIsImportingSettingsRole] = useState(false);
  const [settingsImportError, setSettingsImportError] = useState('');
  // Phase 3 ADR SS5.2/SS5.4/SS5.5: pendingDeletePlatformRole holds the
  // role a Delete click targeted, null when no confirm dialog is open --
  // same "pending X" shape DeleteMilestoneConfirmModal/
  // ArtifactDeleteConfirmModal's own state already uses elsewhere in this
  // file.
  const [pendingDeletePlatformRole, setPendingDeletePlatformRole] = useState<PlatformRoleSummary | null>(null);
  const [isDeletingPlatformRole, setIsDeletingPlatformRole] = useState(false);
  const [deletePlatformRoleError, setDeletePlatformRoleError] = useState('');
  const [isWorkspaceOverviewLoading, setIsWorkspaceOverviewLoading] = useState(false);
  const [workspaceOverviewError, setWorkspaceOverviewError] = useState('');
  // User-invoked Orchestrator Foundation Phase 1 (docs/decisions/
  // user-invoked-orchestrator-foundation-phase1-adr.md SS4.4): separate
  // from every other piece of state above -- never fetched as a side
  // effect of opening or refreshing this overlay, only by its own
  // explicit trigger (requestOrchestratorRecommendation() below).
  const [isOrchestratorRecommendationLoading, setIsOrchestratorRecommendationLoading] = useState(false);
  const [orchestratorRecommendationError, setOrchestratorRecommendationError] = useState('');
  const [orchestratorRecommendationText, setOrchestratorRecommendationText] = useState<string | null>(null);
  const [orchestratorRecommendationAgentId, setOrchestratorRecommendationAgentId] = useState<string | null>(null);
  const [workspaceOverviewChatRuns, setWorkspaceOverviewChatRuns] = useState<ChatRunHistoryRecord[]>([]);
  const [workspaceOverviewAgentInteractionSessions, setWorkspaceOverviewAgentInteractionSessions] = useState<
    AgentInteractionSessionHistoryRecord[]
  >([]);
  const [workspaceOverviewDecisions, setWorkspaceOverviewDecisions] = useState<AgentInteractionDecisionHistoryRecord[]>(
    [],
  );
  // Review fix (Workspace Overview Phase 1): tracks which session_ids
  // actually had a decisions fetch attempted -- separate from
  // workspaceOverviewDecisions itself, so a session whose fetch succeeded
  // with an empty [] (a confirmed decisionCount of 0) is never
  // indistinguishable from a session outside workspaceOverviewDecisionsSessionLimit
  // that was never fetched at all (decisionCount stays null for that one).
  const [workspaceOverviewDecisionsFetchedSessionIds, setWorkspaceOverviewDecisionsFetchedSessionIds] = useState<
    string[]
  >([]);
  // Workspace Update Proposal Decision History Frontend Phase 2: a second,
  // independent Decisions source alongside workspaceOverviewDecisions above
  // -- combined only at render time via combineWorkspaceOverviewDecisions(),
  // never merged into one fetch or one backend model.
  const [workspaceOverviewProposalDecisions, setWorkspaceOverviewProposalDecisions] = useState<
    WorkspaceUpdateProposalDecisionRecord[]
  >([]);
  const [workspaceOverviewTimeline, setWorkspaceOverviewTimeline] = useState<WorkspaceActivityTimelineResponse | null>(
    null,
  );
  // Workspace Artifacts Management Foundation Phase 2: the complete,
  // unbounded Artifact inventory for the selected Workspace, plus its own
  // narrow delete flow. Mirrors the Activity state shape; a plain
  // useState set, not a store/reducer/context (ADR SS8).
  const [isArtifactsPanelOpen, setIsArtifactsPanelOpen] = useState(false);
  const [workspaceArtifacts, setWorkspaceArtifacts] = useState<ArtifactListResponse | null>(null);
  const [isArtifactsLoading, setIsArtifactsLoading] = useState(false);
  const [artifactsError, setArtifactsError] = useState('');
  const [deletingArtifactId, setDeletingArtifactId] = useState('');
  const [pendingArtifactDelete, setPendingArtifactDelete] = useState<ArtifactMetadata | undefined>(undefined);
  // Milestone Activity Linkage Foundation Phase 1: the Project/Workspace-
  // owned link list (ADR Option B) -- keyed by artifact_id, derived only
  // from the current server-confirmed bulk response, loaded independently
  // of whether the Artifacts Overlay has ever been opened. Deliberately a
  // separate map, never merged into workspaceArtifacts/ArtifactMetadata.
  const [artifactMilestoneLinks, setArtifactMilestoneLinks] = useState<Record<string, ArtifactMilestoneLink>>({});
  const [isArtifactMilestoneLinksLoading, setIsArtifactMilestoneLinksLoading] = useState(false);
  const [artifactMilestoneLinksError, setArtifactMilestoneLinksError] = useState('');
  // Single shared mutation slot, mirroring deletingArtifactId's one-at-a-
  // time shape: only one link/change/unlink can be in flight at a time,
  // and every card's link controls are disabled while it is -- the same
  // "any in flight disables every row" rule ArtifactsOverlay's own Delete
  // buttons already use.
  const [mutatingLinkArtifactId, setMutatingLinkArtifactId] = useState('');
  const [linkMutationError, setLinkMutationError] = useState('');
  // Selector state: which Artifact is being linked/changed and the
  // in-progress Milestone choice. undefined means the selector is closed.
  // Temporary overlay-interaction state -- deliberately not part of the
  // Project/Workspace-owned link map above (ADR SS5/SS10).
  const [milestoneLinkSelector, setMilestoneLinkSelector] = useState<
    { artifactId: string; artifactFilename: string; milestoneId: string } | undefined
  >(undefined);
  // Agent-Proposed Artifact->Milestone Link Foundation Phase 1 (ADR SS11):
  // approve/reject/pending/error state for an artifact_milestone_link
  // proposal card, keyed by the owning assistant message's id -- globally
  // unique, so this can never collide across different messages,
  // Workspaces, or Projects, nor across repeated proposals for the same
  // Milestone from different messages. Absence of a key means the
  // proposal has not yet been acted on. Purely local UI state -- never
  // persisted, mirroring the existing lifecycle_field_update Reject
  // behavior (ADR SS17).
  const [artifactMilestoneProposalStatus, setArtifactMilestoneProposalStatus] = useState<
    Record<string, ArtifactMilestoneProposalStatus>
  >({});
  const [artifactMilestoneProposalError, setArtifactMilestoneProposalError] = useState<Record<string, string>>({});
  // Decision Episode Completion Phase 1 (ADR SS13.3): the actual
  // persisted decision when this proposal's status is 'conflict' -- the
  // response body's own decision, never the caller's locally-intended
  // one, so the card can render an honest "already approved/rejected
  // elsewhere" message instead of a generic one.
  const [artifactMilestoneProposalConflict, setArtifactMilestoneProposalConflict] = useState<
    Record<string, WorkspaceUpdateProposalDecision>
  >({});
  // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
  // Phase 1 (ADR SS7.2): card-local selection among several candidates,
  // keyed by the owning assistant message's id -- mirrors
  // artifactMilestoneProposalStatus above exactly. Render-time validity
  // against the current message.artifacts is the sole correctness rule
  // (ADR SS7.2); clearing this map on Project/Workspace change below is
  // optional housekeeping, not a safety requirement.
  const [artifactMilestoneLinkSelection, setArtifactMilestoneLinkSelection] = useState<Record<string, string>>({});
  // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
  // Phase 1 (ADR SS11.2): the exact Artifact/Milestone identity a durable
  // decision approved for this message, captured the moment the claim's
  // returned record is confirmed to match the submission -- never
  // re-derived from the (possibly since-changed) local selection map.
  // applyArtifactMilestoneLinkMutation()'s "Retry applying" path reads
  // this, never artifactMilestoneLinkSelection, so retry can never be
  // redirected to a different candidate (ADR SS11.2).
  const [artifactMilestoneApprovedTarget, setArtifactMilestoneApprovedTarget] = useState<
    Record<string, { artifactId: string; milestoneId: string }>
  >({});
  // Milestone Status Update Proposal Foundation Phase 1: approve/reject/
  // pending/error state for a milestone_status_update proposal card,
  // keyed by the owning assistant message's id -- mirrors
  // artifactMilestoneProposalStatus/Error above exactly, kept as its own
  // separate record rather than a shared/generic one (ADR SS4, SS8: a
  // narrow sibling, not a generalized proposal framework).
  const [milestoneStatusUpdateProposalStatus, setMilestoneStatusUpdateProposalStatus] = useState<
    Record<string, MilestoneStatusUpdateProposalStatus>
  >({});
  const [milestoneStatusUpdateProposalError, setMilestoneStatusUpdateProposalError] = useState<Record<string, string>>(
    {},
  );
  // Decision Episode Completion Phase 1 (ADR SS13.3): mirrors
  // artifactMilestoneProposalConflict above exactly.
  const [milestoneStatusUpdateProposalConflict, setMilestoneStatusUpdateProposalConflict] = useState<
    Record<string, WorkspaceUpdateProposalDecision>
  >({});
  // CraftCore MVP Demo Experience Phase 1: approve/reject/pending/error
  // state for a lifecycle_field_update proposal card, keyed by the owning
  // assistant message's id -- mirrors artifactMilestoneProposalStatus/Error
  // and milestoneStatusUpdateProposalStatus/Error above exactly. Closes the
  // one gap where this proposal type had no local confirmation state at
  // all, unlike its two siblings.
  const [lifecycleProposalStatus, setLifecycleProposalStatus] = useState<
    Record<string, LifecycleFieldUpdateProposalStatus>
  >({});
  const [lifecycleProposalError, setLifecycleProposalError] = useState<Record<string, string>>({});
  // Decision Episode Completion Phase 1 (ADR SS13.3): mirrors
  // artifactMilestoneProposalConflict above exactly.
  const [lifecycleProposalConflict, setLifecycleProposalConflict] = useState<
    Record<string, WorkspaceUpdateProposalDecision>
  >({});
  // CraftCore MVP Demo Experience Phase 1: transient, non-persisted "which
  // Workspace-owned surface just changed" signal, cleared automatically a
  // few seconds after being set. Purely a UI affordance -- no new domain
  // concept, no new API, derived only from data the three proposal
  // approval paths already have (targetField / milestone id).
  const [workspaceUpdateHighlight, setWorkspaceUpdateHighlight] = useState<
    { kind: 'lifecycle' } | { kind: 'milestone'; milestoneId: string } | null
  >(null);
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [isToolsOverlayOpen, setIsToolsOverlayOpen] = useState(false);
  const [isToolsLoading, setIsToolsLoading] = useState(false);
  const [toolsError, setToolsError] = useState('');
  const [gitToolResult, setGitToolResult] = useState<ToolExecutionResult | null>(null);
  const [gitToolRunError, setGitToolRunError] = useState('');
  const [runningGitToolAction, setRunningGitToolAction] = useState<GitToolAction | ''>('');
  const [dockerToolResult, setDockerToolResult] = useState<ToolExecutionResult | null>(null);
  const [dockerToolRunError, setDockerToolRunError] = useState('');
  const [runningDockerToolAction, setRunningDockerToolAction] = useState<DockerToolAction | ''>('');
  const [postgresToolResult, setPostgresToolResult] = useState<ToolExecutionResult | null>(null);
  const [postgresToolRunError, setPostgresToolRunError] = useState('');
  const [runningPostgresToolAction, setRunningPostgresToolAction] = useState<PostgresToolAction | ''>('');
  const [wordpressToolResult, setWordPressToolResult] = useState<ToolExecutionResult | null>(null);
  const [wordpressReadiness, setWordPressReadiness] = useState<WordPressReadinessResult | null>(null);
  const [wordpressToolRunError, setWordPressToolRunError] = useState('');
  const [runningWordPressToolAction, setRunningWordPressToolAction] = useState<WordPressToolAction | ''>('');
  const [isCheckingWordPress, setIsCheckingWordPress] = useState(false);
  const [telegramBotResult, setTelegramBotResult] = useState<ToolExecutionResult | null>(null);
  const [telegramBotReadiness, setTelegramBotReadiness] = useState<TelegramBotReadinessResult | null>(null);
  const [telegramBotRunError, setTelegramBotRunError] = useState('');
  const [runningTelegramBotAction, setRunningTelegramBotAction] = useState<TelegramBotToolAction | ''>('');
  const [isCheckingTelegramBot, setIsCheckingTelegramBot] = useState(false);
  // Telegram MTProto Tool Execution Phase 1 ADR SS5.12 (Revision 1, closes
  // Finding 3): phone/code/password exist only in this component-level,
  // in-memory state -- never localStorage/sessionStorage, never
  // Diagnostics, cleared right after each step is submitted regardless of
  // outcome (see submit*/cancel handlers below).
  const [telegramMtprotoStatus, setTelegramMtprotoStatus] = useState<TelegramMtprotoStatusResult | null>(null);
  const [telegramMtprotoError, setTelegramMtprotoError] = useState('');
  const [isTelegramMtprotoBusy, setIsTelegramMtprotoBusy] = useState(false);
  const [telegramMtprotoPhone, setTelegramMtprotoPhone] = useState('');
  const [telegramMtprotoCode, setTelegramMtprotoCode] = useState('');
  const [telegramMtprotoPassword, setTelegramMtprotoPassword] = useState('');
  // Agent Tool Invocation Foundation (docs/decisions/
  // agent-tool-invocation-foundation-adr.md SS5.8): the Pending External
  // Operations overlay -- Workspace-scoped, independent of which chat is
  // currently open, mirroring the Tools overlay's own state shape above.
  const [isPendingOperationsOverlayOpen, setIsPendingOperationsOverlayOpen] = useState(false);
  // Chat Console (docs/decisions/chat-console-unified-governed-execution-
  // adr.md SS4, SS21): purely a UI-only view flag. The overlay is a read-only
  // observer of the Chat's Run -- opening/closing it never touches the Run,
  // the Chat state, or any provider process.
  const [isChatConsoleOpen, setIsChatConsoleOpen] = useState(false);
  const [pendingOperations, setPendingOperations] = useState<PendingExternalOperationRecord[]>([]);
  const [isPendingOperationsLoading, setIsPendingOperationsLoading] = useState(false);
  const [pendingOperationsError, setPendingOperationsError] = useState('');
  const [decidingPendingOperationId, setDecidingPendingOperationId] = useState('');
  // Project Files: the overlay owns its listing/delete state; the App only
  // tracks whether it is open (closed on every Project/Workspace switch).
  const [isProjectFilesOverlayOpen, setIsProjectFilesOverlayOpen] = useState(false);
  // PEO Enforcement Foundation ADR Amendment 1 (SS5.26a): supersedes an
  // in-flight resolveWaitingApprovalForChat() request after a Chat /
  // Workspace / Project switch, so a late Pending Operations / Chat Run
  // response for a previous Chat can never populate the new Chat's
  // paused-approval banner.
  const waitingApprovalResolveTokenRef = useRef(0);
  // Implementation Review blocker 2: a monotonically increasing "active-UI
  // scope generation". `selectedChatScopeRef` is only updated in a
  // post-render effect, so there is a React tick between setSelectedChatId(B)
  // and that ref reflecting B during which an async response for A could
  // still pass a `chatId === A` check. This ref is bumped SYNCHRONOUSLY at
  // every deliberate selection transition, BEFORE that transition's
  // selection setters run: selectChat / startNewChat (via
  // resetRunDeviceSelection); selectProject / selectWorkspace /
  // createProject; a loadProjects() reconciliation that actually moves the
  // effective Project/Workspace scope (or clears it) -- this also covers
  // removeProject(), whose only path to a scope change is through
  // loadProjects(); and the create/delete/clear paths below. So an async
  // task that captured the generation at start can detect "the operator
  // has begun navigating away" with no dependence on an effect having run.
  // Applied together with the chat/project/workspace equality check, never
  // instead of it.
  //
  // Closing Browser Verification FAIL (F5 reload recovery): it is
  // deliberately NOT bumped from `invalidateDeviceScopeAuthority()` (that
  // helper only does Device-authority reset work) or the
  // `[selectedProject?.id, selectedWorkspace?.id]` defense-in-depth effect.
  // Those run on the initial projects-load resolve (`undefined -> id`)
  // during a normal reload -- WITHOUT any real navigation -- and bumping
  // there superseded the first resolveWaitingApprovalForChat() (it had
  // captured the pre-bump value), so the paused banner never reconstructed
  // after F5. `loadProjects()` now bumps ONLY when reconciliation actually
  // moves the scope (stale/deleted/invalid persisted ids, emptied list);
  // a same-scope reload leaves the generation stable. Genuine scope
  // switches also re-fire the `[selectedChatId, selectedProjectId,
  // selectedWorkspaceId, isSending]` resolver effect (a new token
  // supersedes any stale resolve), so protection is unchanged.
  const uiScopeGenerationRef = useRef(0);
  const invalidateUiScope = () => {
    uiScopeGenerationRef.current += 1;
  };

  // Slice 3 (S-7 §5.7.4.3): the private managed-machine state domains are
  // owned by the private wrapper and arrive through the composition prop.
  // The consts below preserve every existing read site (public entry: the
  // empty/zero defaults, so the shared UI renders exactly like an edition
  // without private capabilities); the delegates preserve every existing
  // call site -- in particular the canonical selection transitions still
  // invoke the SYNCHRONOUS private invalidation BEFORE queueing any
  // Project/Workspace/Chat scope change.
  const managedMachine = composition?.managedMachine;
  const consoleMode = managedMachine?.consoleMode ?? 'confined';
  const invalidateDeviceScopeAuthority = () => managedMachine?.invalidateScopeAuthority();
  const resetRunDeviceSelection = () => {
    // Shared Chat/Run/PEO authority must expire synchronously even without
    // private composition, before the transition queues its selection.
    invalidateUiScope();
    managedMachine?.resetRunSelection();
  };

  const [editingChatId, setEditingChatId] = useState<string>('');
  const [editingChatTitle, setEditingChatTitle] = useState('');
  const [openChatMenuId, setOpenChatMenuId] = useState<string>('');
  const [chatSearchQuery, setChatSearchQuery] = useState('');
  const [isDebugMode, setIsDebugMode] = useState(() => readSessionFlag(uiSessionKeys.debugMode));
  const [isDebugPanelOpen, setIsDebugPanelOpen] = useState(false);
  const [isDiagnosticsTimelineOpen, setIsDiagnosticsTimelineOpen] = useState(false);
  const [diagnosticsTimelineEvents, setDiagnosticsTimelineEvents] = useState<BackendDiagnosticsEvent[]>([]);
  const [isDiagnosticsTimelineLoading, setIsDiagnosticsTimelineLoading] = useState(false);
  const [diagnosticsTimelineError, setDiagnosticsTimelineError] = useState('');
  const [diagnosticsTimelineFilter, setDiagnosticsTimelineFilter] = useState<DiagnosticsTimelineFilter>('all');
  const [debugLogs, setDebugLogs] = useState<DiagnosticsEvent[]>(() => Diagnostics.getEvents());
  const [hasLoadedChats, setHasLoadedChats] = useState(false);
  const [isAgentsOpen, setIsAgentsOpen] = useState(() => readSessionFlag(uiSessionKeys.agentsOpen));
  // Agent Health Durable History Foundation Phase 1 (docs/decisions/
  // agent-health-durable-history-foundation-phase1-adr.md section 4.1/4.7):
  // null means no durable Chat Run history source is currently available
  // for Agent Health (no Workspace selected, still loading, or the fetch
  // failed) -- never a confirmed zero. Cleared synchronously on every
  // Workspace change so a delayed response can never be shown against the
  // wrong Workspace.
  const [agentHealthChatRunHistory, setAgentHealthChatRunHistory] = useState<ChatRunHistoryRecord[] | null>(null);
  const [agentHealthChatRunHistoryError, setAgentHealthChatRunHistoryError] = useState('');
  const [chatPendingDelete, setChatPendingDelete] = useState<ChatSummary | undefined>();
  const [lifecycleForm, setLifecycleForm] = useState<LifecycleFormState>(emptyLifecycleForm);
  const [milestoneForm, setMilestoneForm] = useState<MilestoneFormState>(emptyMilestoneForm);
  const [milestoneForms, setMilestoneForms] = useState<Record<string, MilestoneFormState>>({});
  // Project Workflow Product Model Clarification (docs/decisions/
  // project-workflow-product-model-clarification-adr.md SS5.7), Implementation
  // Review Finding 1: which lifecycleForm scalar fields / milestoneForms
  // entries currently hold a local edit not yet confirmed saved. Plain refs,
  // not state -- marking a field dirty must never itself trigger a render
  // (the field's own onChange already does via setLifecycleForm/
  // setMilestoneForms); these are read synchronously, by the resync effect
  // below and by applyLifecycleProposalMutation, at the moment an unrelated
  // mutation changes selectedProject.lifecycle's reference, so that
  // server-confirmed state never silently clobbers an in-progress draft.
  const lifecycleFormDirtyFieldsRef = useRef<Set<keyof LifecycleFormState>>(new Set());
  const milestoneFormsDirtyIdsRef = useRef<Set<string>>(new Set());
  // Distinguishes "the selected Project itself changed" from "the same
  // Project's lifecycle object was replaced by an unrelated mutation" inside
  // the single resync effect below, which depends on both.
  const previousSelectedProjectIdRef = useRef<string | undefined>(undefined);
  // Project Workflow Product Model Clarification Revision 3 (ADR §5.5): if
  // the selected Workspace changes while the Prompt editor is open, the
  // editor must close and discard its working buffer exactly as Cancel does
  // -- it must never silently continue editing a buffer initialized from a
  // now-different Workspace's saved value.
  const previousPromptEditorWorkspaceIdRef = useRef<string | undefined>(undefined);
  // Implementation Review Finding 1 (Project Workflow Product Model
  // Clarification Revision 3): the same "never replay under a different
  // scope" request-generation token pattern already used by
  // artifactMilestoneLinkMutationRequestTokenRef below, applied to the
  // Prompt editor's own GET/PUT calls. Bumped by every openPromptEditor()/
  // savePromptEditor() call (each async attempt gets its own generation)
  // and by closePromptEditor() (invalidates whatever was in flight for the
  // session being closed) -- a stale response whose captured token no
  // longer matches this ref's current value must never be applied.
  const promptEditorRequestTokenRef = useRef(0);
  // Same stale-response discard discipline as promptEditorRequestTokenRef
  // above, applied to Settings' own role-detail fetch (selectSettingsRole()
  // below): clicking a second role in the list before the first role's
  // detail response arrives must never let that first, now-stale response
  // overwrite the detail view for the role actually selected now.
  const settingsRoleRequestTokenRef = useRef(0);
  // Role-Aware Prompt Builder Phase 1: the last value known to match the
  // backend-saved Prompt (set on load and on successful Save) -- compared
  // against promptEditorText to decide whether Generate Prompt would
  // overwrite genuinely unsaved text (SS5.8). Not itself rendered.
  const promptEditorSavedTextRef = useRef('');
  // Milestone Creation Confirmation Flow: "+ Add Milestone" opens this modal
  // instead of persisting immediately -- milestoneForm above is reused as the
  // modal's own field state, matching how the private TargetServerModal
  // reuses its own targetForm.
  const [isMilestoneCreateModalOpen, setIsMilestoneCreateModalOpen] = useState(false);
  const [isCreatingMilestone, setIsCreatingMilestone] = useState(false);
  const [milestoneCreateError, setMilestoneCreateError] = useState('');
  const [pendingMilestoneDelete, setPendingMilestoneDelete] = useState<ProjectMilestone | undefined>();
  const [isDeletingMilestone, setIsDeletingMilestone] = useState(false);
  const [milestoneDeleteError, setMilestoneDeleteError] = useState('');
  // Chat and Runtime are two equal Workspace surfaces (Runtime as a
  // first-class Workspace view, replacing the old Developer Panel concept).
  // activeWorkspaceView is the single source of truth for which surface the
  // center shows; isWorkspaceFullscreen is a single, orthogonal fullscreen
  // flag shared by both surfaces (Chat's own former "Full screen"/"Exit
  // focus" and Runtime's Expand/Collapse both read and write this same
  // flag), not two parallel near-duplicate mechanisms.
  const [activeWorkspaceView, setActiveWorkspaceView] = useState<'chat' | 'runtime'>('chat');
  const [isWorkspaceFullscreen, setIsWorkspaceFullscreen] = useState(false);
  const [terminalStatus, setTerminalStatus] = useState<RuntimeSessionStatus>('idle');
  // Execution Safety State Foundation Phase 1A: restored so a reload of
  // this same tab can be reconciled against the backend (see the
  // reconciliation effects below) -- restoring the id alone never
  // reconnects anything by itself.
  const [terminalSessionId, setTerminalSessionId] = useState(() => readSessionValue(uiSessionKeys.terminalSessionId));
  // Runtime Sessions Concurrency and Live System Panel Foundation Phase 1
  // ADR SS9: the exact project_id/workspace_id terminalSessionId above was
  // created/resumed under -- kept alongside it (set/cleared together) so
  // this tab's own Stop can supply POST .../terminate's now-required
  // ownership identity without relying on "currently selected"
  // project/workspace, which may already differ by the time Stop runs
  // (see uiSessionKeys.terminalSessionProjectId above).
  const [terminalSessionProjectId, setTerminalSessionProjectId] = useState(() =>
    readSessionValue(uiSessionKeys.terminalSessionProjectId),
  );
  const [terminalSessionWorkspaceId, setTerminalSessionWorkspaceId] = useState(() =>
    readSessionValue(uiSessionKeys.terminalSessionWorkspaceId),
  );
  const [terminalErrorMessage, setTerminalErrorMessage] = useState('');
  // Implementation Review correction (5th round): set whenever an
  // authoritative terminate attempt for an abandoned/orphaned backend
  // Runtime session could not be confirmed. Deliberately React state, not
  // only a ref -- this is the one piece of ownership information the user
  // must be able to see and act on (a Retry action), not just an internal
  // invariant. Not persisted to sessionStorage: recovering it without a
  // reload is exactly this fix's job, and reload was never meant to be a
  // supported path for it (see the notice pendingOrphanSession's own
  // recovery text uses instead of "reload the page").
  const [pendingOrphanSession, setPendingOrphanSession] = useState<PendingOrphanRuntimeSession | null>(null);
  const [isRuntimeSafetyNoticeOpen, setIsRuntimeSafetyNoticeOpen] = useState(false);
  const [terminalSafetyWarning, setTerminalSafetyWarning] = useState('');
  const [agentInteractionSessionId, setAgentInteractionSessionId] = useState(() =>
    readSessionValue(uiSessionKeys.agentInteractionSessionId),
  );
  const [agentInteractionStatus, setAgentInteractionStatus] = useState<AgentInteractionStatus>('idle');
  const [agentInteractionPendingRequest, setAgentInteractionPendingRequest] =
    useState<AgentInteractionPendingRequest | null>(null);
  const [agentInteractionErrorMessage, setAgentInteractionErrorMessage] = useState('');
  const [isAgentTaskModalOpen, setIsAgentTaskModalOpen] = useState(false);
  const [agentTaskPrompt, setAgentTaskPrompt] = useState('');
  const [isAgentInteractionActionPending, setIsAgentInteractionActionPending] = useState(false);
  const [dismissedActionMessageIds, setDismissedActionMessageIds] = useState<Set<string>>(() => new Set());
  // Durable Decision Hydration Phase 1 (ADR SS11): independent of any
  // individual proposal's own status map above -- gates Approve/Reject
  // for every proposal card uniformly (ADR SS12/SS24), never reset by
  // touching the per-message status maps themselves.
  const [chatDecisionHydrationStatus, setChatDecisionHydrationStatus] = useState<ChatDecisionHydrationStatus>({
    kind: 'idle',
  });
  // Durable Decision Hydration Phase 1 (ADR SS10, SS11.1): the known-empty
  // new-Chat shortcut's own scope -- when non-null and matching the
  // current selectedProjectId/selectedWorkspaceId/selectedChatId exactly,
  // the scope-reset effect below preserves 'ready' instead of resetting to
  // 'idle'. Set synchronously by createChat()'s own success path only.
  const chatDecisionHydrationReadyScopeRef = useRef<{ projectId: string; workspaceId: string; chatId: string } | null>(
    null,
  );
  const scrollRef = useRef<HTMLDivElement>(null);
  const attachmentInputRef = useRef<HTMLInputElement>(null);
  const restoredChatIdRef = useRef(selectedChatId);
  const terminalSocketRef = useRef<WebSocket | null>(null);
  // Runtime Console lifecycle ownership (Implementation Review correction
  // of the original Stop/Start race fix: the original implementation was
  // rejected for relying on React state, which is not synchronously
  // atomic, and for not scoping Resume or the WebSocket callbacks).
  //
  // The single synchronous source of truth for "which lifecycle operation
  // currently owns THIS Console slot" -- deliberately a ref, not React
  // state: a ref write is visible to the very next synchronous statement
  // (including a second, rapid invocation of the same handler dispatched
  // before React has re-rendered), while terminalStatus only updates on
  // the next commit. terminalStatus remains the UI-facing projection of
  // this same ownership; every place that claims/releases it also calls
  // setTerminalStatus with the matching value in the same synchronous
  // step, so the two never diverge.
  //
  // `generation` is the identity stamped on one particular claim: every
  // asynchronous continuation of Start/Resume/Stop, and every WebSocket
  // callback attached under that claim, captures its own generation at
  // claim time and must recheck terminalLifecycleRef.current.generation
  // against it before mutating any Runtime-visible state.
  //
  // Scope: this owns exactly the one Console UI slot apps/web/src/main.tsx
  // already tracked with a single terminalSessionId/terminalStatus before
  // this fix -- not a new "only one Runtime session in CraftCore" rule.
  // The backend already supports many independent session_id values
  // concurrently (TerminalSessionManager is keyed by session_id, not by a
  // singleton); a future multi-slot Console (Live Runtime Sessions panel)
  // would hold one of these ownership refs per slot, unchanged in shape.
  const terminalLifecycleRef = useRef<TerminalLifecycleOwnership>({ generation: 0, phase: 'idle' });
  // Implementation Review correction (2nd round, Findings 1/2): resolves
  // once whichever claim currently holds terminalLifecycleRef has fully
  // finished ALL of its own async work, including any awaited orphan
  // cleanup -- not merely once it has updated UI state. A Stop that
  // supersedes an in-flight Start with no session_id known yet has
  // nothing of its own to terminate; it instead awaits the *previous*
  // claim's settlement (captured at claim time, see
  // claimTerminalLifecycleStop()) before releasing the slot, so a
  // replacement Start cannot begin while that superseded Start's own
  // cleanup is still unresolved. Every claim function is responsible for
  // eventually resolving the settlement promise it installs here
  // (always via a `finally` block) -- a claim that forgot to would leave
  // any later Stop awaiting it hanging forever.
  const terminalLifecycleSettledRef = useRef<Promise<void>>(Promise.resolve());
  // Implementation Review correction (6th round), Must Fix 2: synchronous
  // in-flight guard for retryPendingOrphanRuntimeSessionCleanup() --
  // checked and set in one statement, no await in between, mirroring
  // exactly how claimTerminalLifecycleStart() makes two rapid Start
  // invocations mutually exclusive. Two rapid clicks on the Retry Cleanup
  // button can therefore never both proceed to independently call
  // terminate for the same orphan session.
  const retryOrphanCleanupInFlightRef = useRef(false);
  const terminalContainerRef = useRef<HTMLDivElement>(null);
  const xtermRef = useRef<Terminal | null>(null);
  const fitAddonRef = useRef<FitAddon | null>(null);
  const terminalFitAnimationFrameRef = useRef<number | null>(null);
  // Browser Console Native Clipboard UX: purely local interaction state for
  // the two-stage Ctrl+C handler -- never a domain concept, never persisted,
  // scoped to the lifetime of the current xterm instance. Refs (not
  // useState) because arming/clearing happens inside a native keydown
  // handler and must never itself trigger a React re-render.
  const terminalCtrlCPendingRef = useRef(false);
  const terminalCtrlCTimeoutRef = useRef<number | null>(null);
  const terminalClipboardNoticeTimeoutRef = useRef<number | null>(null);
  const [terminalClipboardNotice, setTerminalClipboardNotice] = useState('');
  const previousSelectedChatIdRef = useRef(selectedChatId);
  // Workspace Activity Timeline UI Foundation Phase 1: the smallest
  // possible stale-response guard -- a monotonically incrementing token,
  // bumped by every loadWorkspaceActivityTimeline() call and by the
  // Workspace-change cleanup effect below. A response is only applied if
  // its own captured token still matches the ref when it resolves; this
  // is not a general request-management framework, just one counter for
  // this one feature.
  const activityRequestTokenRef = useRef(0);
  const workspaceOverviewRequestTokenRef = useRef(0);
  // Same stale-response guard shape as workspaceOverviewRequestTokenRef
  // above, kept as its own independent counter since the Orchestrator
  // recommendation has its own separate fetch lifecycle (ADR SS4.4).
  const orchestratorRecommendationRequestTokenRef = useRef(0);
  // Live System panel (docs/decisions/runtime-sessions-concurrency-and-
  // live-system-panel-foundation-phase1-adr.md SS11, Implementation
  // Review Must Fix 3): same stale-response guard shape as the refs
  // above -- bumped by every refreshLiveSystemMetrics() call and by the
  // polling effect's own cleanup, so an overlapping or obsolete-lifecycle
  // response (success or error) can never overwrite newer state.
  const liveSystemMetricsRequestTokenRef = useRef(0);
  // Agent Health Durable History Foundation Phase 1 (docs/decisions/
  // agent-health-durable-history-foundation-phase1-adr.md section 4.1/4.7):
  // same stale-response guard shape as the refs above, its own independent
  // counter since this fetch reacts to both the Agents overlay opening and
  // the selected Workspace changing while it is open.
  const agentHealthChatRunHistoryRequestTokenRef = useRef(0);
  // Durable Decision Hydration Phase 1 (ADR SS10, SS13, SS14 rule E).
  // Corrected (independent implementation review, HIGH 1): bumped *only*
  // by the functions that themselves start a hydration-relevant request
  // (loadChatMessages(), createChat(), retryChatDecisionHydration()) and
  // by unmount -- never by the scope-reset effect below. The prior design
  // let that effect bump this same token for a Chat selection it did not
  // itself initiate, racing against (and silently invalidating) the
  // request that same selection had already, synchronously, started one
  // React tick earlier -- the exact "selecting a Chat invalidates its own
  // hydration" defect the review identified. Distinguishing "a newer
  // attempt for this same scope" (this token) from "the scope itself
  // changed with no new attempt" (selectedChatScopeRef below) is what
  // lets both cases be handled correctly without that race.
  const workspaceUpdateProposalHydrationRequestTokenRef = useRef(0);
  // Durable Decision Hydration Phase 1 (independent implementation
  // review, HIGH 1 / MEDIUM 6): always holds the *true current* Project/
  // Workspace/Chat selection, kept in sync by the effect below. Every
  // hydration-relevant async function captures its own scope at the
  // start of its request and, after each await, re-checks it against
  // this ref (never against its own possibly-stale closure) before
  // applying a result or altering selection/ready state.
  const selectedChatScopeRef = useRef({
    projectId: selectedProjectId,
    workspaceId: selectedWorkspaceId,
    chatId: selectedChatId,
  });
  // Durable Decision Hydration Phase 1 (final independent review, third
  // round, HIGH): mirrors artifactMilestoneProposalStatus and is the
  // single authoritative source applyWorkspaceUpdateProposalHydrationPlan()
  // reads -- never the closed-over `artifactMilestoneProposalStatus`
  // variable directly. Corrected (second round HIGH fix was still
  // insufficient) -- this ref is no longer written *inside* a React
  // functional state updater at all. A functional updater passed to
  // setState is only invoked when React actually processes the queued
  // update, which is not guaranteed to happen before the calling code
  // continues executing; an async hydration function reading this ref
  // immediately after a live setState call could still observe the
  // pre-update value if the updater itself was the only place the ref
  // was assigned. applyArtifactMilestoneProposalStatus() below now reads
  // this ref, computes the next map, and assigns it back to this ref
  // *synchronously, at wrapper-invocation time* -- before the React
  // setState call is made at all -- so there is no tick, queue, updater,
  // effect, or await between "the live status changed" and "this ref
  // reflects it." A delayed hydration response can therefore never
  // overwrite a newer live pending or terminal state, no matter how
  // early it reads this ref relative to React's own scheduling.
  const artifactMilestoneProposalStatusRef = useRef(artifactMilestoneProposalStatus);
  // Corrected (third round HIGH): the React state setter below is called
  // with an already-computed plain value, never a function -- there is
  // no updater for Strict Mode to double-invoke, and no side effect
  // inside any React updater at all. artifactMilestoneProposalStatusRef
  // is both the sole read source and the sole write target for computing
  // `next`; it never reads React's own `current` state, so this wrapper
  // does not depend on, and cannot race against, React's update queue.
  function applyArtifactMilestoneProposalStatus(
    action:
      | Record<string, ArtifactMilestoneProposalStatus>
      | ((current: Record<string, ArtifactMilestoneProposalStatus>) => Record<string, ArtifactMilestoneProposalStatus>),
  ): void {
    const current = artifactMilestoneProposalStatusRef.current;
    const next = typeof action === 'function' ? action(current) : action;
    artifactMilestoneProposalStatusRef.current = next;
    setArtifactMilestoneProposalStatus(next);
  }
  // Workspace Artifacts Management Foundation Phase 2: two independent
  // tokens, not one shared counter -- GET (inventory) and DELETE are
  // different operations with different failure/staleness windows, and a
  // stale DELETE response must never be judged against a token some
  // unrelated Refresh call already bumped, or vice versa. Both are
  // invalidated together by closeWorkspaceArtifacts() and the
  // Workspace-change effect below, but each is only ever bumped by calls
  // to its own operation.
  const artifactsRequestTokenRef = useRef(0);
  const artifactDeleteRequestTokenRef = useRef(0);
  // Holds the pending DELETE-404 follow-up refresh's timer id, if any, so
  // it can be explicitly cancelled by closeWorkspaceArtifacts() and the
  // Workspace-change effect below -- a scheduled setTimeout survives
  // Close/Workspace switch/re-render on its own; without this it could
  // still fire against a Workspace context that no longer applies.
  const artifactDeleteFollowUpTimeoutRef = useRef<ReturnType<typeof window.setTimeout> | null>(null);
  // Milestone Activity Linkage Foundation Phase 1: two independent tokens,
  // the same split Workspace Artifacts Management Phase 2 already
  // established for GET vs DELETE -- the bulk link list and any single
  // link mutation (PUT/DELETE .../milestone) have different failure/
  // staleness windows and must never be judged against each other's
  // token, or against artifactsRequestTokenRef/artifactDeleteRequestTokenRef.
  const artifactMilestoneLinksRequestTokenRef = useRef(0);
  const artifactMilestoneLinkMutationRequestTokenRef = useRef(0);
  // Set when the Artifacts Overlay is closed while a link mutation is
  // still in flight for the current, still-valid Project/Workspace
  // context. The mutation's own request token is deliberately NOT bumped
  // by closing the overlay (only a Project/Workspace change bumps it) --
  // a successful response is durable, context-owned state
  // (artifactMilestoneLinks) that must still be written even if the
  // transient overlay UI has moved on. This flag only suppresses
  // *surfacing a bounded error* for an interaction the user already left;
  // it never suppresses the state write itself. Reset at the start of
  // every new mutation attempt.
  const artifactMilestoneLinkMutationAbandonedRef = useRef(false);

  const selectedProject = useMemo(
    () => projects.find((project) => project.id === selectedProjectId),
    [projects, selectedProjectId],
  );

  const selectedWorkspace = useMemo(
    () => selectedProject?.workspaces.find((workspace) => workspace.id === selectedWorkspaceId),
    [selectedProject, selectedWorkspaceId],
  );

  // Milestone Activity Linkage Foundation Phase 1 (ADR SS11): computed
  // client-side from the current, already-loaded link map only -- no full
  // Artifact inventory fetch and no separate backend aggregation
  // endpoint. artifactMilestoneLinks is cleared synchronously on every
  // Project/Workspace change (loadArtifactMilestoneLinks()), so this can
  // never reflect a previous context's counts.
  const artifactMilestoneLinkCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const link of Object.values(artifactMilestoneLinks)) {
      counts[link.milestone_id] = (counts[link.milestone_id] ?? 0) + 1;
    }
    return counts;
  }, [artifactMilestoneLinks]);

  const readyAgents = useMemo(() => agents.filter(isReadyAgent), [agents]);

  const selectedChat = useMemo(
    () => chats.find((chat) => chat.id === selectedChatId),
    [chats, selectedChatId],
  );

  const filteredChats = useMemo(() => {
    const query = chatSearchQuery.trim().toLowerCase();
    if (!query) return chats;

    return chats.filter((chat) => chat.title.toLowerCase().includes(query));
  }, [chatSearchQuery, chats]);

  const hasCompletedFirstExchange = useMemo(() => {
    const hasUserMessage = messages.some((message) => message.role === 'user' && message.status !== 'error');
    const hasAssistantMessage = messages.some((message) => message.role === 'assistant' && message.status === 'complete');
    return hasUserMessage && hasAssistantMessage;
  }, [messages]);
  const isSelectedChatDraft = Boolean(
    selectedChat && newChatDraftIds.has(selectedChat.id) && !hasCompletedFirstExchange && !isSending,
  );
  // Browser Verification blocker 1: `isSelectedChatDraft` only covers a
  // Chat that already exists on the backend but had no exchange yet. The
  // pre-creation new-Chat window (right after "+ New chat", before the
  // first message is sent) has NO `selectedChat` at all -- `startNewChat()`
  // deliberately never calls createChat() (see its own comment). Model and
  // Reasoning Level selection must behave as real draft state in that
  // window too, sourced from nextChatModel/nextChatReasoningEffort exactly
  // like nextChatAgentId already is, never silently falling back to an
  // absent Chat's fields.
  const isDraftModelSelectionActive = !selectedChat || isSelectedChatDraft;
  const isAgentSelectionLocked = Boolean(selectedChat) && !isSelectedChatDraft;
  const activeAgentId = isSelectedChatDraft ? nextChatAgentId : (selectedChat?.selected_agent ?? nextChatAgentId);
  const activeAgent = agents.find((agent) => agent.id === activeAgentId);
  const destinationRequestFields = managedMachine?.resolveRunDestination(activeAgentId) ?? {};
  const isActiveAgentChatSelectable = !activeAgent || activeAgent.selectable;
  const activeAgentChatGuardMessage =
    activeAgent && !activeAgent.selectable ? getAgentChatGuardMessage(activeAgent) : '';
  // First-Run Guidance Foundation Phase 1 (ADR SS6): one ordered decision,
  // not independent conditionals -- each `if` below is only reached once
  // every earlier tier's condition is already false, so at most one
  // guidance variant is ever returned. `undefined` means Chat is fully
  // usable: a chat-capable agent is selected (and, for an existing chat,
  // locked) and no earlier tier applies.
  const chatComposerGuidance = useMemo<ChatComposerGuidance | undefined>(() => {
    if (!selectedWorkspace) {
      return { kind: 'no_workspace', message: 'Select a project and workspace before starting a chat.' };
    }
    if (isAgentsLoading) {
      return { kind: 'agents_loading', message: 'Loading available agents…' };
    }
    const hasChatCapableAgent = readyAgents.some((agent) => agent.selectable);
    if (!hasChatCapableAgent) {
      return {
        kind: 'no_chat_capable_agent',
        message: 'No agent capable of Chat is currently available.',
      };
    }
    if (activeAgent && !activeAgent.selectable) {
      return { kind: 'console_only_agent', message: activeAgentChatGuardMessage };
    }
    if (!activeAgentId) {
      return { kind: 'no_agent_selected', message: 'Select an agent above to start chatting.' };
    }
    return undefined;
  }, [selectedWorkspace, isAgentsLoading, readyAgents, activeAgent, activeAgentId, activeAgentChatGuardMessage]);
  // Managed Chat Agent Model + Reasoning Selection ADR section 7, section
  // 28: the CURRENT next-Run selection for whichever Chat context is
  // active -- the draft's own local state before a Chat is persisted, or
  // the persisted Chat's own selected_model/selected_reasoning_effort
  // afterward. '' is this UI's own sentinel for Provider Default/no
  // explicit effort; it is never sent to the backend as the string ''
  // (always translated to `null`, see handleModelSelectionChange below).
  const activeSelectedModel = isDraftModelSelectionActive ? nextChatModel : selectedChat?.selected_model ?? '';
  const activeSelectedReasoningEffort = isDraftModelSelectionActive
    ? nextChatReasoningEffort
    : selectedChat?.selected_reasoning_effort ?? '';
  const activeModelCatalog = MODEL_SELECTION_SUPPORTED_AGENT_IDS.has(activeAgentId)
    ? modelCatalogsByAgent[activeAgentId]
    : undefined;
  const activeModelCatalogEntry = activeModelCatalog?.models.find((entry) => entry.model_id === activeSelectedModel);
  // Section 9/25: the backend is the sole enforcement authority for the
  // Active Run Lock -- this only disables the control for UX convenience,
  // exactly like every other frontend-disabled control in this file.
  const isChatModelMutationLocked = !isSelectedChatDraft && Boolean(activeChatRun);
  const terminalStatusLabel = terminalStatusLabels[terminalStatus];
  const dangerousTerminalEvents = useMemo(
    () =>
      terminalSessionId
        ? diagnosticsTimelineEvents.filter(
            (event) =>
              event.subject_type === 'terminal_session' &&
              event.subject_id === terminalSessionId &&
              event.event_type === 'dangerous_command_detected',
          )
        : [],
    [diagnosticsTimelineEvents, terminalSessionId],
  );

  const actionableMessage = useMemo(() => {
    if (isSending) return undefined;

    return [...messages]
      .reverse()
      .find(
        (message) =>
          message.role === 'assistant' &&
          message.status !== 'streaming' &&
          message.status !== 'error' &&
          message.actionable === true &&
          (parsePlanDetails(message) || parseWorkspaceUpdateProposal(message)) &&
          !dismissedActionMessageIds.has(message.id),
      );
  }, [dismissedActionMessageIds, isSending, messages]);

  // Durable Decision Hydration Phase 1 (ADR SS12, SS24): computed once,
  // threaded identically into all three proposal card types -- mirrors
  // exactly how `isActionable` is already threaded per-card from this
  // same render loop.
  const durableDecisionsReady = chatDecisionHydrationStatus.kind === 'ready';
  const durableDecisionsBadge =
    chatDecisionHydrationStatus.kind === 'failed'
      ? 'Previous decision unknown — see notice above'
      : durableDecisionsReady
        ? 'Awaiting your approval'
        : 'Checking previous decision…';

  const appShellClassName = isWorkspaceFullscreen ? 'app-shell workspace-fullscreen-mode' : 'app-shell';

  useEffect(() => {
    void loadProjects();
    void loadAgents();
    void loadExecutionRoles();
  }, []);

  // Managed Chat Agent Model + Reasoning Selection ADR section 28: load
  // (once per session, unless explicitly refreshed) the active agent's
  // Model Catalog whenever the active Agent changes -- covers both the
  // draft picker and switching between existing Chats with different
  // selected_agent values.
  useEffect(() => {
    if (!activeAgentId || !MODEL_SELECTION_SUPPORTED_AGENT_IDS.has(activeAgentId)) return;
    if (modelCatalogsByAgent[activeAgentId]) return;
    void loadModelCatalog(activeAgentId);
  }, [activeAgentId, modelCatalogsByAgent]);

  // Browser Verification correction (Role Execution Foundation composer
  // Role selector): closes the expanded role-selector listbox the moment
  // the user presses down anywhere outside it -- including directly on
  // the composer textarea/Send button the listbox visually overlaps while
  // open. Without this, that first outside interaction was silently
  // absorbed by the listbox instead of reaching the composer, and the
  // composer never received the click/focus it needed. `mousedown` (not
  // `click`) so the listbox is already closed by the time the same
  // gesture's own click/focus reaches the element underneath.
  useEffect(() => {
    if (!isRoleSelectorExpanded) return;
    function handlePointerDownOutsideRoleSelector(event: MouseEvent) {
      if (roleSelectorRef.current && !roleSelectorRef.current.contains(event.target as Node)) {
        setIsRoleSelectorExpanded(false);
      }
    }
    document.addEventListener('mousedown', handlePointerDownOutsideRoleSelector);
    return () => document.removeEventListener('mousedown', handlePointerDownOutsideRoleSelector);
  }, [isRoleSelectorExpanded]);

  // Browser Verification correction: `isRoleSelectorExpanded` is
  // component-level state, not scoped to any one Chat -- left open while
  // switching to a newly created or newly selected Chat (a separate
  // action from interacting with the selector itself), it would otherwise
  // keep overlapping that Chat's own composer with no interaction of the
  // selector required to trigger it. Closing it deterministically on every
  // Chat change removes that path entirely, independent of the
  // outside-click handler above.
  useEffect(() => {
    setIsRoleSelectorExpanded(false);
  }, [selectedChatId]);

  // Chat Workspace Attribution Foundation Phase 1: chats are loaded once
  // the Workspace scope is actually known, and reloaded whenever it
  // changes -- covers both the initial load (sessionStorage-restored
  // selection, or loadProjects()'s own async default-selection above) and
  // switching Workspace/Project with the same mechanism, no separate
  // effect needed for each. The existing stale-selected-chat cleanup
  // effect (below) already reacts to `chats` changing, so it requires no
  // change here to correctly drop a selection that isn't in the new list.
  useEffect(() => {
    if (!selectedProjectId || !selectedWorkspaceId) return;
    void loadChats(selectedProjectId, selectedWorkspaceId);
  }, [selectedProjectId, selectedWorkspaceId]);

  // Workspace Activity Timeline UI Foundation Phase 1 (accepted UI ADR,
  // section 8): a Project/Workspace change closes the Activity overlay
  // and clears its state rather than silently reloading it in place --
  // the same "never replay Workspace-owned state under a different
  // scope" protection selectProject()/createProject() already apply to
  // selectedChatId/messages/pendingArtifactInputs. Bumping the request
  // token here also invalidates whatever request was in flight, so a
  // delayed response from the previous Workspace cannot repopulate the
  // now-closed overlay.
  useEffect(() => {
    activityRequestTokenRef.current += 1;
    setIsActivityPanelOpen(false);
    setWorkspaceActivity(null);
    setActivityError('');
    setIsActivityLoading(false);
  }, [selectedProjectId, selectedWorkspaceId]);

  // Workspace Overview and Work Result Projection Foundation: the same
  // never-replay-under-a-different-scope protection as Work History above.
  // workspaceSnapshot/workspaceArtifacts are intentionally not touched here
  // -- fetchWorkspaceSnapshot()/loadWorkspaceArtifacts() already refetch on
  // every open, and each has its own existing lifecycle this overlay must
  // not duplicate or interfere with.
  useEffect(() => {
    workspaceOverviewRequestTokenRef.current += 1;
    setIsWorkspaceOverviewOpen(false);
    setWorkspaceOverviewError('');
    setWorkspaceOverviewChatRuns([]);
    setWorkspaceOverviewAgentInteractionSessions([]);
    setWorkspaceOverviewDecisions([]);
    setWorkspaceOverviewDecisionsFetchedSessionIds([]);
    setWorkspaceOverviewProposalDecisions([]);
    setWorkspaceOverviewTimeline(null);
    setIsWorkspaceOverviewLoading(false);
    orchestratorRecommendationRequestTokenRef.current += 1;
    setIsOrchestratorRecommendationLoading(false);
    setOrchestratorRecommendationError('');
    setOrchestratorRecommendationText(null);
    setOrchestratorRecommendationAgentId(null);
  }, [selectedProjectId, selectedWorkspaceId]);

  // Durable Decision Hydration Phase 1 (ADR SS10, SS11.1). Corrected
  // (independent implementation review, HIGH 1): this effect no longer
  // bumps workspaceUpdateProposalHydrationRequestTokenRef -- see that
  // ref's own comment for why doing so raced against, and silently
  // invalidated, the hydration request that the very same Chat selection
  // had already started synchronously one tick earlier. Its only jobs now
  // are (a) keeping selectedChatScopeRef the true current scope, and (b)
  // resetting the local knowledge state to 'idle' on any transition this
  // Chat's own loadChatMessages()/createChat() call doesn't already
  // override in the same render (the known-empty shortcut's exact scope).
  useEffect(() => {
    selectedChatScopeRef.current = {
      projectId: selectedProjectId,
      workspaceId: selectedWorkspaceId,
      chatId: selectedChatId,
    };
    const readyScope = chatDecisionHydrationReadyScopeRef.current;
    const preservesKnownEmptyReady =
      readyScope !== null &&
      readyScope.projectId === selectedProjectId &&
      readyScope.workspaceId === selectedWorkspaceId &&
      readyScope.chatId === selectedChatId;
    if (preservesKnownEmptyReady) return;
    chatDecisionHydrationReadyScopeRef.current = null;
    setChatDecisionHydrationStatus({ kind: 'idle' });
  }, [selectedProjectId, selectedWorkspaceId, selectedChatId]);

  useEffect(() => {
    const managedMachineHost = composition?.managedMachineHost;
    if (managedMachineHost) {
      managedMachineHost.chatScope.projectId = selectedProjectId;
      managedMachineHost.chatScope.workspaceId = selectedWorkspaceId;
      managedMachineHost.chatScope.chatId = selectedChatId;
      managedMachineHost.workspaceScope.projectId = selectedProject?.id ?? '';
      managedMachineHost.workspaceScope.workspaceId = selectedWorkspace?.id ?? '';
    }
  }, [selectedProjectId, selectedWorkspaceId, selectedChatId, selectedProject?.id, selectedWorkspace?.id]);

  // Durable Decision Hydration Phase 1 (independent implementation
  // review, MEDIUM 5): unmount invalidation -- bumping the token in a
  // cleanup function guarantees any hydration-relevant promise still
  // resolving after this component is gone will always find its captured
  // token stale, so it can never call a state setter post-unmount.
  useEffect(() => {
    return () => {
      workspaceUpdateProposalHydrationRequestTokenRef.current += 1;
    };
  }, []);

  // Workspace Artifacts Management Foundation Phase 2: the same
  // never-replay-under-a-different-scope protection as Activity above,
  // extended to both the list token and the independent delete token --
  // a Project/Workspace change must close the overlay, dismiss any
  // pending Delete confirmation, and invalidate both in-flight request
  // classes at once. No silent reload for the new Workspace. Also
  // cancels a pending DELETE-404 follow-up refresh -- otherwise it would
  // still fire later against the Workspace it was scheduled under, not
  // the one now selected.
  useEffect(() => {
    artifactsRequestTokenRef.current += 1;
    artifactDeleteRequestTokenRef.current += 1;
    if (artifactDeleteFollowUpTimeoutRef.current !== null) {
      window.clearTimeout(artifactDeleteFollowUpTimeoutRef.current);
      artifactDeleteFollowUpTimeoutRef.current = null;
    }
    setIsArtifactsPanelOpen(false);
    setWorkspaceArtifacts(null);
    setArtifactsError('');
    setIsArtifactsLoading(false);
    setDeletingArtifactId('');
    setPendingArtifactDelete(undefined);
  }, [selectedProjectId, selectedWorkspaceId]);

  // Implementation Review Finding 1: merges freshly confirmed server
  // Lifecycle state into lifecycleForm, but leaves any field currently
  // marked dirty (an unsaved local edit) exactly as the user left it. Used
  // both by the resync effect below and by applyLifecycleProposalMutation,
  // so a lifecycle_field_update proposal approved elsewhere can never
  // silently clobber a draft the user has not saved yet either.
  function applyServerLifecycleToForm(lifecycle: ProjectLifecycle) {
    const serverForm = lifecycleToForm(lifecycle);
    setLifecycleForm((current) => {
      const merged = { ...serverForm };
      for (const field of lifecycleFormDirtyFieldsRef.current) {
        merged[field] = current[field];
      }
      return merged;
    });
  }

  // Implementation Review Finding 1: symmetric to
  // applyServerLifecycleToForm above, for per-milestone drafts. A milestone
  // no longer present server-side (deleted, by this user or concurrently)
  // is dropped even if it was marked dirty -- there is nothing left to
  // protect a draft for.
  function applyServerMilestonesToForms(milestones: ProjectMilestone[]) {
    const serverForms = milestonesToForms(milestones);
    setMilestoneForms((current) => {
      const merged: Record<string, MilestoneFormState> = {};
      for (const [milestoneId, serverForm] of Object.entries(serverForms)) {
        merged[milestoneId] =
          milestoneFormsDirtyIdsRef.current.has(milestoneId) && milestoneId in current
            ? current[milestoneId]
            : serverForm;
      }
      return merged;
    });
  }

  // Implementation Review Finding 1 (Project Workflow Product Model
  // Clarification, closure of `APPROVED WITH REQUIRED CHANGES`): this effect
  // used to unconditionally overwrite lifecycleForm/milestoneForms from
  // selectedProject.lifecycle on every change of that reference -- including
  // one caused by an *unrelated* mutation (milestone create/save/delete, a
  // lifecycle_field_update proposal approval elsewhere), silently discarding
  // whatever the user was mid-typing in Project View. Switching to a
  // different Project (id change) still fully resets the draft, unchanged --
  // that discard is intentional and expected. Staying on the *same* Project
  // now merges: any field/milestone the user has actually edited since the
  // last confirmed save (lifecycleFormDirtyFieldsRef/
  // milestoneFormsDirtyIdsRef, set by updateLifecycleFormField/
  // updateMilestoneFormState below) keeps its local draft value; everything
  // else still picks up the fresh server state exactly as before.
  useEffect(() => {
    const lifecycle = normalizeLifecycle(selectedProject?.lifecycle);
    const projectSwitched = previousSelectedProjectIdRef.current !== selectedProject?.id;
    previousSelectedProjectIdRef.current = selectedProject?.id;

    if (projectSwitched) {
      lifecycleFormDirtyFieldsRef.current = new Set();
      milestoneFormsDirtyIdsRef.current = new Set();
      setLifecycleForm(lifecycleToForm(lifecycle));
      setMilestoneForms(milestonesToForms(lifecycle.milestones));
      setMilestoneForm(emptyMilestoneForm);
      return;
    }

    applyServerLifecycleToForm(lifecycle);
    applyServerMilestonesToForms(lifecycle.milestones);
  }, [selectedProject?.id, selectedProject?.lifecycle]);

  useEffect(() => {
    setWorkspaceMemoryError('');
    void fetchWorkspaceMemoryDocuments();
  }, [selectedProject?.id, selectedWorkspace?.id]);

  useEffect(() => {
    const workspaceChanged = previousPromptEditorWorkspaceIdRef.current !== selectedWorkspace?.id;
    previousPromptEditorWorkspaceIdRef.current = selectedWorkspace?.id;
    if (workspaceChanged && isPromptEditorOpen) {
      closePromptEditor();
    }
  }, [selectedWorkspace?.id, isPromptEditorOpen]);

  // Milestone Activity Linkage Foundation Phase 1 (ADR Option B, SS11):
  // the link list loads as soon as a valid Project/Workspace is active,
  // independently of whether the Artifacts Overlay has ever been opened,
  // so Lifecycle Milestone counts are always available. A Project/
  // Workspace change bumps the mutation token and clears mutation/
  // selector state immediately -- the same never-replay-under-a-
  // different-scope protection Activity and Artifacts already apply --
  // before loadArtifactMilestoneLinks() clears and reloads the link map
  // itself under its own, independent token. When neither a Project nor a
  // Workspace is selected, loadArtifactMilestoneLinks()'s own guard clears
  // the map and returns without sending a request.
  useEffect(() => {
    artifactMilestoneLinkMutationRequestTokenRef.current += 1;
    setMutatingLinkArtifactId('');
    setLinkMutationError('');
    setMilestoneLinkSelector(undefined);
    applyArtifactMilestoneProposalStatus({});
    setArtifactMilestoneProposalError({});
    setArtifactMilestoneLinkSelection({});
    setArtifactMilestoneApprovedTarget({});
    void loadArtifactMilestoneLinks();
  }, [selectedProject?.id, selectedWorkspace?.id]);

  useEffect(() => {
    writeSessionValue(uiSessionKeys.debugMode, isDebugMode ? 'true' : '');
    Diagnostics.setEnabled(isDebugMode, 'debug_mode');
  }, [isDebugMode]);

  useEffect(() => {
    return Diagnostics.subscribe(setDebugLogs);
  }, []);

  useEffect(() => {
    if (!isDiagnosticsTimelineOpen) return;
    void fetchDiagnosticsTimelineEvents();
    // Only re-fetch when the panel transitions to open -- Refresh inside
    // the panel is the manual way to update it afterward, per spec.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isDiagnosticsTimelineOpen]);

  useEffect(() => {
    if (!isAgentsOpen) return;
    void fetchDiagnosticsTimelineEvents();
    // Agent Health Phase 1 reuses the same in-memory EventBus data as
    // Events Timeline. Refresh when the overlay opens; no background
    // polling or separate endpoint is introduced here.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isAgentsOpen]);

  // Agent Health Durable History Foundation Phase 1 (docs/decisions/
  // agent-health-durable-history-foundation-phase1-adr.md section 4.1/4.7):
  // unlike the EventBus-only effect above, this one must also react to the
  // selected Workspace changing while the overlay stays open, since the
  // durable failures/timeouts source is now Workspace-scoped. State is
  // cleared synchronously first, before any fetch, so a stale response from
  // a previously selected Workspace can never be shown.
  useEffect(() => {
    agentHealthChatRunHistoryRequestTokenRef.current += 1;
    setAgentHealthChatRunHistory(null);
    setAgentHealthChatRunHistoryError('');
    if (!isAgentsOpen) return;
    void fetchAgentHealthChatRunHistory();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isAgentsOpen, selectedProjectId, selectedWorkspaceId]);

  useEffect(() => {
    if (!terminalSessionId || terminalStatus !== 'running') return;
    void refreshTerminalSessionDiagnostics(terminalSessionId);
    const intervalId = window.setInterval(() => {
      void refreshTerminalSessionDiagnostics(terminalSessionId);
    }, 2000);
    return () => window.clearInterval(intervalId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [terminalSessionId, terminalStatus]);

  useEffect(() => {
    if (
      !agentInteractionSessionId ||
      (agentInteractionStatus !== 'starting' && agentInteractionStatus !== 'running')
    ) return;
    void refreshAgentInteractionDiagnostics(agentInteractionSessionId);
    const intervalId = window.setInterval(() => {
      void refreshAgentInteractionDiagnostics(agentInteractionSessionId);
    }, 2000);
    return () => window.clearInterval(intervalId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentInteractionSessionId, agentInteractionStatus]);

  // Live System panel (docs/decisions/runtime-sessions-concurrency-and-
  // live-system-panel-foundation-phase1-adr.md SS11): gated on whether the
  // right panel (which now hosts Live System in place of Logs) is actually
  // visible -- !isWorkspaceFullscreen, the same condition the right-panel
  // <aside> itself renders under -- rather than on any Runtime session
  // status, since this panel's figures are host/CraftCore-wide, not tied
  // to one session.
  //
  // Implementation Review Must Fix 3: cleanup bumps
  // liveSystemMetricsRequestTokenRef in addition to clearing the interval,
  // so a request already in flight when the panel is hidden (an obsolete
  // polling lifecycle) cannot apply its result -- success or error --
  // after this effect has torn down.
  useEffect(() => {
    if (isWorkspaceFullscreen) return;
    void refreshLiveSystemMetrics();
    const intervalId = window.setInterval(() => {
      void refreshLiveSystemMetrics();
    }, 5000);
    return () => {
      window.clearInterval(intervalId);
      liveSystemMetricsRequestTokenRef.current += 1;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isWorkspaceFullscreen]);

  // First-Run Guidance Foundation Phase 1 (ADR SS7): a render-only clock,
  // not a second polling loop -- it never fetches anything. Runs only
  // while a Chat Run is active (activeChatRun set) and is torn down the
  // instant it clears, so it cannot update state after unmount or after
  // the run resolves.
  useEffect(() => {
    if (!activeChatRun) return;
    const intervalId = window.setInterval(() => setElapsedClockMs(Date.now()), 1000);
    return () => window.clearInterval(intervalId);
  }, [activeChatRun]);

  useEffect(() => {
    return () => {
      closeTerminalSocket();
      disposeTerminal();
    };
  }, []);

  // xterm.js only renders; the Runtime session lifecycle (create/start/stop)
  // is untouched. The terminal-output container now stays permanently
  // mounted (see the workspace-surface/workspace-surface-hidden JSX below)
  // regardless of activeWorkspaceView or isWorkspaceFullscreen, so this
  // observer is attached once and keeps refitting on every real size
  // change — including a hidden-to-visible transition when switching back
  // into the Runtime view, which is itself a resize from the browser's
  // point of view.
  useEffect(() => {
    const container = terminalContainerRef.current;
    if (!container) return;
    const observer = new ResizeObserver(() => {
      scheduleTerminalFit();
    });
    observer.observe(container);
    return () => {
      observer.disconnect();
      cancelScheduledTerminalFit();
    };
  }, []);

  // Switching chats can switch the active agent, which owns whichever
  // Runtime session is showing. Tear down the previous session/terminal
  // rather than leaving it running against a chat that is no longer
  // selected. This rule is intentionally unchanged by the Runtime
  // workspace-view redesign.
  useEffect(() => {
    if (previousSelectedChatIdRef.current === selectedChatId) return;
    previousSelectedChatIdRef.current = selectedChatId;
    void stopRuntimeSession();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedChatId]);

  // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
  // Phase 1 (ADR SS7.2): a Chat switch is a candidate-set-owning context
  // change exactly like Project/Workspace, so card-local selection is
  // reset here too -- previously only reset on Project/Workspace change
  // (independent implementation review finding). This is optional
  // housekeeping, not correctness authority (render-time validity against
  // message.artifacts is, ADR SS7.2) -- so it deliberately does not touch
  // artifactMilestoneApprovedTarget, which tracks a durable decision's own
  // retry identity and must survive independently of local selection
  // cleanup.
  useEffect(() => {
    setArtifactMilestoneLinkSelection({});
  }, [selectedChatId]);

  // Managed-Machine Governance and Device Connections ADR SS13 item 16:
  // starting or switching to a Chat resets the per-Run Device selection to
  // None -- the user must make an explicit selection for each new
  // managed-machine context. SS13 item 18 (corrective pass): a Chat switch
  // also supersedes any in-flight Run-indicator request (token bump) so a
  // late response for the previous Chat can never populate the new Chat's
  // indicator, then (re)resolves the indicator for the newly active Chat
  // strictly from backend Run provenance.
  useEffect(() => {
    composition?.managedMachine?.onActiveChatChanged(selectedChatId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedChatId]);

  // PEO Enforcement Foundation ADR Amendment 1 (docs/decisions/
  // peo-enforcement-foundation-adr.md SS5.26a requirement 8): on chat
  // open / reload / after a send settles, re-derive whether the visible
  // Chat is paused at an approval boundary from the durable Pending
  // Operations model correlated to the exact Chat Run (blocker 3), so the
  // paused banner and its path to Pending Operations are reconstructed
  // from durable state alone -- no dependence on any earlier EventBus
  // event. A previous Chat's banner is cleared synchronously so it never
  // lingers across a switch. Skipped while a send is in flight:
  // waitForChatRun() is the live owner of the banner then, and re-derives
  // it on isSending flipping back to false.
  useEffect(() => {
    setPausedApprovalRun((current) =>
      current && current.chatId !== selectedChatId ? undefined : current,
    );
    // A Chat switch abandons the reconstructed-Run observer for the old
    // Chat -- re-selecting that Chat re-derives it from durable state.
    setReloadRunObserver((current) =>
      current && current.chatId !== selectedChatId ? undefined : current,
    );
    // Drop a stale resolve-outcome for a Chat that is no longer selected so
    // the retry effect below never fires for it.
    setWaitingApprovalResolve((current) =>
      current.phase !== 'idle' && current.chatId !== selectedChatId ? { phase: 'idle' } : current,
    );
    if (!selectedChatId || isSending) return;
    void runWaitingApprovalResolve(selectedChatId);
    // selectedProjectId/selectedWorkspaceId included so that on a fresh
    // reload -- where selectedChatId is restored from sessionStorage before
    // the Project/Workspace scope has loaded and the first run no-ops on
    // the scope guard -- the resolve re-runs once the scope resolves.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedChatId, selectedProjectId, selectedWorkspaceId, isSending]);

  // Implementation Review "new blocker" + closing review: automatic retry
  // of approval-state resolution on a stable, freshly-reloaded tab after a
  // TRANSIENT failure -- so the persistent paused banner and its path to
  // Pending Operations recover with no operator action (no chat switch, no
  // opening Pending Operations, no project/workspace change, no resend, no
  // page reload). Fires ONLY while: the same Chat is selected and no send
  // is in flight (waitForChatRun owns the state then); the last resolve
  // outcome for this Chat was `error`; and the banner has not since been
  // derived. An authoritative `resolved` outcome (waiting boundary OR no
  // boundary) flips the phase away from 'error' and stops the retries.
  // Closing review: the retry is NOT capped by attempt count -- while the
  // same Chat/scope stays active a transient transport outage must never
  // permanently abandon reconstruction. Only the DELAY grows (exponential
  // backoff, capped at WAITING_APPROVAL_RESOLVE_MAX_BACKOFF_MS).
  useEffect(() => {
    if (isSending || !selectedChatId) return;
    if (waitingApprovalResolve.phase !== 'error') return;
    if (waitingApprovalResolve.chatId !== selectedChatId) return;
    if (pausedApprovalRun && pausedApprovalRun.chatId === selectedChatId) return;
    const chatIdForResolve = selectedChatId;
    const retryDelayMs = Math.min(
      chatRunPollIntervalMs * 2 ** Math.min(waitingApprovalResolve.attempt - 1, 6),
      WAITING_APPROVAL_RESOLVE_MAX_BACKOFF_MS,
    );
    const timeoutId = window.setTimeout(() => {
      void runWaitingApprovalResolve(chatIdForResolve);
    }, retryDelayMs);
    return () => window.clearTimeout(timeoutId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [waitingApprovalResolve, selectedChatId, selectedProjectId, selectedWorkspaceId, isSending, pausedApprovalRun]);

  // PEO Enforcement Foundation ADR Amendment 1 (SS5.26a requirements 4, 8)
  // + Browser Verification FAIL: on the reload/reconnect path there is no
  // in-flight sendPrompt()/waitForChatRun() watching the reconstructed Run.
  // This observer polls GET /api/chat/runs/{sameRunId} and drives the whole
  // reconstructed-pause lifecycle to convergence:
  //   waiting_for_human_approval  -> keep polling (banner owned by
  //                                  pausedApprovalRun / resolveWaitingApprovalForChat;
  //                                  a multi-PEO boundary legitimately stays here)
  //   running / queued            -> the operator decision is resolved: drop
  //                                  the banner, keep polling, do ONE
  //                                  best-effort transcript refresh
  //   completed / failed          -> converge the transcript to backend
  //                                  truth, then stop observing
  // Its lifetime is keyed on reloadRunObserver, NOT pausedApprovalRun, so
  // the observer survives the PEO becoming terminal (rejected/approved) --
  // the exact live failure: clearing pausedApprovalRun after Reject used to
  // tear down the only Run observer before the resumed Run was observable.
  // No EventBus. No synthetic Run. Torn down on a Chat switch or a send.
  useEffect(() => {
    if (isSending) return;
    if (!reloadRunObserver || reloadRunObserver.chatId !== selectedChatId) return;
    const { runId, chatId } = reloadRunObserver;
    // blocker 2: capture the active-UI scope generation when this observer
    // arms; a later interval firing that lands after the operator started
    // navigating away is rejected synchronously.
    const capturedGeneration = uiScopeGenerationRef.current;
    let cancelled = false;
    let inFlight = false;
    let hydratedRunningOnce = false;
    // Closing Implementation Review: the terminal transcript hydration
    // retries INDEFINITELY while this same Chat/scope stays active -- a
    // transient GET /api/chats/{id}/messages failure must never permanently
    // stop post-decision convergence. Only the delay backs off: a failed
    // terminal hydrate defers the next attempt (this timestamp), the
    // exponential window is capped, and the attempt count is never a stop
    // condition.
    let terminalHydrateAttempts = 0;
    let nextTerminalHydrateAtMs = 0;
    let terminalReached = false;
    const stopObserving = () =>
      setReloadRunObserver((current) => (current && current.runId === runId ? undefined : current));
    const intervalId = window.setInterval(() => {
      if (inFlight) return;
      // Once the Run is terminal, only the transcript hydration is left to
      // do -- fully skip ticks (no run-status re-poll either) until the
      // backoff window elapses. A Chat/scope change is handled by this
      // effect's own teardown, not by this poll.
      if (terminalReached && Date.now() < nextTerminalHydrateAtMs) return;
      inFlight = true;
      void (async () => {
        try {
          const response = await fetch(`${apiBase}/api/chat/runs/${encodeURIComponent(runId)}`);
          if (cancelled || !response.ok) return;
          const run = (await response.json()) as ChatRunStatus;
          if (cancelled) return;
          // Still at the human-approval boundary (not resumed yet, or a
          // multi-PEO boundary still has an unresolved PEO): keep polling.
          if (run.status === 'waiting_for_human_approval') return;
          // The Run has left the approval pause -> the operator decision is
          // resolved. Remove the banner regardless of what set it.
          setPausedApprovalRun((current) => (current && current.runId === runId ? undefined : current));
          // Terminal failure observed here is recorded before the scope
          // check: it is keyed by run.chat_id and must not be lost on a
          // Chat switch. Repeated ticks are idempotent per run_id.
          if (run.status === 'failed') noteTerminalRunFailure(run);
          const scopeOk =
            capturedGeneration === uiScopeGenerationRef.current &&
            selectedChatScopeRef.current.chatId === chatId;
          if (run.status !== 'completed' && run.status !== 'failed') {
            // running / queued: keep observing; one best-effort transcript
            // refresh so early continuation turns show without waiting for
            // the terminal state (latched -- the terminal hydrate below is
            // the authoritative one).
            if (!hydratedRunningOnce && scopeOk) {
              hydratedRunningOnce = true;
              void loadChatMessages(chatId, {
                showLoadingState: false,
                hydrateDurableDecisions: false,
                backgroundRefresh: true,
                expectedUiScopeGeneration: capturedGeneration,
              });
            }
            return;
          }
          // Terminal (completed / failed): converge the transcript to
          // backend truth, then stop. A transient hydration failure is NOT
          // latched and NOT capped -- keep the observer alive and retry
          // (with a growing, capped delay) until it converges or the
          // Chat/scope changes.
          if (!scopeOk) {
            // Chat / scope changed -- stop this stale observer safely.
            stopObserving();
            return;
          }
          terminalReached = true;
          if (Date.now() < nextTerminalHydrateAtMs) return; // backoff: skip this tick
          terminalHydrateAttempts += 1;
          nextTerminalHydrateAtMs =
            Date.now() +
            Math.min(
              chatRunPollIntervalMs * 2 ** Math.min(terminalHydrateAttempts - 1, 6),
              WAITING_APPROVAL_RESOLVE_MAX_BACKOFF_MS,
            );
          const hydration = await loadChatMessages(chatId, {
            showLoadingState: false,
            hydrateDurableDecisions: false,
            backgroundRefresh: true,
            expectedUiScopeGeneration: capturedGeneration,
          });
          if (cancelled) return;
          if (hydration.ok || hydration.superseded) {
            // Converged (or superseded by a Chat switch) -- stop observing.
            stopObserving();
          }
          // hydration.ok === false && !superseded -> transient -> keep the
          // observer, retry after the backoff window while the same
          // Chat/scope is still active.
        } catch {
          // Best-effort -- a transient poll failure just retries next tick.
        } finally {
          inFlight = false;
        }
      })();
    }, chatRunPollIntervalMs);
    return () => {
      cancelled = true;
      window.clearInterval(intervalId);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reloadRunObserver, selectedChatId, isSending]);

  // Second corrective pass: DEFENSE-IN-DEPTH ONLY. The authoritative
  // invalidation now happens synchronously inside the canonical selection
  // transitions (selectProject / selectWorkspace / createProject /
  // loadProjects) via invalidateDeviceScopeAuthority(), before the new
  // scope state is queued. This effect re-runs it after the commit --
  // covering any future/unforeseen path that reaches a new committed scope
  // without going through those handlers -- and then (re)warms the Device
  // list for the now-current scope. The dependency is the resolved
  // Project/Workspace id: it changes on a real scope switch AND on the
  // initial projects-load resolve (undefined -> id), so the first page
  // load still fetches devices.
  useEffect(() => {
    composition?.managedMachine?.invalidateScopeAuthority();
    if (selectedProject && selectedWorkspace) composition?.managedMachine?.loadDevices();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedProject?.id, selectedWorkspace?.id]);

  useEffect(() => {
    composition?.managedMachine?.refreshTargets({
      projectId: selectedProject?.id ?? '',
      workspaceId: selectedWorkspace?.id ?? '',
    });
  }, [selectedProject?.id, selectedWorkspace?.id]);

  // Build Infrastructure ADR Phase 6: the Builds overlay is Workspace-scoped
  // (like the Devices overlay above) -- a scope switch closes it, so an old
  // Workspace's Builds are never shown under a new one.
  useEffect(() => {
    composition?.managedMachine?.closeBuildsOverlay();
  }, [selectedProject?.id, selectedWorkspace?.id]);

  // Project Files is Workspace-scoped too: a scope switch closes it (and its
  // keyed instance is unmounted), so Project A's files can never be shown or
  // deleted from under Project B.
  useEffect(() => {
    setIsProjectFilesOverlayOpen(false);
  }, [selectedProject?.id, selectedWorkspace?.id]);

  useEffect(() => {
    if (!isDebugMode) return;

    const viteHot = (import.meta as ImportMeta & { hot?: ViteHotContext }).hot;
    const handleError = (event: ErrorEvent) => {
      Diagnostics.log({
        category: 'ERROR',
        component: 'App',
        action: 'WINDOW_ERROR',
        reason: 'runtime_error',
        message: event.message,
        details: { filename: event.filename, lineno: event.lineno, colno: event.colno, error: formatUnknownDetails(event.error) },
      });
    };
    const handleUnhandledRejection = (event: PromiseRejectionEvent) => {
      Diagnostics.log({
        category: 'ERROR',
        component: 'App',
        action: 'UNHANDLED_REJECTION',
        reason: 'runtime_error',
        message: 'Unhandled promise rejection',
        details: formatUnknownDetails(event.reason),
      });
    };
    const handleVisibilityChange = () => {
      Diagnostics.log({
        category: 'SYSTEM',
        component: 'Navigation',
        action: 'VISIBILITY_CHANGED',
        reason: 'browser_event',
        message: `Document visibility changed to ${document.visibilityState}`,
        details: { visibilityState: document.visibilityState },
      });
    };
    const handlePopState = () => {
      Diagnostics.log({
        category: 'SYSTEM',
        component: 'Navigation',
        action: 'HISTORY_POPSTATE',
        reason: 'browser_event',
        message: 'History popstate',
        details: { url: window.location.href },
      });
    };
    const handleBeforeUnload = () => {
      Diagnostics.log({
        category: 'SYSTEM',
        component: 'Navigation',
        action: 'BEFORE_UNLOAD',
        reason: 'browser_event',
        message: 'beforeunload fired',
        details: getNavigationDiagnostics(),
      });
    };
    const handlePageHide = (event: PageTransitionEvent) => {
      Diagnostics.log({
        category: 'SYSTEM',
        component: 'Navigation',
        action: 'PAGE_HIDE',
        reason: 'browser_event',
        message: 'pagehide fired',
        details: { ...getNavigationDiagnostics(), persisted: event.persisted },
      });
    };
    const handlePageShow = (event: PageTransitionEvent) => {
      Diagnostics.log({
        category: 'SYSTEM',
        component: 'Navigation',
        action: 'PAGE_SHOW',
        reason: 'browser_event',
        message: 'pageshow fired',
        details: { ...getNavigationDiagnostics(), persisted: event.persisted },
      });
    };
    const handleViteBeforeFullReload = () => {
      Diagnostics.log({
        category: 'SYSTEM',
        component: 'Runtime',
        action: 'VITE_BEFORE_FULL_RELOAD',
        reason: 'hmr_full_reload',
        message: 'Vite is about to perform a full reload',
        details: getNavigationDiagnostics(),
      });
    };
    const handleViteBeforeUpdate = () => {
      Diagnostics.log({
        category: 'SYSTEM',
        component: 'Runtime',
        action: 'VITE_BEFORE_UPDATE',
        reason: 'hmr_update',
        message: 'Vite HMR update started',
        details: getNavigationDiagnostics(),
      });
    };
    const originalConsoleError = console.error;
    console.error = (...args) => {
      originalConsoleError(...args);
      Diagnostics.log({
        category: 'ERROR',
        component: 'App',
        action: 'CONSOLE_ERROR',
        reason: 'console_error',
        message: args.map((item) => (item instanceof Error ? item.message : String(item))).join(' '),
        details: args.map(formatUnknownDetails),
      });
    };
    let lastUrl = window.location.href;
    const whiteScreenTimer = window.setInterval(() => {
      if (window.location.href !== lastUrl) {
        lastUrl = window.location.href;
        Diagnostics.log({
          category: 'SYSTEM',
          component: 'Navigation',
          action: 'URL_CHANGED',
          reason: 'browser_event',
          message: 'URL changed',
          details: { url: lastUrl },
        });
      }
      const hasApp = Boolean(document.querySelector('.app-shell'));
      const bodyTextLength = document.body.innerText.trim().length;
      if (!hasApp || bodyTextLength < 20) {
        Diagnostics.log({
          category: 'ERROR',
          component: 'App',
          action: 'WHITE_SCREEN_DETECTED',
          reason: 'diagnostic_probe',
          message: 'Possible white screen detected',
          details: { hasApp, bodyTextLength },
        });
      }
    }, 5000);

    window.addEventListener('error', handleError);
    window.addEventListener('unhandledrejection', handleUnhandledRejection);
    window.addEventListener('popstate', handlePopState);
    window.addEventListener('beforeunload', handleBeforeUnload);
    window.addEventListener('pagehide', handlePageHide);
    window.addEventListener('pageshow', handlePageShow);
    document.addEventListener('visibilitychange', handleVisibilityChange);
    viteHot?.on('vite:beforeFullReload', handleViteBeforeFullReload);
    viteHot?.on('vite:beforeUpdate', handleViteBeforeUpdate);

    return () => {
      console.error = originalConsoleError;
      window.clearInterval(whiteScreenTimer);
      window.removeEventListener('error', handleError);
      window.removeEventListener('unhandledrejection', handleUnhandledRejection);
      window.removeEventListener('popstate', handlePopState);
      window.removeEventListener('beforeunload', handleBeforeUnload);
      window.removeEventListener('pagehide', handlePageHide);
      window.removeEventListener('pageshow', handlePageShow);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      viteHot?.off('vite:beforeFullReload', handleViteBeforeFullReload);
      viteHot?.off('vite:beforeUpdate', handleViteBeforeUpdate);
    };
  }, [isDebugMode]);

  useEffect(() => {
    Diagnostics.log({
      category: 'SYSTEM',
      component: 'App',
      action: 'APP_MOUNTED',
      reason: 'initial_load',
      message: 'App mounted/remounted',
      details: getNavigationDiagnostics(),
    });
  }, []);

  useEffect(() => {
    writePersistentValue(uiPersistentKeys.selectedProjectId, selectedProjectId);
    if (selectedProjectId) {
      Diagnostics.log({
        category: 'STATE',
        component: 'ProjectLifecycle',
        action: 'PROJECT_SELECTED',
        reason: 'restore_state',
        message: 'PROJECT_SELECTED',
        details: { selectedProjectId },
      });
    }
  }, [selectedProjectId]);

  useEffect(() => {
    writePersistentValue(uiPersistentKeys.selectedWorkspaceId, selectedWorkspaceId);
    if (selectedWorkspaceId) {
      Diagnostics.log({
        category: 'STATE',
        component: 'Workspace',
        action: 'SELECTED_WORKSPACE_CHANGED',
        reason: 'restore_state',
        message: 'Selected workspace changed',
        details: { selectedWorkspaceId },
      });
    }
  }, [selectedWorkspaceId]);

  useEffect(() => {
    writeSessionValue(uiSessionKeys.terminalSessionId, terminalSessionId);
  }, [terminalSessionId]);

  useEffect(() => {
    writeSessionValue(uiSessionKeys.terminalSessionProjectId, terminalSessionProjectId);
  }, [terminalSessionProjectId]);

  useEffect(() => {
    writeSessionValue(uiSessionKeys.terminalSessionWorkspaceId, terminalSessionWorkspaceId);
  }, [terminalSessionWorkspaceId]);

  useEffect(() => {
    writeSessionValue(uiSessionKeys.agentInteractionSessionId, agentInteractionSessionId);
  }, [agentInteractionSessionId]);

  // Execution Safety State Foundation Phase 1A reconciliation: runs once,
  // against whatever session id (if any) sessionStorage restored at mount
  // -- never re-runs on later terminalSessionId changes (e.g.
  // startRuntimeSession()'s own setTerminalSessionId call). No WebSocket is
  // opened here under any outcome; this only decides whether to surface
  // the interrupted decision UI (RuntimeInterruptedOverlay) or drop a
  // stale id.
  //
  // Implementation Review correction, Finding 4: this effect claims the
  // lifecycle slot synchronously, via the exact same
  // claimTerminalLifecycleStart() Start itself uses, before doing any
  // async work -- a fresh mount always starts from 'idle', so this claim
  // always succeeds and always happens before React can process any
  // user-initiated click. Without it, a Start dispatched while this GET
  // is still in flight could claim 'idle' first, and this effect's own
  // resolution would then be able to unconditionally overwrite that
  // newer, already-in-progress lifecycle with 'interrupted'. Every branch
  // below checks isTerminalLifecycleCurrent(generation) before mutating
  // terminalSessionId/terminalStatus for exactly that reason.
  useEffect(() => {
    const restoredSessionId = terminalSessionId;
    if (!restoredSessionId) return;

    const claim = claimTerminalLifecycleStart();
    if (claim === null) return;
    const { generation, markSettled } = claim;
    // Follow-up correction: keep terminalStatus (the UI projection)
    // synced with the ref claim made above, exactly like
    // startRuntimeSession() does immediately after its own claim --
    // otherwise the Start button would read as available (terminalStatus
    // still 'idle') for the brief window this GET is in flight, even
    // though claimTerminalLifecycleStart() would correctly, but silently,
    // refuse a click during that same window. Every release branch below
    // sets it back to 'idle' to match, so the two never diverge.
    setTerminalStatus('starting');

    let cancelled = false;
    void (async () => {
      try {
        const response = await fetch(`${apiBase}/api/terminal/sessions/${encodeURIComponent(restoredSessionId)}`);
        if (cancelled) return;
        if (!response.ok) {
          if (isTerminalLifecycleCurrent(generation)) {
            releaseTerminalLifecycle(generation);
            setTerminalStatus('idle');
            setTerminalSessionId('');
            setTerminalSessionProjectId('');
            setTerminalSessionWorkspaceId('');
          }
          return;
        }
        const session = (await response.json()) as TerminalSession;
        if (cancelled) return;
        // "running" is included alongside "interrupted" because this tab
        // never opened a WebSocket this page load either way -- the
        // backend may simply not have observed the disconnect yet. Both
        // cases get the same explicit decision UI, never a silent
        // reconnect.
        if (session.status === 'interrupted' || session.status === 'running') {
          if (isTerminalLifecycleCurrent(generation)) {
            terminalLifecycleRef.current.phase = 'interrupted';
            setTerminalStatus('interrupted');
          }
        } else if (isTerminalLifecycleCurrent(generation)) {
          releaseTerminalLifecycle(generation);
          setTerminalStatus('idle');
          setTerminalSessionId('');
          setTerminalSessionProjectId('');
          setTerminalSessionWorkspaceId('');
        }
      } catch {
        if (!cancelled && isTerminalLifecycleCurrent(generation)) {
          releaseTerminalLifecycle(generation);
          setTerminalStatus('idle');
          setTerminalSessionId('');
          setTerminalSessionProjectId('');
          setTerminalSessionWorkspaceId('');
        }
      } finally {
        // Reconciliation never creates a backend resource of its own --
        // read-only GET -- so there is nothing it could fail to clean up;
        // its settlement is always "ok" regardless of outcome.
        markSettled(true);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Implementation Review correction (6th round), Must Fix 1: the orphan
  // counterpart of the reconciliation effect above -- restores a pending
  // orphan Runtime session's ownership across reload/close-reopen, using
  // uiSessionKeys.pendingOrphanRuntimeSession instead of terminalSessionId.
  // Runs once, at mount. Same claim-before-async-work discipline and the
  // same reason for it: a fresh mount always starts from 'idle', so this
  // claim always succeeds before React can process any user-initiated
  // Start click.
  useEffect(() => {
    const raw = readSessionValue(uiSessionKeys.pendingOrphanRuntimeSession);
    if (!raw) return;
    let restored: OrphanRuntimeSessionInfo | null = null;
    try {
      const parsed = JSON.parse(raw) as Partial<OrphanRuntimeSessionInfo>;
      if (parsed && typeof parsed.sessionId === 'string' && parsed.sessionId) {
        restored = {
          sessionId: parsed.sessionId,
          agentId: typeof parsed.agentId === 'string' ? parsed.agentId : '',
          providerId: typeof parsed.providerId === 'string' ? parsed.providerId : '',
          // Defensive fallback for an entry persisted before ADR SS9's
          // ownership fields existed -- Retry Cleanup would then fail
          // closed against the hardened terminate endpoint (empty ids
          // cannot resolve a real project/workspace) rather than silently
          // terminating the wrong session.
          projectId: typeof parsed.projectId === 'string' ? parsed.projectId : '',
          workspaceId: typeof parsed.workspaceId === 'string' ? parsed.workspaceId : '',
        };
      }
    } catch {
      restored = null;
    }
    if (!restored) {
      writeSessionValue(uiSessionKeys.pendingOrphanRuntimeSession, '');
      return;
    }
    const confirmedRestored = restored;

    const claim = claimTerminalLifecycleStart();
    if (claim === null) return;
    const { generation, markSettled } = claim;
    setTerminalStatus('starting');

    let cancelled = false;
    void (async () => {
      try {
        const response = await fetch(
          `${apiBase}/api/terminal/sessions/${encodeURIComponent(confirmedRestored.sessionId)}`,
        );
        if (cancelled) return;
        if (!response.ok) {
          // The session no longer exists as far as the backend is
          // concerned -- nothing left to recover.
          if (isTerminalLifecycleCurrent(generation)) {
            releaseTerminalLifecycle(generation);
            setTerminalStatus('idle');
            setPendingOrphanSessionAndPersist(null);
          }
          return;
        }
        const session = (await response.json()) as TerminalSession;
        if (cancelled) return;
        if (session.status === 'terminated') {
          // Already confirmed terminated -- by a later attempt from
          // before the reload, or otherwise. Nothing left to recover;
          // release the slot normally, exactly like a successful retry
          // would.
          if (isTerminalLifecycleCurrent(generation)) {
            releaseTerminalLifecycle(generation);
            setTerminalStatus('idle');
            setPendingOrphanSessionAndPersist(null);
          }
          return;
        }
        // Still not confirmed terminated -- restore the same blocked,
        // recoverable state the original failure produced, with a fresh
        // generation for this new page load.
        if (isTerminalLifecycleCurrent(generation)) {
          setPendingOrphanSessionAndPersist({ ...confirmedRestored, generation });
          setTerminalStatus('error');
          setTerminalErrorMessage(
            `Could not confirm cleanup of a previous Runtime session (${confirmedRestored.sessionId}). Retry termination below before starting a new Console session.`,
          );
        }
      } catch {
        // Could not confirm either way -- err on the side of not
        // silently discarding tracking (the entire point of this fix):
        // keep it blocked and recoverable using the persisted identity.
        if (!cancelled && isTerminalLifecycleCurrent(generation)) {
          setPendingOrphanSessionAndPersist({ ...confirmedRestored, generation });
          setTerminalStatus('error');
          setTerminalErrorMessage(
            `Could not confirm cleanup of a previous Runtime session (${confirmedRestored.sessionId}). Retry termination below before starting a new Console session.`,
          );
        }
      } finally {
        // This reconciliation never creates a backend resource of its
        // own -- read-only GET -- so there is nothing it could fail to
        // clean up; its settlement is always "ok" regardless of outcome.
        markSettled(true);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ACP counterpart of the reconciliation effect above. There is no
  // WebSocket and no session_interrupted event for Agent Interaction
  // sessions (Phase 1A deliberately adds neither a new ACP backend
  // endpoint nor new ACP persistence) -- the only source of truth is the
  // existing EventBus history, reused as-is via
  // refreshAgentInteractionDiagnostics. If that history shows the session
  // is still active, "interrupted" here is a purely frontend-derived
  // signal (this tab has no live polling loop for it yet, and the normal
  // polling effect below only starts once status is 'running' again via
  // an explicit Resume); it never comes from the backend the way the PTY
  // session_interrupted event does.
  useEffect(() => {
    const restoredSessionId = agentInteractionSessionId;
    if (!restoredSessionId) return;
    let cancelled = false;
    void (async () => {
      const resolvedStatus = await refreshAgentInteractionDiagnostics(restoredSessionId);
      if (cancelled) return;
      if (resolvedStatus === 'running' || resolvedStatus === 'starting') {
        // Still active per the backend's own event history, but this tab
        // has no live polling loop for it -- surface the decision UI
        // instead of silently resuming polling.
        setAgentInteractionStatus('interrupted');
      } else {
        // Unknown session, or already ended (completed/failed/cancelled):
        // nothing to recover.
        setAgentInteractionSessionId('');
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    writeSessionValue(uiSessionKeys.selectedChatId, selectedChatId);
    Diagnostics.log({
      category: 'CHAT',
      component: 'Sidebar',
      action: 'SELECTED_CHAT_CHANGED',
      reason: 'restore_state',
      message: 'Selected chat changed',
      details: { selectedChatId },
    });
  }, [selectedChatId]);

  // Model Selection Persistence: keeps the persisted pre-Chat draft record
  // in sync with the live nextChatAgentId/nextChatModel/
  // nextChatReasoningEffort state -- the same one-record-per-change
  // discipline the selectedChatId effect above already uses. Writes
  // unconditionally (never scoped to "no Chat selected yet"): once a real
  // Chat exists, selectedChat's own backend fields are the sole source of
  // truth (activeSelectedModel, section 10 of the owning Discovery) and
  // this record stays inert until consumed/invalidated at the next draft
  // window, so writing it here can never compete with an existing Chat's
  // canonical selection.
  useEffect(() => {
    writePersistedNextChatSelection({
      agentId: nextChatAgentId,
      model: nextChatModel,
      reasoningEffort: nextChatReasoningEffort,
    });
  }, [nextChatAgentId, nextChatModel, nextChatReasoningEffort]);

  useEffect(() => {
    writeSessionValue(uiSessionKeys.agentsOpen, isAgentsOpen ? 'true' : '');
    Diagnostics.log({
      category: 'UI',
      component: 'AgentOverlay',
      action: isAgentsOpen ? 'AGENTS_OVERLAY_OPENED' : 'AGENTS_OVERLAY_CLOSED',
      reason: 'user_click',
      message: isAgentsOpen ? 'Agents overlay opened' : 'Agents overlay closed',
      details: { isAgentsOpen },
    });
  }, [isAgentsOpen]);

  useEffect(() => {
    const restoredChatId = restoredChatIdRef.current;
    if (!hasLoadedChats || !restoredChatId || selectedChatId !== restoredChatId) return;

    const restoredChat = chats.find((chat) => chat.id === restoredChatId);
    restoredChatIdRef.current = '';

    if (!restoredChat) {
      invalidateUiScope();
      setSelectedChatId('');
      setMessages([]);
      Diagnostics.log({
        category: 'STATE',
        component: 'SessionStorage',
        action: 'CLEAR_STALE_SELECTED_CHAT',
        reason: 'session_restore',
        message: 'CLEAR_STALE_SELECTED_CHAT',
        details: { reason: 'sessionStorage selectedChatId was not found in loaded chats', selectedChatId: restoredChatId },
      });
      return;
    }

    void loadChatMessages(restoredChat.id);
  }, [chats, hasLoadedChats, selectedChatId]);

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight });
  }, [messages]);

  function updateProjectState(project: Project) {
    const normalizedProject = normalizeProject(project);
    setProjects((current) => current.map((item) => (item.id === normalizedProject.id ? normalizedProject : item)));
    return normalizedProject;
  }

  async function loadProjects() {
    const response = await fetch(`${apiBase}/api/projects`);
    if (!response.ok) {
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ApiClient',
        action: 'LOAD_PROJECTS_FAILED',
        reason: 'api_response',
        message: 'Failed to load projects',
        details: { status: response.status },
      });
    }
    const data = await response.json();
    const nextProjects = (data.projects as Project[]).map(normalizeProject);
    setProjects(nextProjects);

    // Resolve the reconciled scope BEFORE mutating any state, so we can
    // tell a REAL reconciliation-driven transition (persisted Project/
    // Workspace ids that are stale, deleted, invalid, or an emptied
    // project list) from a normal reload that merely confirms the same
    // restored scope.
    const nextProject =
      nextProjects.length > 0
        ? (nextProjects.find((project) => project.id === selectedProjectId) ?? nextProjects[0])
        : undefined;
    const nextProjectId = nextProject?.id ?? '';
    const nextWorkspaceId = nextProject
      ? ((nextProject.workspaces.find((workspace) => workspace.id === selectedWorkspaceId) ??
          nextProject.workspaces[0])?.id ?? '')
      : '';

    // Closing Browser Verification FAIL follow-up: a reconciliation that
    // actually changes the effective Project or Workspace scope -- INCLUDING
    // a transition to empty -- is a genuine UI scope transition and MUST
    // bump the active-UI scope generation SYNCHRONOUSLY, before
    // invalidateDeviceScopeAuthority() and before any selection setter
    // (setSelectedProjectId / setSelectedWorkspaceId / the empty-branch
    // setSelectedChatId), exactly like selectProject()/selectWorkspace().
    // A normal reload that confirms the same restored scope must NOT bump
    // it, or the waiting-approval reload resolver's first attempt is
    // falsely superseded and the paused banner never reconstructs.
    if (nextProjectId !== selectedProjectId || nextWorkspaceId !== selectedWorkspaceId) {
      invalidateUiScope();
    }

    // Second corrective pass: a removed selected Project can fall back to a
    // different Project / Workspace with a stale `selectedDeviceId` still
    // held, so invalidate Device authority synchronously here, before the
    // new scope is queued.
    invalidateDeviceScopeAuthority();
    if (nextProjectId === selectedProjectId && nextWorkspaceId === selectedWorkspaceId) {
      composition?.managedMachine?.refreshTargets({ projectId: nextProjectId, workspaceId: nextWorkspaceId });
    }

    if (nextProject) {
      setSelectedProjectId(nextProjectId);
      setSelectedWorkspaceId(nextWorkspaceId);
      // Phase 9 ADR SS5.6 "initial reconciliation": republishes the
      // restored-or-defaulted selection on every fresh tab open, whether
      // or not it actually changed from what was already published.
      publishPlatformSelection(nextProjectId, nextWorkspaceId);
    } else {
      setSelectedProjectId('');
      setSelectedWorkspaceId('');
      setSelectedChatId('');
      setChats([]);
      setMessages([]);
    }
  }

  async function loadChats(projectId: string, workspaceId: string) {
    // Chat Workspace Attribution Foundation Phase 1: the caller must
    // always supply the Workspace this list is scoped to explicitly --
    // never inferred here, matching every other Workspace-scoped fetch in
    // this file (Memory, Artifacts, Targets).
    //
    // Post-implementation review fix (blocking): clear the previous
    // Workspace's list before this request resolves, so switching
    // Workspace never shows a stale, wrong-Workspace list while the new
    // scoped fetch is in flight -- this is the same "No saved chats."
    // empty state the sidebar already renders, not a new loading UI.
    setChats([]);

    const query = new URLSearchParams({ project_id: projectId, workspace_id: workspaceId });
    const response = await fetch(`${apiBase}/api/chats?${query.toString()}`);

    if (!response.ok) {
      // Terminal branch. A non-2xx response -- most notably 404
      // "Workspace not found" for a stale/deleted project_id/workspace_id
      // restored from sessionStorage -- has no `chats` field to read.
      // This used to fall through to setChats(data.chats) with
      // data.chats undefined, crashing every chats.find()/chats.map()
      // call site on the next render (caught by AppErrorBoundary, but not
      // recoverable without clearing sessionStorage by hand). Fail closed
      // instead: chats is already [] from above, drop any now-unverified
      // chat selection, and let the existing loadProjects()
      // fallback-to-a-real-project resolution recover the Workspace scope
      // -- this function's only job on failure is to leave state safe
      // until that happens.
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ApiClient',
        action: 'LOAD_CHATS_FAILED',
        reason: 'api_response',
        message: 'Failed to load chats',
        details: { status: response.status },
      });
      setLogs((current) => [...current, `Could not load chats (status ${response.status}).`]);
      invalidateUiScope();
      setSelectedChatId('');
      setMessages([]);
      setHasLoadedChats(true);
      return;
    }

    const data = await response.json();
    setChats(data.chats as ChatSummary[]);
    setHasLoadedChats(true);
  }

  async function loadAgents() {
    // First-Run Guidance Foundation Phase 1 (ADR SS6): isAgentsLoading must
    // clear on every exit path (success, non-ok response, or a thrown
    // network/parse error), never only on the happy path -- otherwise the
    // "agents still loading" guidance could become permanently stuck.
    try {
      const response = await fetch(`${apiBase}/api/agents`);
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'LOAD_AGENTS_FAILED',
          reason: 'api_response',
          message: 'Failed to load agents',
          details: { status: response.status },
        });
      }
      const data = await response.json();
      const nextAgents = data.agents as AgentInfo[];
      setAgents(nextAgents);
      const defaultReadyAgent = nextAgents.find((agent) => agent.is_default && isReadyAgent(agent));
      const firstReadyAgent = nextAgents.find(isReadyAgent);
      setNextChatAgentId((current) => {
        // '' means "no agent explicitly chosen yet" and must never be
        // silently replaced by a default agent (e.g. Codex). Only correct a
        // *stale* concrete choice (an agent id that no longer exists/isn't
        // ready), never invent a first choice.
        if (!current) return current;
        // Model Selection Persistence (Implementation Review correction,
        // Blocker 2): merely existing in the raw agent list is not enough --
        // the draft Agent is only actually usable under the exact same
        // readiness predicate readyAgents itself uses (isReadyAgent, shared
        // above). An installed-but-unauthenticated or not-yet-ready Agent
        // must be corrected here exactly like a genuinely unknown one.
        if (nextAgents.some((agent) => agent.id === current && isReadyAgent(agent))) return current;
        // A stale/not-ready draft Agent -- restored from the persisted
        // pre-Chat record, or simply no longer ready by the time this load
        // completes -- must never leave its Model/Reasoning choice attached
        // to whichever Agent replaces it: a Model belongs to the Agent it
        // was chosen under (Managed Chat Agent Model + Reasoning Selection
        // ADR section 12). Both are cleared in this same synchronous update
        // as the Agent correction itself, so the write-back effect below
        // can only ever observe the already-coherent, already-reset triple
        // -- never a fallback Agent paired with the old Model/Reasoning.
        // Mirrors selectNextChatAgent()'s own agent-switch reset below.
        setNextChatModel('');
        setNextChatReasoningEffort('');
        return (defaultReadyAgent ?? firstReadyAgent)?.id ?? '';
      });
    } finally {
      setIsAgentsLoading(false);
    }
  }

  // Managed Chat Agent Model + Reasoning Selection ADR section 14, section
  // 28: fetches the backend-owned Model Catalog for one provider. Cached
  // per agent id in modelCatalogsByAgent -- refetched only on explicit
  // Refresh (below) or when switching to an agent this session has not
  // yet loaded a catalog for.
  async function loadModelCatalog(agentId: string) {
    if (!MODEL_SELECTION_SUPPORTED_AGENT_IDS.has(agentId)) return;
    setIsModelCatalogLoading(true);
    try {
      const response = await fetch(`${apiBase}/api/agents/${encodeURIComponent(agentId)}/models`);
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'LOAD_MODEL_CATALOG_FAILED',
          reason: 'api_response',
          message: 'Failed to load model catalog',
          details: { agentId, status: response.status },
        });
        return;
      }
      const catalog = (await response.json()) as ProviderModelCatalog;
      setModelCatalogsByAgent((current) => ({ ...current, [agentId]: catalog }));
    } catch (error) {
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ApiClient',
        action: 'LOAD_MODEL_CATALOG_FAILED',
        reason: 'network_error',
        message: 'Failed to load model catalog',
        details: { agentId, error: error instanceof Error ? error.message : String(error) },
      });
    } finally {
      setIsModelCatalogLoading(false);
    }
  }

  // Managed Chat Agent Model + Reasoning Selection ADR section 16:
  // explicit, user-triggered Refresh Models. Read-only with respect to
  // external providers; never touches the Chat's current selection.
  async function refreshModelCatalog(agentId: string) {
    if (!MODEL_SELECTION_SUPPORTED_AGENT_IDS.has(agentId)) return;
    setIsRefreshingModelCatalog(true);
    setModelSelectionError('');
    try {
      const response = await fetch(`${apiBase}/api/agents/${encodeURIComponent(agentId)}/models/refresh`, {
        method: 'POST',
      });
      if (!response.ok) {
        setModelSelectionError(`Refresh Models failed (${response.status}).`);
        return;
      }
      const catalog = (await response.json()) as ProviderModelCatalog;
      setModelCatalogsByAgent((current) => ({ ...current, [agentId]: catalog }));
      if (catalog.last_refresh_error) {
        setModelSelectionError(catalog.last_refresh_error);
      }
    } catch (error) {
      setModelSelectionError(error instanceof Error ? error.message : 'Refresh Models failed.');
    } finally {
      setIsRefreshingModelCatalog(false);
    }
  }

  // Managed Chat Agent Model + Reasoning Selection ADR section 9.1.A,
  // section 24: mutates an existing, persisted Chat's next-Run selection.
  // `fields` carries only the field(s) actually being changed -- omitting
  // a field (never sending it as an explicit `null` key) is what tells
  // the backend "leave this one exactly as it is" (ChatModelSelectionUpdateRequest's
  // own contract). Rejected while the Chat has an active Run (409) or when
  // the resulting selection fails backend validation (400) -- both surfaced
  // as a visible, honest error rather than silently reverting the control.
  async function updateChatModelSelection(
    chatId: string,
    fields: { selected_model?: string | null } | { selected_reasoning_effort?: string | null },
  ): Promise<boolean> {
    setModelSelectionError('');
    try {
      const response = await fetch(`${apiBase}/api/chats/${encodeURIComponent(chatId)}/model`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(fields),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: unknown } | null;
        const detail = errorBody?.detail;
        const reason = typeof detail === 'string' ? detail : (detail as { reason?: string } | undefined)?.reason;
        setModelSelectionError(reason || `Model selection was rejected (${response.status}).`);
        return false;
      }
      const result = (await response.json()) as {
        selected_model: string | null;
        selected_reasoning_effort: string | null;
        reset_effort: boolean;
      };
      setChats((current) =>
        current.map((chat) =>
          chat.id === chatId
            ? { ...chat, selected_model: result.selected_model, selected_reasoning_effort: result.selected_reasoning_effort }
            : chat,
        ),
      );
      return true;
    } catch (error) {
      setModelSelectionError(error instanceof Error ? error.message : 'Model selection failed.');
      return false;
    }
  }

  async function loadExecutionRoles() {
    // Role Execution Foundation (docs/decisions/
    // role-execution-foundation-adr.md SS3.5): the composer Role
    // selector's only source. A failed/unavailable fetch simply leaves
    // executionRoles empty -- the selector still shows the current
    // compact value and the explicit "No role" option, it just cannot
    // offer a canonical role to switch to until this succeeds.
    try {
      const response = await fetch(`${apiBase}/api/execution-roles`);
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'LOAD_EXECUTION_ROLES_FAILED',
          reason: 'api_response',
          message: 'Failed to load execution roles',
          details: { status: response.status },
        });
        return;
      }
      const data = await response.json();
      setExecutionRoles((data.roles as CanonicalExecutionRole[]) ?? []);
    } catch (error) {
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ApiClient',
        action: 'LOAD_EXECUTION_ROLES_FAILED',
        reason: 'network_error',
        message: 'Failed to load execution roles',
        details: { error: error instanceof Error ? error.message : 'unknown error' },
      });
    }
  }

  async function checkAgentRuntime(agentId: string) {
    setAgentCheckStates((current) => ({
      ...current,
      [agentId]: { ...current[agentId], isChecking: true, error: undefined },
    }));
    Diagnostics.log({
      category: 'AGENT',
      component: 'AgentOverlay',
      action: 'AGENT_DISCOVERY_STARTED',
      reason: 'user_click',
      message: 'Agent discovery started',
      details: { agentId },
    });

    try {
      const response = await fetch(`${apiBase}/api/agents/${encodeURIComponent(agentId)}/check`, {
        method: 'POST',
      });
      const responseText = await response.text();
      let data: AgentDiscoveryResult | { detail?: unknown };
      try {
        data = JSON.parse(responseText) as AgentDiscoveryResult | { detail?: unknown };
      } catch {
        throw new Error(responseText || `Agent discovery failed with status ${response.status}.`);
      }

      if (!response.ok) {
        const detail = typeof (data as { detail?: unknown }).detail === 'string' ? (data as { detail: string }).detail : '';
        throw new Error(detail || `Agent discovery failed with status ${response.status}.`);
      }

      const result = data as AgentDiscoveryResult;
      setAgentCheckStates((current) => ({
        ...current,
        [agentId]: { isChecking: false, result },
      }));
      Diagnostics.log({
        category: 'AGENT',
        component: 'AgentOverlay',
        action: 'AGENT_DISCOVERY_COMPLETED',
        reason: 'api_response',
        message: 'Agent discovery completed',
        details: { agentId, status: result.status, installed: result.installed, executable: result.executable },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Agent discovery failed.';
      setAgentCheckStates((current) => ({
        ...current,
        [agentId]: { ...current[agentId], isChecking: false, error: message },
      }));
      Diagnostics.log({
        category: 'AGENT',
        component: 'AgentOverlay',
        action: 'AGENT_DISCOVERY_FAILED',
        reason: 'api_response',
        message: 'Agent discovery failed',
        details: { agentId, error: message },
      });
    }
  }

  function selectNextChatAgent(agentId: string) {
    setNextChatAgentId(agentId);
    // Managed Chat Agent Model + Reasoning Selection ADR section 12: a
    // Chat's Model Catalog is scoped to its own selected_agent -- a
    // different agent's model id would never validate. Reset the draft
    // selection to Provider Default so a stale choice is never silently
    // carried into a different agent.
    setNextChatModel('');
    setNextChatReasoningEffort('');
    if (!selectedChat || !isSelectedChatDraft) return;

    setChats((current) =>
      current.map((chat) => (chat.id === selectedChat.id ? { ...chat, selected_agent: agentId } : chat)),
    );
  }

  // A Reset Context error belongs to the Chat it was raised for.
  useEffect(() => {
    setContextResetError('');
  }, [selectedChatId]);

  // Execution Continuity Foundation Amendment 1 (docs/decisions/
  // execution-continuity-foundation-adr.md SS15): explicit Reset Context.
  // No optimistic update -- the marker appears only after the server confirms
  // and the Chat's messages are reloaded. 409 (active Run) and any other
  // failure are shown as a visible error; nothing changes locally.
  async function resetChatContext() {
    if (!selectedChat || resettingContextChatId !== null) return;
    const confirmed = window.confirm(
      'Reset Context?\n\nChat history, Runs, Artifacts and project data stay unchanged. ' +
        'The next Run will start a fresh native session instead of resuming the earlier one. ' +
        'Providers without native session continuation are not affected.',
    );
    if (!confirmed) return;
    const chatId = selectedChat.id;
    // Bound to the originating Chat: every UI update below applies only while
    // this Chat (and the scope generation captured now) is still selected.
    const capturedGeneration = uiScopeGenerationRef.current;
    const isOriginatingChatStillSelected = (): boolean =>
      capturedGeneration === uiScopeGenerationRef.current && selectedChatScopeRef.current.chatId === chatId;
    setContextResetError('');
    setResettingContextChatId(chatId);
    try {
      const response = await fetch(`${apiBase}/api/chats/${encodeURIComponent(chatId)}/reset-context`, {
        method: 'POST',
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: unknown } | null;
        const detail = errorBody?.detail;
        if (isOriginatingChatStillSelected()) {
          setContextResetError(typeof detail === 'string' ? detail : `Reset Context failed (${response.status}).`);
        }
        return;
      }
      // The reset itself succeeded server-side. If the operator has since
      // switched Chat, skip the refresh entirely: loadChatMessages() clears
      // the shared logs before its own scope checks, which would wipe the
      // now-visible Chat's logs. The originating Chat reloads on selection.
      if (!isOriginatingChatStillSelected()) return;
      // Background refresh of the already-active Chat: the fetched transcript
      // is applied only while this Chat is still selected, so it can never
      // replace another Chat's messages.
      const refresh = await loadChatMessages(chatId, {
        showLoadingState: false,
        hydrateDurableDecisions: false,
        backgroundRefresh: true,
        expectedUiScopeGeneration: capturedGeneration,
      });
      if (!refresh.ok && isOriginatingChatStillSelected()) {
        setContextResetError('Context was reset, but the chat history could not be refreshed.');
      }
    } catch (error) {
      if (isOriginatingChatStillSelected()) {
        setContextResetError(error instanceof Error ? error.message : 'Reset Context failed.');
      }
    } finally {
      setResettingContextChatId((current) => (current === chatId ? null : current));
    }
  }

  // Managed Chat Agent Model + Reasoning Selection ADR section 24: mirrors
  // the backend's own mutation contract exactly -- selecting Provider
  // Default clears any explicit effort atomically; selecting an explicit
  // model different from the current one may cause the backend to reset
  // an incompatible effort (reflected here from its response, never
  // guessed client-side).
  async function handleModelSelectionChange(newModel: string) {
    if (isDraftModelSelectionActive) {
      setNextChatModel(newModel);
      setNextChatReasoningEffort('');
      return;
    }
    if (!selectedChat) return;
    await updateChatModelSelection(selectedChat.id, { selected_model: newModel || null });
  }

  async function handleReasoningEffortChange(newEffort: string) {
    if (isDraftModelSelectionActive) {
      setNextChatReasoningEffort(newEffort);
      return;
    }
    if (!selectedChat) return;
    await updateChatModelSelection(selectedChat.id, { selected_reasoning_effort: newEffort || null });
  }

  async function parseCreateChatResponse(response: Response): Promise<ChatSummary> {
    const responseText = await response.text();
    let responseDetail = responseText.trim();

    if (!response.ok) {
      try {
        const parsed = JSON.parse(responseText) as { detail?: unknown };
        if (typeof parsed.detail === 'string') responseDetail = parsed.detail;
      } catch {
        // Keep the raw response body for diagnostics.
      }
      throw new CreateChatError(`Create chat failed with status ${response.status}${responseDetail ? `: ${responseDetail}` : ''}. Retry is available.`);
    }

    if (!responseText.trim()) {
      throw new CreateChatError('Create chat returned an empty response. Retry is available.');
    }

    let data: { chat?: unknown };
    try {
      data = JSON.parse(responseText) as { chat?: unknown };
    } catch (error) {
      const message = error instanceof Error ? error.message : 'invalid JSON response';
      throw new CreateChatError(`Create chat returned an unusable response: ${message}. Retry is available.`);
    }

    const chat = data.chat as Partial<ChatSummary> | undefined;
    if (!chat || typeof chat.id !== 'string' || typeof chat.title !== 'string') {
      throw new CreateChatError('Create chat returned no usable chat metadata. Retry is available.');
    }

    return chat as ChatSummary;
  }

  function startNewChat() {
    // One Chat = One Agent: a chat's selected_agent is fixed the moment it
    // is persisted, so this must not call createChat()/POST /api/chats
    // itself (that used to persist a chat immediately with whatever agent
    // happened to be default, before the user had a chance to pick one).
    // Instead this only clears the active chat selection; the dropdown is
    // then free (no chat is selected, so it's unlocked) for the user to
    // pick an agent, and sendPrompt()'s own ensure-chat step creates the
    // real, persisted chat lazily with that exact choice at send time.
    resetRunDeviceSelection();
    setSelectedChatId('');
    setMessages([]);
    setPrompt('');
    setLogs([]);
    clearTransientError();
    Diagnostics.log({
      category: 'CHAT',
      component: 'ChatService',
      action: 'NEW_CHAT_DRAFT_STARTED',
      reason: 'manual_button',
      message: 'Started a new chat draft; no chat is persisted until the first message is sent',
    });
  }

  async function createChat(): Promise<ChatSummary | null> {
    // Chat Workspace Attribution Foundation Phase 1: the only caller
    // (sendPrompt()) already guards on !selectedProject || !selectedWorkspace
    // before reaching here; this guard is defensive, not a new state
    // requirement -- reuses the existing selectedProject/selectedWorkspace.
    if (!selectedProject || !selectedWorkspace) return null;

    Diagnostics.log({
      category: 'CHAT',
      component: 'ChatService',
      action: 'CREATE_CHAT_STARTED',
      reason: 'manual_button',
      message: 'Create chat started',
    });
    const selectedAgent = readyAgents.some((agent) => agent.id === nextChatAgentId)
      ? nextChatAgentId
      : readyAgents[0]?.id ?? 'codex';
    // Managed Chat Agent Model + Reasoning Selection ADR section 28: only
    // forward the draft's Model/Reasoning choice when it was actually
    // made for this exact agent -- the fallback branch above can resolve
    // to a different agent than nextChatAgentId, whose catalog the draft
    // selection was never validated against.
    const usingDraftAgentChoice = selectedAgent === nextChatAgentId;
    const initialSelectedModel = usingDraftAgentChoice && nextChatModel ? nextChatModel : null;
    const initialSelectedReasoningEffort =
      usingDraftAgentChoice && initialSelectedModel && nextChatReasoningEffort ? nextChatReasoningEffort : null;
    // Durable Decision Hydration Phase 1 (ADR SS10, SS11.1). Corrected
    // (independent implementation review, MEDIUM 6): captured before the
    // request, together with the exact Project/Workspace scope this
    // creation began under -- both are re-checked against
    // selectedChatScopeRef.current (the true current selection) *before*
    // this response is allowed to touch selection at all, not only before
    // installing 'ready'. A stale response (superseded by a newer
    // creation, an explicit Chat selection, or a Project/Workspace switch
    // while this fetch was in flight) must not select, rename, or
    // otherwise surface the Chat it created -- that Chat remains
    // durably persisted server-side, simply not surfaced by this stale
    // response, exactly like any other abandoned draft.
    const hydrationGeneration = ++workspaceUpdateProposalHydrationRequestTokenRef.current;
    const capturedProjectId = selectedProject.id;
    const capturedWorkspaceId = selectedWorkspace.id;
    try {
      const response = await fetch(`${apiBase}/api/chats`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: capturedProjectId,
          workspace_id: capturedWorkspaceId,
          title: 'New chat',
          selected_agent: selectedAgent,
          selected_model: initialSelectedModel,
          selected_reasoning_effort: initialSelectedReasoningEffort,
        }),
      });
      const chat = await parseCreateChatResponse(response);

      const stillCurrent =
        hydrationGeneration === workspaceUpdateProposalHydrationRequestTokenRef.current &&
        selectedChatScopeRef.current.projectId === capturedProjectId &&
        selectedChatScopeRef.current.workspaceId === capturedWorkspaceId &&
        selectedChatScopeRef.current.chatId === '';
      if (!stillCurrent) {
        Diagnostics.log({
          category: 'CHAT',
          component: 'ChatService',
          action: 'CREATE_CHAT_STALE_RESPONSE_IGNORED',
          reason: 'api_response',
          message: 'Create chat response ignored because a newer selection or creation superseded it',
          details: { chatId: chat.id, title: chat.title },
        });
        // Corrected (final independent review, HIGH 1): a stale result
        // must never be usable by the caller. Returning `chat` here let
        // sendPrompt() treat an abandoned-scope Chat as valid and continue
        // into upload/POST /api/chat/state mutation for a scope the user
        // already left. The Chat itself remains durably persisted
        // server-side (simply not surfaced) -- only the *return value* is
        // discarded, exactly like any other stale response elsewhere in
        // this phase.
        return null;
      }

      // blocker 2: committing a newly-created Chat as the active selection
      // is a scope transition -- invalidate any async work still bound to
      // the previous selection synchronously.
      invalidateUiScope();
      setMessages([]);
      setPrompt('');
      setLogs([]);
      clearTransientError();
      setChats((current) => [chat, ...current.filter((item) => item.id !== chat.id)]);
      setNewChatDraftIds((current) => {
        const next = new Set(current);
        next.add(chat.id);
        return next;
      });
      setSelectedChatId(chat.id);
      // Model Selection Persistence (Implementation Review correction,
      // Blocker 1): a real Chat now exists and carries its own canonical
      // selected_agent/selected_model/selected_reasoning_effort (backend)
      // -- the pre-Chat draft this Chat was created from is now fully
      // consumed. Both the in-memory draft state (previously left at
      // `selectedAgent`/its prior Model/Reasoning here, which could
      // resurface on a later "+ New chat") AND its persisted sessionStorage
      // record are cleared together, in this same synchronous batch, so the
      // write-back effect keyed on these three states (below) can only ever
      // observe the already-empty draft -- it has no stale value left to
      // write back. The explicit sessionStorage clear is kept alongside the
      // state reset as defense in depth, not as a substitute for it; both
      // resolve to the same idempotent "no draft" outcome regardless of
      // exact effect-scheduling order. Only reached on this
      // confirmed-successful path -- the catch block below never touches
      // any of this, so a failed creation leaves the operator's Agent/
      // Model/Reasoning choice, and its persisted record, exactly as they
      // left it.
      setNextChatAgentId('');
      setNextChatModel('');
      setNextChatReasoningEffort('');
      writeSessionValue(uiSessionKeys.nextChatSelection, '');
      // Durable Decision Hydration Phase 1 (ADR SS10, SS11.1): known-empty
      // shortcut -- a genuinely new Chat has no visible messages yet, so
      // the durable-decision state relevant to its (empty) transcript is
      // authoritatively empty. `stillCurrent` above already proved this
      // exact Project/Workspace/no-prior-Chat scope is still active, so
      // installing 'ready' here is unconditional.
      chatDecisionHydrationReadyScopeRef.current = {
        projectId: capturedProjectId,
        workspaceId: capturedWorkspaceId,
        chatId: chat.id,
      };
      setChatDecisionHydrationStatus({ kind: 'ready' });
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'CREATE_CHAT_COMPLETED',
        reason: 'api_response',
        message: 'Create chat completed',
        details: { chatId: chat.id, title: chat.title, selectedAgent: chat.selected_agent },
      });
      return chat;
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Create chat failed. Retry is available.';
      reportTransientError(message);
      setLogs((current) => [...current, message]);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ChatService',
        action: 'CREATE_CHAT_FAILED',
        reason: 'api_response',
        message: 'Create chat failed',
        details: { error: message },
      });
      return null;
    }
  }

  async function createAndOpenChat() {
    Diagnostics.log({
      category: 'CHAT',
      component: 'ChatService',
      action: 'CREATE_AND_OPEN_CHAT_STARTED',
      reason: 'fallback',
      message: 'Create and open chat started',
    });
    const selectedAgent = readyAgents.some((agent) => agent.id === nextChatAgentId)
      ? nextChatAgentId
      : readyAgents[0]?.id ?? 'codex';
    const usingDraftAgentChoice = selectedAgent === nextChatAgentId;
    const initialSelectedModel = usingDraftAgentChoice && nextChatModel ? nextChatModel : null;
    const initialSelectedReasoningEffort =
      usingDraftAgentChoice && initialSelectedModel && nextChatReasoningEffort ? nextChatReasoningEffort : null;
    try {
      const response = await fetch(`${apiBase}/api/chats`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          title: 'New chat',
          selected_agent: selectedAgent,
          selected_model: initialSelectedModel,
          selected_reasoning_effort: initialSelectedReasoningEffort,
        }),
      });
      const chat = await parseCreateChatResponse(response);
      // blocker 2: scope transition -- see createChat().
      invalidateUiScope();
      setMessages([]);
      setPrompt('');
      setLogs([]);
      clearTransientError();
      setChats([chat]);
      setNewChatDraftIds((current) => {
        const next = new Set(current);
        next.add(chat.id);
        return next;
      });
      setSelectedChatId(chat.id);
      // Model Selection Persistence (Implementation Review correction,
      // Blocker 1): see the identical comment in createChat() -- the
      // pre-Chat draft this Chat was created from is now fully consumed,
      // both in-memory and in its persisted sessionStorage record.
      setNextChatAgentId('');
      setNextChatModel('');
      setNextChatReasoningEffort('');
      writeSessionValue(uiSessionKeys.nextChatSelection, '');
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'CREATE_AND_OPEN_CHAT_COMPLETED',
        reason: 'api_response',
        message: 'Create and open chat completed',
        details: { chatId: chat.id, title: chat.title },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Create chat failed. Retry is available.';
      reportTransientError(message);
      setLogs((current) => [...current, message]);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ChatService',
        action: 'CREATE_AND_OPEN_CHAT_FAILED',
        reason: 'api_response',
        message: 'Create and open chat failed',
        details: { error: message },
      });
    }
  }

  async function createProject(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();

    if (!newProjectName.trim()) {
      setNewProjectError('Project name is required.');
      setIsCreateProjectOpen(true);
      return;
    }
    const customWorkspacePath = newProjectPath.trim();

    try {
      const response = await fetch(`${apiBase}/api/projects`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: newProjectName,
          ...(customWorkspacePath ? { path: customWorkspacePath } : {}),
        }),
      });
      if (!response.ok) {
        // Project / Workspace Isolation Hardening Phase 1 ADR: an unsafe
        // manual workspace path now fails validation with a 400 and a
        // `detail` message, not a created Project -- must never reach
        // normalizeProject(), which assumes a real Project shape.
        const data = await response.json().catch(() => null);
        const detail = data && typeof data.detail === 'string' ? data.detail : `Request failed with status ${response.status}`;
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'PROJECT_CREATE_FAILED',
          reason: 'api_response',
          message: 'PROJECT_CREATE_FAILED',
          details: { status: response.status },
        });
        setNewProjectError(detail);
        setIsCreateProjectOpen(true);
        return;
      }

      const data = await response.json();
      const project = normalizeProject(data.project as Project);
      // Second corrective pass: creating a Project immediately selects it
      // (new Project + its first Workspace). Invalidate Device authority
      // synchronously, before that new scope is queued.
      // blocker 2 / F5 FAIL: genuine scope transition bumps the active-UI
      // scope generation here (see selectProject()).
      invalidateUiScope();
      invalidateDeviceScopeAuthority();
      setProjects((current) => [...current, project]);
      setSelectedProjectId(project.id);
      setSelectedWorkspaceId(project.workspaces[0]?.id ?? '');
      publishPlatformSelection(project.id, project.workspaces[0]?.id ?? '');
      // See selectProject()'s identical comment -- Chat is Workspace-scoped.
      setSelectedChatId('');
      setMessages([]);
      setNewProjectName('');
      setNewProjectPath('');
      setNewProjectError('');
      Diagnostics.log({
        category: 'INFO',
        component: 'ProjectLifecycle',
        action: 'PROJECT_CREATED',
        reason: 'api_response',
        message: 'PROJECT_CREATED',
        details: { projectId: project.id, name: project.name, workspaceId: project.workspaces[0]?.id ?? '' },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Request failed.';
      setNewProjectError(message);
    }
  }

  function selectProject(project: Project) {
    // Second corrective pass (independent Implementation Review FAIL,
    // second round): synchronously invalidate old Device authority BEFORE
    // the new Project/Workspace state is queued, so no committed render
    // ever has the new scope active with an old `selectedDeviceId` /
    // `devices` still authoritative. Selecting a Project also re-selects
    // its first Workspace, so this covers the Workspace recalculation too.
    // blocker 2 / F5 FAIL: a genuine Project switch bumps the active-UI
    // scope generation here (not in invalidateDeviceScopeAuthority, which
    // also runs during reload/init).
    invalidateUiScope();
    invalidateDeviceScopeAuthority();
    setSelectedProjectId(project.id);
    setSelectedWorkspaceId(project.workspaces[0]?.id ?? '');
    publishPlatformSelection(project.id, project.workspaces[0]?.id ?? '');
    // Artifact ownership is Workspace-scoped; a pending selection must never
    // be silently replayed against a different Workspace.
    setPendingArtifactInputs([]);
    setArtifactInputWarning('');
    // Chat Workspace Attribution Foundation Phase 1: Chat is now
    // Workspace-scoped the same way -- a chat selected under the previous
    // Workspace must not keep showing its messages once the chats list
    // reloads scoped to the new one (loadChats() effect, keyed on
    // selectedProjectId/selectedWorkspaceId).
    setSelectedChatId('');
    setMessages([]);
    // Milestone Creation Confirmation Flow: a draft or in-flight creation
    // belongs to the Project it was opened for -- switching Project must
    // never carry it over, silently show a stale error, or leave the modal
    // open against the wrong Project.
    setIsMilestoneCreateModalOpen(false);
    setMilestoneForm(emptyMilestoneForm);
    setMilestoneCreateError('');
    setPendingMilestoneDelete(undefined);
    setMilestoneDeleteError('');
    Diagnostics.log({
      category: 'STATE',
      component: 'ProjectLifecycle',
      action: 'PROJECT_SELECTED',
      reason: 'user_click',
      message: 'PROJECT_SELECTED',
      details: { projectId: project.id, name: project.name, workspaceId: project.workspaces[0]?.id ?? '' },
    });
  }

  function selectWorkspace(workspaceId: string) {
    // Phase 9 ADR SS5.3: the previously-missing symmetric half of
    // selectProject() -- switches Workspace within the current Project,
    // performing the same class of Workspace-dependent-state cleanup,
    // without touching selectedProjectId.
    // Second corrective pass: synchronously invalidate old Device
    // authority BEFORE the new Workspace state is queued -- see
    // selectProject().
    // blocker 2 / F5 FAIL: genuine Workspace switch bumps the active-UI
    // scope generation here (see selectProject()).
    invalidateUiScope();
    invalidateDeviceScopeAuthority();
    setSelectedWorkspaceId(workspaceId);
    publishPlatformSelection(selectedProjectId, workspaceId);
    setPendingArtifactInputs([]);
    setArtifactInputWarning('');
    setSelectedChatId('');
    setMessages([]);
    setIsMilestoneCreateModalOpen(false);
    setMilestoneForm(emptyMilestoneForm);
    setMilestoneCreateError('');
    setPendingMilestoneDelete(undefined);
    setMilestoneDeleteError('');
    Diagnostics.log({
      category: 'STATE',
      component: 'Workspace',
      action: 'WORKSPACE_SELECTED',
      reason: 'user_click',
      message: 'WORKSPACE_SELECTED',
      details: { projectId: selectedProjectId, workspaceId },
    });
  }

  function startRenameProject() {
    if (!selectedProject) return;
    setRenameProjectValue(selectedProject.name);
    setRenameProjectError('');
    setIsRenamingProject(true);
  }

  function cancelRenameProject() {
    setIsRenamingProject(false);
    setRenameProjectError('');
  }

  async function renameProject() {
    if (!selectedProject) return;

    if (!renameProjectValue.trim()) {
      setRenameProjectError('Project name is required.');
      return;
    }

    try {
      const response = await fetch(`${apiBase}/api/projects/${selectedProject.id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: renameProjectValue }),
      });
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        const detail = data && typeof data.detail === 'string' ? data.detail : `Request failed with status ${response.status}`;
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'PROJECT_RENAME_FAILED',
          reason: 'api_response',
          message: 'PROJECT_RENAME_FAILED',
          details: { projectId: selectedProject.id, status: response.status },
        });
        setRenameProjectError(detail);
        return;
      }

      const data = await response.json();
      const project = updateProjectState(data.project as Project);
      setIsRenamingProject(false);
      setRenameProjectError('');
      Diagnostics.log({
        category: 'INFO',
        component: 'ProjectLifecycle',
        action: 'PROJECT_RENAMED',
        reason: 'api_response',
        message: 'PROJECT_RENAMED',
        details: { projectId: project.id, name: project.name },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Request failed.';
      setRenameProjectError(message);
    }
  }

  function requestRemoveProject() {
    if (!selectedProject) return;
    setPendingProjectRemoval(selectedProject);
    setRemoveProjectError('');
  }

  function cancelRemoveProject() {
    if (isRemovingProject) return;
    setPendingProjectRemoval(undefined);
    setRemoveProjectError('');
  }

  async function removeProject() {
    if (!pendingProjectRemoval) return;

    setIsRemovingProject(true);
    setRemoveProjectError('');
    try {
      const response = await fetch(`${apiBase}/api/projects/${pendingProjectRemoval.id}`, {
        method: 'DELETE',
      });
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        const detail = data && typeof data.detail === 'string' ? data.detail : `Request failed with status ${response.status}`;
        setRemoveProjectError(detail);
        return;
      }

      const removedProjectId = pendingProjectRemoval.id;
      setPendingProjectRemoval(undefined);
      // The active-UI scope generation is bumped by loadProjects() itself,
      // and only when reconciliation actually moves the Project/Workspace
      // scope (i.e. the removed Project was the selected one, or the list
      // emptied). Removing a non-selected Project leaves the scope
      // unchanged and must not bump -- see uiScopeGenerationRef.
      await loadProjects();
      Diagnostics.log({
        category: 'INFO',
        component: 'ProjectLifecycle',
        action: 'PROJECT_REMOVED',
        reason: 'api_response',
        message: 'PROJECT_REMOVED',
        details: { projectId: removedProjectId },
      });
    } catch (error) {
      setRemoveProjectError(error instanceof Error ? error.message : 'Request failed.');
    } finally {
      setIsRemovingProject(false);
    }
  }

  async function saveProjectLifecycle() {
    if (!selectedProject) return;

    try {
      const response = await fetch(`${apiBase}/api/projects/${selectedProject.id}/lifecycle`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(lifecycleForm),
      });
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'PROJECT_UPDATE_FAILED',
          reason: 'api_response',
          message: 'PROJECT_UPDATE_FAILED',
          details: { projectId: selectedProject.id, status: response.status },
        });
        throw new Error(`Request failed with status ${response.status}`);
      }

      const data = await response.json();
      const project = updateProjectState(data.project as Project);
      // Implementation Review Finding 1: the whole lifecycleForm was just
      // confirmed saved atomically (this PATCH always sends all five
      // scalar fields together) -- every field is clean again, so the
      // resync effect above is safe to fully trust server state from here.
      lifecycleFormDirtyFieldsRef.current = new Set();
      Diagnostics.log({
        category: 'INFO',
        component: 'ProjectLifecycle',
        action: 'PROJECT_UPDATED',
        reason: 'api_response',
        message: 'PROJECT_UPDATED',
        details: {
          projectId: project.id,
          status: project.lifecycle.status,
          currentStage: resolveCurrentStageTitle(project.lifecycle),
        },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Request failed.';
      setLogs((current) => [...current, message]);
    }
  }

  // Decision Episode Completion Phase 1 (ADR SS13.1 step 5): the mutation
  // half only, reusable both from the claim-gated approve flow below and
  // from "Retry applying" (retryApplyLifecycleProposal) after a
  // mutation_failed state -- retry never re-sends the decision claim
  // (ADR SS9), only this call.
  async function applyLifecycleProposalMutation(message: Message, proposal: LifecycleFieldUpdateProposal) {
    if (!selectedProject) return;

    const currentLifecycle = normalizeLifecycle(selectedProject.lifecycle);
    // ADR SS8: lifecycle_field_update still targets only architecture_notes
    // -- goal and current_stage_milestone_id are resubmitted unchanged
    // (the endpoint's PATCH is a full-object replace); progress/status are
    // no longer part of this request shape at all (server-computed).
    const requestBody: LifecycleFormState = {
      goal: currentLifecycle.goal,
      architecture_notes: proposal.proposedValue,
      current_stage_milestone_id: currentLifecycle.current_stage_milestone_id,
    };

    try {
      const response = await fetch(`${apiBase}/api/projects/${selectedProject.id}/lifecycle`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(requestBody),
      });
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'WorkspaceUpdateProposal',
          action: 'WORKSPACE_PROPOSAL_APPROVE_FAILED',
          reason: 'api_response',
          message: 'Workspace update proposal approval failed',
          details: { projectId: selectedProject.id, status: response.status, targetField: proposal.targetField },
        });
        throw new Error(`Request failed with status ${response.status}`);
      }

      const data = await response.json();
      const project = updateProjectState(data.project as Project);
      // Implementation Review Finding 1: reuses the same dirty-aware merge
      // as the resync effect, so an approved lifecycle_field_update proposal
      // can never silently clobber a Goal/other-field draft the user is
      // still mid-editing elsewhere in Project View either.
      applyServerLifecycleToForm(project.lifecycle);
      setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'approved' }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      // CraftCore MVP Demo Experience Phase 1: transient "this is what just
      // changed" signal for the right-panel Architecture Notes field, only
      // -- auto-clears itself; never persisted, no new API.
      setWorkspaceUpdateHighlight({ kind: 'lifecycle' });
      setTimeout(() => {
        setWorkspaceUpdateHighlight((current) => (current?.kind === 'lifecycle' ? null : current));
      }, 2500);
      Diagnostics.log({
        category: 'INFO',
        component: 'WorkspaceUpdateProposal',
        action: 'WORKSPACE_PROPOSAL_APPROVED',
        reason: 'user_approved',
        message: 'Workspace update proposal approved',
        details: { projectId: project.id, targetField: proposal.targetField },
      });
    } catch (error) {
      // Decision Episode Completion Phase 1 (ADR SS7.3 Option 1): the
      // decision claim already durably succeeded as "approved" by the
      // time this branch can run -- only the application failed, so this
      // is 'mutation_failed', never 'error'. The durable decision record
      // is untouched by this branch.
      const errorMessage = error instanceof Error ? error.message : 'Request failed.';
      setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'mutation_failed' }));
      setLifecycleProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      setLogs((current) => [...current, errorMessage]);
    }
  }

  // Decision Episode Completion Phase 1 (ADR SS7.2/SS13.1): claim-before-
  // mutation. The decision is claimed and awaited first; the mutation
  // above is only ever called once the claim's own response confirms
  // "approved" is the persisted disposition for this message.
  async function approveWorkspaceUpdateProposal(message: Message, proposal: LifecycleFieldUpdateProposal) {
    if (!selectedProject || !selectedWorkspace) return;

    const currentLifecycle = normalizeLifecycle(selectedProject.lifecycle);

    setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    setLifecycleProposalError((current) => {
      if (!(message.id in current)) return current;
      const next = { ...current };
      delete next[message.id];
      return next;
    });

    let record: WorkspaceUpdateProposalDecisionRecord;
    try {
      record = await recordWorkspaceUpdateProposalDecision({
        project_id: selectedProject.id,
        workspace_id: selectedWorkspace.id,
        proposal_type: 'lifecycle_field_update',
        target_type: 'lifecycle_field',
        target_id: null,
        target_field: proposal.targetField,
        artifact_id: null,
        previous_value: currentLifecycle.architecture_notes,
        applied_value: proposal.proposedValue,
        reason: proposal.reason,
        chat_id: selectedChatId,
        message_id: message.id,
        decision: 'approved',
      });
    } catch (error) {
      // Claim itself failed -- no mutation is ever attempted (ADR SS16).
      const errorMessage = error instanceof Error ? error.message : 'Request failed.';
      setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'error' }));
      setLifecycleProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      markChatDecisionHydrationUncertainAfterClaimFailure();
      return;
    }

    if (record.decision !== 'approved') {
      // A concurrent Reject already won this message's decision -- the
      // mutation endpoint must never be called (ADR SS7.2 step 5, SS16
      // 'conflict').
      setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'conflict' }));
      setLifecycleProposalConflict((current) => ({ ...current, [message.id]: record.decision }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      Diagnostics.log({
        category: 'INFO',
        component: 'WorkspaceUpdateProposal',
        action: 'WORKSPACE_PROPOSAL_DECISION_CONFLICT',
        reason: 'persisted_decision_mismatch',
        message: 'Workspace update proposal already decided elsewhere',
        details: {
          projectId: selectedProject.id,
          targetField: proposal.targetField,
          persistedDecision: record.decision,
        },
      });
      return;
    }

    await applyLifecycleProposalMutation(message, proposal);
  }

  // Decision Episode Completion Phase 1 (ADR SS9, SS13.1): in-session
  // "Retry applying" -- calls only the mutation endpoint, never the
  // decision endpoint again. The decision is already immutably
  // "approved"; re-claiming it cannot change that and would only be
  // unnecessary network overhead (ADR SS13.1).
  async function retryApplyLifecycleProposal(message: Message) {
    const proposal = parseWorkspaceUpdateProposal(message);
    if (proposal?.proposalType !== 'lifecycle_field_update') return;
    setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    await applyLifecycleProposalMutation(message, proposal);
  }

  // Decision Episode Completion Phase 1 (ADR SS7.2, SS13.2): Reject's
  // entire effect is this claim -- the lifecycle mutation endpoint is
  // never called, unconditionally, in any branch.
  async function rejectLifecycleProposal(message: Message, proposal: LifecycleFieldUpdateProposal) {
    if (!selectedProject || !selectedWorkspace) return;

    setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    setLifecycleProposalError((current) => {
      if (!(message.id in current)) return current;
      const next = { ...current };
      delete next[message.id];
      return next;
    });

    let record: WorkspaceUpdateProposalDecisionRecord;
    try {
      record = await recordWorkspaceUpdateProposalDecision({
        project_id: selectedProject.id,
        workspace_id: selectedWorkspace.id,
        proposal_type: 'lifecycle_field_update',
        target_type: 'lifecycle_field',
        target_id: null,
        target_field: proposal.targetField,
        artifact_id: null,
        previous_value: normalizeLifecycle(selectedProject.lifecycle).architecture_notes,
        applied_value: null,
        reason: proposal.reason,
        chat_id: selectedChatId,
        message_id: message.id,
        decision: 'rejected',
      });
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : 'Request failed.';
      setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'error' }));
      setLifecycleProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      markChatDecisionHydrationUncertainAfterClaimFailure();
      return;
    }

    if (record.decision === 'rejected') {
      setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'rejected' }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      return;
    }

    // A concurrent Approve already won -- must never be displayed as
    // rejected (ADR SS13.2).
    setLifecycleProposalStatus((current) => ({ ...current, [message.id]: 'conflict' }));
    setLifecycleProposalConflict((current) => ({ ...current, [message.id]: record.decision }));
    setDismissedActionMessageIds((current) => new Set(current).add(message.id));
  }

  function openCreateMilestoneModal() {
    if (!selectedProject) return;
    setMilestoneForm(emptyMilestoneForm);
    setMilestoneCreateError('');
    setIsMilestoneCreateModalOpen(true);
    Diagnostics.log({
      category: 'UI',
      component: 'ProjectLifecycle',
      action: 'MILESTONE_CREATE_FORM_OPENED',
      reason: 'user_click',
      message: 'MILESTONE_CREATE_FORM_OPENED',
      details: { projectId: selectedProject.id },
    });
  }

  function closeCreateMilestoneModal() {
    if (isCreatingMilestone) return;
    setIsMilestoneCreateModalOpen(false);
    setMilestoneForm(emptyMilestoneForm);
    setMilestoneCreateError('');
  }

  // Milestone Creation Confirmation Flow: the only mutation path for
  // milestone creation, now gated behind an explicit Save inside
  // AddMilestoneModal instead of firing on "+ Add Milestone" itself.
  // Title is required client-side (mirroring renameProject()'s own
  // pre-request validation) purely to keep the modal from ever submitting
  // an empty draft -- the backend's existing "Untitled milestone" fallback
  // (CreateMilestoneRequest / ProjectStore.create_milestone()) is
  // unchanged and still applies to any other caller.
  async function createMilestone() {
    if (!selectedProject) return;

    if (!milestoneForm.title.trim()) {
      setMilestoneCreateError('Title is required.');
      return;
    }

    setIsCreatingMilestone(true);
    setMilestoneCreateError('');
    try {
      const response = await fetch(`${apiBase}/api/projects/${selectedProject.id}/milestones`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(milestoneForm),
      });
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'MILESTONE_CREATE_FAILED',
          reason: 'api_response',
          message: 'MILESTONE_CREATE_FAILED',
          details: { projectId: selectedProject.id, status: response.status },
        });
        throw new Error(`Request failed with status ${response.status}`);
      }

      const data = await response.json();
      const project = updateProjectState(data.project as Project);
      const milestone = project.lifecycle.milestones[project.lifecycle.milestones.length - 1];
      setMilestoneForm(emptyMilestoneForm);
      setIsMilestoneCreateModalOpen(false);
      Diagnostics.log({
        category: 'INFO',
        component: 'ProjectLifecycle',
        action: 'MILESTONE_CREATED',
        reason: 'api_response',
        message: 'MILESTONE_CREATED',
        details: { projectId: project.id, milestoneId: milestone?.id ?? '', title: milestone?.title ?? '' },
      });
    } catch (error) {
      // Modal stays open and milestoneForm is left untouched on failure --
      // the user's entered values must survive a failed attempt so Save
      // can simply be retried, matching TargetServerModal's own recovery
      // behavior.
      const message = error instanceof Error ? error.message : 'Request failed.';
      setMilestoneCreateError(message);
    } finally {
      setIsCreatingMilestone(false);
    }
  }

  async function saveMilestone(milestoneId: string) {
    if (!selectedProject) return;

    const form = milestoneForms[milestoneId];
    if (!form) return;

    try {
      const response = await fetch(`${apiBase}/api/projects/${selectedProject.id}/milestones/${milestoneId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(form),
      });
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'MILESTONE_UPDATE_FAILED',
          reason: 'api_response',
          message: 'MILESTONE_UPDATE_FAILED',
          details: { projectId: selectedProject.id, milestoneId, status: response.status },
        });
        throw new Error(`Request failed with status ${response.status}`);
      }

      const data = await response.json();
      const project = updateProjectState(data.project as Project);
      // Implementation Review Finding 1: this milestone's draft was just
      // confirmed saved -- stop protecting it from the resync effect.
      milestoneFormsDirtyIdsRef.current.delete(milestoneId);
      const milestone = project.lifecycle.milestones.find((item) => item.id === milestoneId);
      Diagnostics.log({
        category: 'INFO',
        component: 'ProjectLifecycle',
        action: 'MILESTONE_UPDATED',
        reason: 'api_response',
        message: 'MILESTONE_UPDATED',
        details: { projectId: project.id, milestoneId, title: milestone?.title ?? '', status: milestone?.status ?? '' },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Request failed.';
      setLogs((current) => [...current, message]);
    }
  }

  function requestMilestoneDelete(milestone: ProjectMilestone) {
    setPendingMilestoneDelete(milestone);
    setMilestoneDeleteError('');
  }

  function cancelMilestoneDelete() {
    if (isDeletingMilestone) return;
    setPendingMilestoneDelete(undefined);
    setMilestoneDeleteError('');
  }

  async function deleteMilestone() {
    if (!selectedProject || !pendingMilestoneDelete) return;

    setIsDeletingMilestone(true);
    setMilestoneDeleteError('');
    try {
      const response = await fetch(
        `${apiBase}/api/projects/${encodeURIComponent(selectedProject.id)}/milestones/${encodeURIComponent(pendingMilestoneDelete.id)}`,
        { method: 'DELETE' },
      );
      if (!response.ok) {
        const data = (await response.json().catch(() => null)) as { detail?: string } | null;
        setMilestoneDeleteError(data?.detail || `Request failed with status ${response.status}`);
        return;
      }

      const data = (await response.json()) as { project: Project };
      const deletedMilestoneId = pendingMilestoneDelete.id;
      const project = updateProjectState(data.project);
      // Implementation Review Finding 1: nothing left to protect a draft
      // for once the milestone itself is gone.
      milestoneFormsDirtyIdsRef.current.delete(deletedMilestoneId);
      setPendingMilestoneDelete(undefined);
      setArtifactMilestoneLinks((current) =>
        Object.fromEntries(
          Object.entries(current).filter(([, link]) => link.milestone_id !== deletedMilestoneId),
        ),
      );
      Diagnostics.log({
        category: 'INFO',
        component: 'ProjectLifecycle',
        action: 'MILESTONE_DELETED',
        reason: 'api_response',
        message: 'MILESTONE_DELETED',
        details: { projectId: project.id, milestoneId: deletedMilestoneId },
      });
    } catch (error) {
      setMilestoneDeleteError(error instanceof Error ? error.message : 'Request failed.');
    } finally {
      setIsDeletingMilestone(false);
    }
  }

  // Durable Decision Hydration Phase 1 (ADR SS16.4, SS14): Phase B --
  // atomic local state application. Only ever called with a plan SS16.2
  // Phase A already fully validated (no partial-plan callers exist).
  // Precedence (ADR SS14 rules A-D): a message.id already carrying a
  // 'pending'/'approved'/'rejected'/'conflict'/'mutation_failed' status is
  // never overwritten -- only an absent key or a stale 'error' is.
  // Functional updaters are required, not a closure-captured status
  // value, so a live claim that started after this hydration fetch began
  // is still correctly seen as authoritative (React always invokes a
  // functional updater against the true latest state at commit time).
  //
  // Corrected (independent implementation review, MEDIUM 7): each of the
  // four setState calls below is fully self-contained -- none reads or
  // mutates a value produced by another updater. The prior revision
  // populated a plain `Set` inside the artifact-status updater for the
  // artifact-selection updater to read, relying on React invoking
  // updaters registered in the same tick in call order; that is not a
  // documented guarantee this codebase should depend on. The corrected
  // design instead observes that `artifactMilestoneLinkSelection` carries
  // no authority of its own: `isSettled` (which hides ActionPanel, ADR
  // SS4 fact 10) is driven exclusively by the *status* maps below, never
  // by the selection map. The selection map is therefore written
  // unconditionally for every artifact_milestone_link plan item, using
  // only its own fresh `current` snapshot -- overwriting an unsent local
  // selection with the durable Artifact id is exactly the precedence
  // Multi-Artifact Selection ADR SS7.4 already establishes ("durable
  // identity, not selector visibility, is the actual correctness
  // authority"), and it can never redirect an in-flight or already-settled
  // claim, since those capture their own target explicitly at claim time
  // and never re-read this map afterward.
  function applyWorkspaceUpdateProposalHydrationPlan(plan: WorkspaceUpdateProposalHydrationPlanItem[]): void {
    // A message.id is eligible for a status write exactly when it
    // currently carries no status at all, or carries only 'error' (never
    // an authoritative disposition, ADR SS14 rule C) -- once eligible,
    // the value to write is always the plan's own decision, never
    // conditionally re-compared against the (necessarily different)
    // existing value.
    const isEligible = (existing: WorkspaceUpdateProposalStatus | undefined): boolean =>
      existing === undefined || existing === 'error';

    setLifecycleProposalStatus((current) => {
      let next = current;
      for (const item of plan) {
        if (item.proposalType !== 'lifecycle_field_update') continue;
        if (!isEligible(next[item.messageId])) continue;
        next = { ...next, [item.messageId]: item.decision };
      }
      return next;
    });

    setMilestoneStatusUpdateProposalStatus((current) => {
      let next = current;
      for (const item of plan) {
        if (item.proposalType !== 'milestone_status_update') continue;
        if (!isEligible(next[item.messageId])) continue;
        next = { ...next, [item.messageId]: item.decision };
      }
      return next;
    });

    // Corrected (final independent review: first round MEDIUM 3, second
    // and third round HIGH): status and selection for
    // artifact_milestone_link items are two separate setState calls
    // (different pieces of state), but they must accept or reject each
    // plan item as one atomic decision, computed from the *authoritative
    // latest live status* -- never a value that could lag behind a live
    // pending/terminal transition dispatched moments earlier. Computing
    // this set once, up front, by reading artifactMilestoneProposalStatusRef
    // directly (see that ref's own comment -- every writer now assigns it
    // synchronously, at wrapper-invocation time, never inside a queued
    // React updater) and using the identical frozen result inside both
    // calls below guarantees they can never diverge, and that a delayed
    // hydration response can never overwrite a newer live transition.
    // applyArtifactMilestoneProposalStatus() itself now performs no
    // React-updater side effect at all (it computes `next` synchronously
    // and passes the plain value to setState); the sibling
    // setArtifactMilestoneLinkSelection call remains a pure functional
    // updater reading only its own `current` parameter, so neither call
    // depends on, or is coupled to, the other's invocation order.
    const eligibleArtifactMessageIds = new Set(
      plan
        .filter((item) => item.proposalType === 'artifact_milestone_link')
        .filter((item) => isEligible(artifactMilestoneProposalStatusRef.current[item.messageId]))
        .map((item) => item.messageId),
    );

    applyArtifactMilestoneProposalStatus((current) => {
      let next = current;
      for (const item of plan) {
        if (item.proposalType !== 'artifact_milestone_link') continue;
        if (!eligibleArtifactMessageIds.has(item.messageId)) continue;
        next = { ...next, [item.messageId]: item.decision };
      }
      return next;
    });

    setArtifactMilestoneLinkSelection((current) => {
      let next = current;
      for (const item of plan) {
        if (item.proposalType !== 'artifact_milestone_link' || !item.artifactId) continue;
        if (!eligibleArtifactMessageIds.has(item.messageId)) continue;
        if (next[item.messageId] === item.artifactId) continue;
        next = { ...next, [item.messageId]: item.artifactId };
      }
      return next;
    });
  }

  // Durable Decision Hydration Phase 1 (independent implementation
  // review, HIGH 2). A live claim POST that fails at the request level
  // (network error, timeout, or any non-2xx the shared
  // recordWorkspaceUpdateProposalDecision() helper surfaces as a thrown
  // Error) leaves the frontend's knowledge of *this message's* durable
  // disposition genuinely uncertain -- the request may never have
  // reached the server, or the server may have already durably committed
  // it while only the response was lost in transit. Marking only this
  // one message locally 'error' is not sufficient: `wouldBeActionableIfReady`
  // treats 'error' as freely re-actionable (ADR SS14 rule C, correctly,
  // for a claim that is known never to have been attempted), which would
  // let the user press Approve again -- and a second claim for an
  // already-durably-approved message replays the mutation (ADR SS13,
  // SS4 fact 17). Re-gating the *whole* Chat behind `durableDecisionsReady`
  // closes this: every proposal card's Approve/Reject becomes disabled
  // again until an explicit, read-only Retry (SS23) re-confirms the true
  // durable state first. This does not touch the per-message 'error'
  // status itself (still shown, still informative) -- it only revokes
  // the Chat-wide permission to act until re-hydration completes.
  function markChatDecisionHydrationUncertainAfterClaimFailure(): void {
    chatDecisionHydrationReadyScopeRef.current = null;
    setChatDecisionHydrationStatus({ kind: 'failed', reason: 'network' });
  }

  // Durable Decision Hydration Phase 1 (ADR SS23): manual, read-only retry
  // -- re-attempts only the hydration fetch for the currently active
  // Chat, never a full loadChatMessages() reload (never touches
  // setMessages()/setIsLoadingMessages(), so the transcript never
  // blanks/re-renders) and never a decision POST or mutation. No-op if no
  // Chat is actually selected. Independently re-fetches messages into a
  // local `currentLoadMessages` constant -- exactly like
  // loadChatMessages()'s own SS10.1 contract -- rather than reading React
  // `messages` state, so this function needs no special-case reasoning
  // to satisfy the same "never validate against React messages state"
  // rule (ADR SS36) that governs every other part of the hydration flow.
  async function retryChatDecisionHydration(): Promise<void> {
    if (!selectedChatId || !selectedProject || !selectedWorkspace) return;
    const projectId = selectedProject.id;
    const workspaceId = selectedWorkspace.id;
    const chatId = selectedChatId;
    const hydrationToken = ++workspaceUpdateProposalHydrationRequestTokenRef.current;
    // Durable Decision Hydration Phase 1 (independent implementation
    // review, HIGH 1): mirrors loadChatMessages()'s own scope check --
    // required here too, since Retry is itself an async, awaitable action
    // that must not apply a result for a Chat the user has since left.
    const isHydrationStillCurrent = (): boolean =>
      hydrationToken === workspaceUpdateProposalHydrationRequestTokenRef.current &&
      selectedChatScopeRef.current.chatId === chatId &&
      selectedChatScopeRef.current.projectId === projectId &&
      selectedChatScopeRef.current.workspaceId === workspaceId;
    chatDecisionHydrationReadyScopeRef.current = null;
    setChatDecisionHydrationStatus({ kind: 'loading' });

    // Durable Decision Hydration Phase 1 (independent implementation
    // review, HIGH 3): the entire retry body is one try/catch -- an
    // unexpected exception (including from classification) must only ever
    // resolve to a 'failed' hydration state, never propagate and leave
    // this function's own local state inconsistent.
    try {
      const messagesResponse = await fetch(`${apiBase}/api/chats/${chatId}/messages`);
      if (!messagesResponse.ok) {
        if (isHydrationStillCurrent()) {
          setChatDecisionHydrationStatus({
            kind: 'failed',
            reason: messagesResponse.status === 404 ? 'ownership' : 'server_error',
          });
        }
        return;
      }
      const data = (await messagesResponse.json()) as { messages: StoredChatMessage[] };
      const currentLoadMessages: Message[] = data.messages.map((message) => ({
        id: message.id,
        role: message.role,
        content: message.content,
        status: 'complete',
        attachments: message.attachments ?? [],
        actionable: message.actionable === true,
        artifacts: message.artifacts ?? [],
        tool_invocations: message.tool_invocations ?? [],
      }));
      if (!isHydrationStillCurrent()) return;

      const fetchResult = await fetchWorkspaceUpdateProposalDecisionsForChat({ projectId, workspaceId, chatId });
      if (!isHydrationStillCurrent()) return;
      if (fetchResult.kind === 'failed') {
        setChatDecisionHydrationStatus({ kind: 'failed', reason: fetchResult.reason });
        Diagnostics.log({
          category: 'ERROR',
          component: 'WorkspaceUpdateProposalHydration',
          action: 'WORKSPACE_UPDATE_PROPOSAL_HYDRATION_RETRY_FAILED',
          reason: 'api_response',
          message: 'Workspace Update Proposal decision hydration retry failed',
          details: { projectId, workspaceId, chatId, failureReason: fetchResult.reason },
        });
        return;
      }
      const planResult = buildWorkspaceUpdateProposalHydrationPlan(
        fetchResult.records,
        currentLoadMessages,
        projectId,
        workspaceId,
        chatId,
      );
      if (!isHydrationStillCurrent()) return;
      if (planResult.kind === 'malformed') {
        setChatDecisionHydrationStatus({ kind: 'failed', reason: 'malformed' });
        Diagnostics.log({
          category: 'ERROR',
          component: 'WorkspaceUpdateProposalHydration',
          action: 'WORKSPACE_UPDATE_PROPOSAL_HYDRATION_MALFORMED',
          reason: 'api_response',
          message: 'Workspace Update Proposal decision hydration found a semantic-invalid record on retry',
          details: { projectId, workspaceId, chatId },
        });
        return;
      }
      applyWorkspaceUpdateProposalHydrationPlan(planResult.plan);
      setChatDecisionHydrationStatus({ kind: 'ready' });
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : 'Unknown error.';
      if (isHydrationStillCurrent()) {
        setChatDecisionHydrationStatus({ kind: 'failed', reason: 'network' });
      }
      Diagnostics.log({
        category: 'ERROR',
        component: 'WorkspaceUpdateProposalHydration',
        action: 'WORKSPACE_UPDATE_PROPOSAL_HYDRATION_UNEXPECTED_ERROR',
        reason: 'exception',
        message: 'Workspace Update Proposal decision hydration retry raised an unexpected error',
        details: { projectId, workspaceId, chatId, error: errorMessage },
      });
    }
  }

  async function selectChat(chat: ChatSummary) {
    if (editingChatId) return;

    setOpenChatMenuId('');
    resetRunDeviceSelection();
    setSelectedChatId(chat.id);
    // A pending Artifact Input selection must never be silently carried
    // into a different Chat context.
    setPendingArtifactInputs([]);
    setArtifactInputWarning('');
    Diagnostics.log({
      category: 'CHAT',
      component: 'Sidebar',
      action: 'SELECT_CHAT',
      reason: 'user_click',
      message: 'Select chat',
      details: { chatId: chat.id, title: chat.title },
    });
    await loadChatMessages(chat.id);
  }

  async function loadChatMessages(
    chatId: string,
    options: {
      showLoadingState?: boolean;
      hydrateDurableDecisions?: boolean;
      backgroundRefresh?: boolean;
      // blocker 2: an active-UI scope generation captured by the caller
      // when its async work began. When supplied, a backgroundRefresh
      // application also requires this to still equal
      // uiScopeGenerationRef.current -- catching the React tick between a
      // selection transition and selectedChatScopeRef being updated.
      expectedUiScopeGeneration?: number;
    } = {},
  ): Promise<{ ok: boolean; superseded: boolean }> {
    // showLoadingState defaults to true for an actual chat switch (sidebar
    // click, restored session), where blanking to the loading hero is
    // expected. sendPrompt() passes false when refreshing the chat that is
    // already active and displayed, so the just-completed exchange stays on
    // screen instead of flickering to an empty/"no chat" state mid-refresh.
    const showLoadingState = options.showLoadingState ?? true;
    // PEO Enforcement Foundation ADR Amendment 1 (SS5.26a), Implementation
    // Review blockers 1 & 2: a long-lived background transcript refresh
    // (waitForChatRun()'s approval-boundary hydration, the reload-path
    // paused-run poll, post-Approve/Reject refresh). When true:
    //   - the fetched transcript is applied to `messages` ONLY while this
    //     Chat + its Project/Workspace scope is still the selected one, so a
    //     stale response can never replace the transcript of a Chat the
    //     operator has since switched to (blocker 2);
    //   - a fetch failure is silent (no "Failed to load chat" placeholder
    //     replacing an otherwise-fine transcript) and is reported to the
    //     caller via the returned `ok:false`, so the caller can retry at
    //     the existing polling cadence instead of latching a one-time
    //     "hydrated" flag on a mere attempt (blocker 1).
    // Every ordinary call site omits this and behaves exactly as before.
    const backgroundRefresh = options.backgroundRefresh ?? false;
    // Durable Decision Hydration Phase 1 (ADR SS10, MEDIUM 1 correction):
    // an independent, explicit domain trigger -- showLoadingState remains
    // presentation-only. Defaults to true (mirroring showLoadingState's own
    // default) so the two ordinary chat-load call sites (session restore,
    // selectChat()) need no change; the two post-send background-refresh
    // call sites explicitly pass false, since local decision state is
    // already current from this same session.
    const hydrateDurableDecisions = options.hydrateDurableDecisions ?? true;
    if (showLoadingState) {
      setIsLoadingMessages(true);
      setMessages([]);
    }
    setLogs([]);

    // Durable Decision Hydration Phase 1 (independent implementation
    // review, HIGH 1): captured once; every later check compares against
    // selectedChatScopeRef.current (the true current selection) rather
    // than this closure or the shared token alone -- see that ref's own
    // comment for why both are required together.
    const capturedProjectId = selectedProject?.id ?? null;
    const capturedWorkspaceId = selectedWorkspace?.id ?? null;
    // Shared with isHydrationStillCurrent() below and used on its own to
    // guard a backgroundRefresh transcript application (blocker 2). The
    // generation clause is inert for ordinary loads (they pass no
    // expectedUiScopeGeneration) and, for background refreshes, fails
    // synchronously the instant the operator starts navigating away.
    const isChatScopeStillCurrent = (): boolean =>
      (options.expectedUiScopeGeneration === undefined ||
        options.expectedUiScopeGeneration === uiScopeGenerationRef.current) &&
      selectedChatScopeRef.current.chatId === chatId &&
      selectedChatScopeRef.current.projectId === (capturedProjectId ?? '') &&
      selectedChatScopeRef.current.workspaceId === (capturedWorkspaceId ?? '');
    const hydrationToken = hydrateDurableDecisions ? ++workspaceUpdateProposalHydrationRequestTokenRef.current : null;
    const isHydrationStillCurrent = (): boolean =>
      hydrationToken !== null &&
      hydrationToken === workspaceUpdateProposalHydrationRequestTokenRef.current &&
      isChatScopeStillCurrent();
    if (hydrationToken !== null) {
      chatDecisionHydrationReadyScopeRef.current = null;
      setChatDecisionHydrationStatus({ kind: 'loading' });
    }

    try {
      const response = await fetch(`${apiBase}/api/chats/${chatId}/messages`);
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'LOAD_CHAT_MESSAGES_FAILED',
          reason: 'api_response',
          message: 'Failed to load chat messages',
          details: { chatId, status: response.status },
        });
        throw new Error(`Request failed with status ${response.status}`);
      }

      // Durable Decision Hydration Phase 1 (ADR SS10.1, second Codex
      // review HIGH correction): bound to a local constant *before*
      // setMessages() -- every part of hydration below reads only this
      // constant, never the React `messages` state variable, which
      // setMessages() does not make synchronously visible within this
      // same call.
      const data = (await response.json()) as { messages: StoredChatMessage[] };
      const currentLoadMessages: Message[] = data.messages.map((message) => ({
        id: message.id,
        role: message.role,
        content: message.content,
        status: 'complete',
        attachments: message.attachments ?? [],
        actionable: message.actionable === true,
        artifacts: message.artifacts ?? [],
        tool_invocations: message.tool_invocations ?? [],
      }));
      if (backgroundRefresh && !isChatScopeStillCurrent()) {
        // blocker 2: the operator switched Chat while this refresh was in
        // flight -- discard the stale result rather than replace the
        // now-visible Chat's transcript. Not a failure: the fetch worked.
        return { ok: true, superseded: true };
      }
      setMessages(currentLoadMessages);

      if (hydrationToken !== null) {
        // Durable Decision Hydration Phase 1 (independent implementation
        // review, HIGH 3): isolated from the messages-loading try/catch
        // above -- an unexpected exception anywhere in classification or
        // projection must never fall through to the outer catch, which
        // would replace the transcript just set above with a generic
        // system error message. Any failure here maps only to a 'failed'
        // hydration state; the already-correct transcript is untouched.
        try {
          if (capturedProjectId === null || capturedWorkspaceId === null) {
            // Defensive only -- every hydrateDurableDecisions:true call
            // site (session restore, selectChat()) only runs once a
            // Workspace is already selected. Cannot scope the request
            // without both ids; treat as an unknown/failed state, never a
            // silent 'ready'.
            if (isHydrationStillCurrent()) {
              setChatDecisionHydrationStatus({ kind: 'failed', reason: 'ownership' });
            }
          } else {
            const fetchResult = await fetchWorkspaceUpdateProposalDecisionsForChat({
              projectId: capturedProjectId,
              workspaceId: capturedWorkspaceId,
              chatId,
            });
            if (isHydrationStillCurrent()) {
              if (fetchResult.kind === 'failed') {
                setChatDecisionHydrationStatus({ kind: 'failed', reason: fetchResult.reason });
                Diagnostics.log({
                  category: 'ERROR',
                  component: 'WorkspaceUpdateProposalHydration',
                  action: 'WORKSPACE_UPDATE_PROPOSAL_HYDRATION_FAILED',
                  reason: 'api_response',
                  message: 'Workspace Update Proposal decision hydration failed',
                  details: { projectId: capturedProjectId, workspaceId: capturedWorkspaceId, chatId, failureReason: fetchResult.reason },
                });
              } else {
                const planResult = buildWorkspaceUpdateProposalHydrationPlan(
                  fetchResult.records,
                  currentLoadMessages,
                  capturedProjectId,
                  capturedWorkspaceId,
                  chatId,
                );
                if (isHydrationStillCurrent()) {
                  if (planResult.kind === 'malformed') {
                    setChatDecisionHydrationStatus({ kind: 'failed', reason: 'malformed' });
                    Diagnostics.log({
                      category: 'ERROR',
                      component: 'WorkspaceUpdateProposalHydration',
                      action: 'WORKSPACE_UPDATE_PROPOSAL_HYDRATION_MALFORMED',
                      reason: 'api_response',
                      message: 'Workspace Update Proposal decision hydration found a semantic-invalid record',
                      details: { projectId: capturedProjectId, workspaceId: capturedWorkspaceId, chatId },
                    });
                  } else {
                    applyWorkspaceUpdateProposalHydrationPlan(planResult.plan);
                    setChatDecisionHydrationStatus({ kind: 'ready' });
                  }
                }
              }
            }
          }
        } catch (hydrationError) {
          const hydrationErrorMessage = hydrationError instanceof Error ? hydrationError.message : 'Unknown error.';
          if (isHydrationStillCurrent()) {
            setChatDecisionHydrationStatus({ kind: 'failed', reason: 'malformed' });
          }
          Diagnostics.log({
            category: 'ERROR',
            component: 'WorkspaceUpdateProposalHydration',
            action: 'WORKSPACE_UPDATE_PROPOSAL_HYDRATION_UNEXPECTED_ERROR',
            reason: 'exception',
            message: 'Workspace Update Proposal decision hydration raised an unexpected error',
            details: { projectId: capturedProjectId, workspaceId: capturedWorkspaceId, chatId, error: hydrationErrorMessage },
          });
        }
      }
      return { ok: true, superseded: false };
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Request failed.';
      if (!backgroundRefresh) {
        setMessages([
          {
            id: createId(),
            role: 'system',
            content: `Failed to load chat: ${message}`,
            status: 'error',
          },
        ]);
        setLogs((current) => [...current, message]);
      }
      // Durable Decision Hydration Phase 1 (ADR SS10.1): the messages
      // fetch itself failed -- there is no currentLoadMessages to
      // hydrate against. Not a hydration-specific failure; reset to
      // 'idle' rather than claim a Chat-scoped outcome for a Chat that
      // never actually loaded.
      if (isHydrationStillCurrent()) {
        setChatDecisionHydrationStatus({ kind: 'idle' });
      }
      // blocker 1: report the transient failure so a backgroundRefresh
      // caller can retry at the existing cadence instead of latching a
      // one-time "hydrated" flag on a mere attempt.
      return { ok: false, superseded: false };
    } finally {
      if (showLoadingState) setIsLoadingMessages(false);
    }
  }

  function startEditingChat(chat: ChatSummary) {
    setOpenChatMenuId('');
    setEditingChatId(chat.id);
    setEditingChatTitle(chat.title);
    Diagnostics.log({
      category: 'CHAT',
      component: 'Sidebar',
      action: 'START_RENAME_CHAT',
      reason: 'user_click',
      message: 'Start rename chat',
      details: { chatId: chat.id, title: chat.title },
    });
  }

  function cancelEditingChat() {
    setEditingChatId('');
    setEditingChatTitle('');
  }

  async function saveEditingChat() {
    if (!editingChatId) return;

    const chatId = editingChatId;
    const nextTitle = editingChatTitle.trim() || 'New chat';
    cancelEditingChat();

    try {
      const response = await fetch(`${apiBase}/api/chats/${chatId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title: nextTitle }),
      });
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'RENAME_CHAT_FAILED',
          reason: 'api_response',
          message: 'Failed to rename chat',
          details: { chatId, status: response.status },
        });
        throw new Error(`Request failed with status ${response.status}`);
      }

      const data = await response.json();
      const updatedChat = data.chat as ChatSummary;
      setChats((current) => current.map((chat) => (chat.id === updatedChat.id ? updatedChat : chat)));
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'RENAME_CHAT_COMPLETED',
        reason: 'api_response',
        message: 'Rename chat completed',
        details: { chatId, title: updatedChat.title },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Request failed.';
      setLogs((current) => [...current, message]);
      if (selectedProject && selectedWorkspace) void loadChats(selectedProject.id, selectedWorkspace.id);
    }
  }

  function requestDeleteChat(chat: ChatSummary) {
    setOpenChatMenuId('');
    setChatPendingDelete(chat);
    Diagnostics.log({
      category: 'CHAT',
      component: 'Sidebar',
      action: 'DELETE_CHAT_REQUESTED',
      reason: 'user_click',
      message: 'DELETE_CHAT_REQUESTED',
      details: { chatId: chat.id, title: chat.title },
    });
  }

  async function confirmDeleteChat() {
    if (!chatPendingDelete) return;

    const chat = chatPendingDelete;
    const nextChats = chats.filter((item) => item.id !== chat.id);
    const deletedActiveChat = selectedChatId === chat.id;
    setChatPendingDelete(undefined);

    try {
      const response = await fetch(`${apiBase}/api/chats/${chat.id}`, {
        method: 'DELETE',
      });
      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'DELETE_CHAT_FAILED',
          reason: 'api_response',
          message: 'DELETE_CHAT_FAILED',
          details: { chatId: chat.id, status: response.status },
        });
        throw new Error(`Request failed with status ${response.status}`);
      }

      setChats(nextChats);
      setRunErrorsByChatId((current) => removeRunError(current, chat.id));
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'DELETE_CHAT_COMPLETED',
        reason: 'api_response',
        message: 'DELETE_CHAT_COMPLETED',
        details: { chatId: chat.id, deletedActiveChat, remainingChats: nextChats.length },
      });

      if (!deletedActiveChat) {
        return;
      }

      if (nextChats.length === 0) {
        invalidateUiScope();
        restoredChatIdRef.current = '';
        setSelectedChatId('');
        setMessages([]);
        setIsLoadingMessages(false);
        // No chat remains, so there is nothing for the Agent selector to be
        // fixed to. Reset the draft agent choice too, otherwise it would
        // keep showing whatever agent happened to be picked earlier (or
        // the loadAgents() default) instead of a clean "Select agent..."
        // state, and a subsequent send would silently persist that stale
        // choice instead of the user's next explicit pick.
        setNextChatAgentId('');
        Diagnostics.log({
          category: 'STATE',
          component: 'ChatService',
          action: 'CLEAR_SELECTED_CHAT_AFTER_LAST_DELETE',
          reason: 'fallback',
          message: 'CLEAR_SELECTED_CHAT_AFTER_LAST_DELETE',
          details: { deletedChatId: chat.id },
        });
        Diagnostics.log({
          category: 'CHAT',
          component: 'ChatService',
          action: 'SKIP_AUTO_CREATE_AFTER_LAST_DELETE',
          reason: 'fallback',
          message: 'SKIP_AUTO_CREATE_AFTER_LAST_DELETE',
          details: { deletedChatId: chat.id },
        });
        return;
      }

      const deletedIndex = chats.findIndex((item) => item.id === chat.id);
      const nextChat = nextChats[Math.min(deletedIndex, nextChats.length - 1)];
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'SELECT_NEXT_CHAT_AFTER_DELETE',
        reason: 'fallback',
        message: 'SELECT_NEXT_CHAT_AFTER_DELETE',
        details: {
          deletedChatId: chat.id,
          nextChatId: nextChat.id,
        },
      });
      await selectChat(nextChat);
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Request failed.';
      setLogs((current) => [...current, message]);
      if (selectedProject && selectedWorkspace) void loadChats(selectedProject.id, selectedWorkspace.id);
    }
  }

  function handleActionPanelAction(action: ActionPanelAction, message: Message) {
    if (action === 'cancel') {
      // Decision Episode Completion Phase 1 (ADR SS7.2, SS13.2, SS16):
      // Reject now durably claims decision="rejected" and never mutates
      // Workspace-owned state. The message must never be added to
      // dismissedActionMessageIds before a successful claim response is
      // read -- each reject*Proposal() function owns its own dismissal
      // timing (only on 'rejected' or 'conflict', never on 'error').
      const proposal = parseWorkspaceUpdateProposal(message);
      if (proposal?.proposalType === 'lifecycle_field_update') {
        void rejectLifecycleProposal(message, proposal);
        return;
      }
      if (proposal?.proposalType === 'artifact_milestone_link') {
        void rejectArtifactMilestoneLinkProposal(message, proposal);
        return;
      }
      if (proposal?.proposalType === 'milestone_status_update') {
        void rejectMilestoneStatusUpdateProposal(message, proposal);
        return;
      }
      // Non-WUP actionable message (e.g. a Plan card): local dismissal
      // only, unchanged from before this ADR.
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      return;
    }

    if (action === 'approve') {
      const proposal = parseWorkspaceUpdateProposal(message);
      if (proposal?.proposalType === 'lifecycle_field_update') {
        void approveWorkspaceUpdateProposal(message, proposal);
      } else if (proposal?.proposalType === 'artifact_milestone_link') {
        void approveArtifactMilestoneLinkProposal(message, proposal);
      } else if (proposal?.proposalType === 'milestone_status_update') {
        void approveMilestoneStatusUpdateProposal(message, proposal);
      }
      return;
    }

    // Workflow actions will be wired when planning and execution modes are introduced.
  }

  // Fullscreen is a pure layout toggle, shared by both Workspace surfaces
  // (Chat's own former "Full screen"/"Exit focus" and Runtime's
  // Expand/Collapse both read and write this same flag). It must never
  // touch Runtime session lifecycle: changing layout does not start, stop,
  // or reset a Runtime session.
  function setWorkspaceFullscreen(nextFullscreen: boolean) {
    setIsWorkspaceFullscreen(nextFullscreen);
    Diagnostics.log({
      category: 'UI',
      component: 'Workspace',
      action: nextFullscreen ? 'WORKSPACE_FULLSCREEN_ENABLED' : 'WORKSPACE_FULLSCREEN_DISABLED',
      reason: 'user_click',
      message: nextFullscreen ? 'WORKSPACE_FULLSCREEN_ENABLED' : 'WORKSPACE_FULLSCREEN_DISABLED',
      details: { activeWorkspaceView },
    });
  }

  // The single switch between the two equal Workspace surfaces. Switching
  // always resets to the normal (non-fullscreen) layout for whichever
  // surface is now active, so a fullscreen flag left over from the surface
  // you just left can never make the new surface appear already
  // "Expanded"/"Full screen" without the user asking for that. This is a
  // pure view/layout change: it never starts, stops, or otherwise touches
  // the Runtime session — Start/Stop remain the only explicit lifecycle
  // actions.
  function toggleWorkspaceView() {
    const nextView = activeWorkspaceView === 'chat' ? 'runtime' : 'chat';
    setActiveWorkspaceView(nextView);
    setIsWorkspaceFullscreen(false);
    Diagnostics.log({
      category: 'UI',
      component: 'Workspace',
      action: 'WORKSPACE_VIEW_CHANGED',
      reason: 'user_click',
      message: 'WORKSPACE_VIEW_CHANGED',
      details: { from: activeWorkspaceView, to: nextView },
    });
  }

  function closeTerminalSocket() {
    const socket = terminalSocketRef.current;
    if (socket) {
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      socket.close();
      terminalSocketRef.current = null;
    }
  }

  // xterm.js is only a renderer here: it writes bytes it receives and sends
  // back bytes the user types. It never creates, starts, or terminates a
  // Runtime session, and never reads which agent/provider is behind it.
  function disposeTerminal() {
    cancelScheduledTerminalFit();
    fitAddonRef.current = null;
    if (xtermRef.current) {
      xtermRef.current.dispose();
      xtermRef.current = null;
    }
    // Browser Console Native Clipboard UX: pending Ctrl+C/notice state is
    // scoped to this xterm instance's lifetime -- a stale armed timer must
    // never survive into a later session (Stop/Start, or a fresh attach)
    // and fire an unexpected interrupt or notice against a different
    // terminal.
    clearTerminalCtrlCPending();
    clearTerminalClipboardNotice();
  }

  // A toolbar wrap or a transient clipboard notice changes the available
  // terminal height during React's layout pass. ResizeObserver reports the
  // size change, but fitting in the next animation frame ensures xterm sees
  // the final rendered Console area rather than an intermediate layout.
  // FitAddon still owns the measurement and Terminal.onResize below still
  // owns propagation through the existing WebSocket resize path.
  function scheduleTerminalFit() {
    if (terminalFitAnimationFrameRef.current !== null) return;
    terminalFitAnimationFrameRef.current = window.requestAnimationFrame(() => {
      terminalFitAnimationFrameRef.current = null;
      fitAddonRef.current?.fit();
    });
  }

  function cancelScheduledTerminalFit() {
    if (terminalFitAnimationFrameRef.current === null) return;
    window.cancelAnimationFrame(terminalFitAnimationFrameRef.current);
    terminalFitAnimationFrameRef.current = null;
  }

  // Shared by normal typed/pasted onData forwarding (attachTerminalSocket)
  // and the Ctrl+C second-press interrupt path below -- one single place
  // that knows the 'input' WebSocket frame shape, so the interrupt byte
  // reaches the PTY through the exact same path ordinary input already
  // does. PTY interrupt semantics themselves (what \x03 does once written)
  // are untouched -- this only changes what triggers sending it.
  function sendTerminalInput(data: string) {
    const activeSocket = terminalSocketRef.current;
    if (!activeSocket || activeSocket.readyState !== WebSocket.OPEN) return;
    activeSocket.send(JSON.stringify({ type: 'input', data }));
  }

  function clearTerminalClipboardNotice() {
    if (terminalClipboardNoticeTimeoutRef.current !== null) {
      window.clearTimeout(terminalClipboardNoticeTimeoutRef.current);
      terminalClipboardNoticeTimeoutRef.current = null;
    }
    setTerminalClipboardNotice('');
  }

  // Small, non-blocking, self-clearing status text -- never a toast/modal
  // library, never blocks further terminal interaction.
  function showTerminalClipboardNotice(message: string) {
    if (terminalClipboardNoticeTimeoutRef.current !== null) {
      window.clearTimeout(terminalClipboardNoticeTimeoutRef.current);
    }
    setTerminalClipboardNotice(message);
    terminalClipboardNoticeTimeoutRef.current = window.setTimeout(() => {
      terminalClipboardNoticeTimeoutRef.current = null;
      setTerminalClipboardNotice('');
    }, terminalClipboardNoticeDurationMs);
  }

  function clearTerminalCtrlCPending() {
    terminalCtrlCPendingRef.current = false;
    if (terminalCtrlCTimeoutRef.current !== null) {
      window.clearTimeout(terminalCtrlCTimeoutRef.current);
      terminalCtrlCTimeoutRef.current = null;
    }
  }

  function armTerminalCtrlCPending() {
    clearTerminalCtrlCPending();
    terminalCtrlCPendingRef.current = true;
    terminalCtrlCTimeoutRef.current = window.setTimeout(() => {
      // Timeout expired: discard pending state, no PTY input was sent.
      terminalCtrlCTimeoutRef.current = null;
      terminalCtrlCPendingRef.current = false;
    }, terminalCtrlCDoublePressWindowMs);
  }

  // Shared copy path for both the Ctrl+C first-press case and the toolbar
  // Copy button (no duplicated clipboard-write logic between them). Both
  // paths copy only xterm's current, real text selection -- with
  // mouseEventsRequireAlt: true (see createTerminal() below), plain drag
  // creates a normal, non-forced xterm selection for any mouse-tracking
  // agent, so terminal.getSelection() is the reliable source of truth and
  // no separate cache/snapshot workaround is needed here.
  async function copyTerminalSelectionToClipboard(terminal: Terminal): Promise<boolean> {
    const selection = terminal.getSelection();
    if (!selection) return false;
    try {
      await copyTextToClipboard(selection);
      showTerminalClipboardNotice('Copied');
    } catch {
      showTerminalClipboardNotice('Copy failed');
    }
    return true;
  }

  // Toolbar Copy button: reuses copyTerminalSelectionToClipboard for the
  // actual clipboard write, only adding the "nothing selected" notice the
  // Ctrl+C path deliberately skips (Case 2 there stays silent and arms the
  // interrupt window instead).
  async function copyTerminalSelectionButtonAction(terminal: Terminal) {
    const copied = await copyTerminalSelectionToClipboard(terminal);
    if (!copied) {
      showTerminalClipboardNotice('Nothing selected to copy');
    }
  }

  // Two-stage Ctrl+C: see docs discussion "Browser Console Native Clipboard
  // UX". First press with a selection copies and arms the window; first
  // press without a selection just arms the window (Case 2 -- terminal
  // state unchanged, no PTY input sent). A second press within the window
  // always sends the real interrupt, regardless of selection state.
  function handleTerminalCtrlC(terminal: Terminal) {
    if (terminalCtrlCPendingRef.current) {
      clearTerminalCtrlCPending();
      sendTerminalInput('\x03');
      return;
    }
    void copyTerminalSelectionToClipboard(terminal);
    armTerminalCtrlCPending();
  }

  // Explicit paste: reads real clipboard text and hands it to xterm's own
  // paste() (applies bracketed-paste transforms when the shell requested
  // them), which raises the same onData event ordinary typed/pasted input
  // already does -- sendTerminalInput/the WebSocket 'input' frame is
  // unchanged, reused automatically. No image clipboard, no backend
  // endpoint: navigator.clipboard.readText() only.
  async function pasteClipboardIntoTerminal(terminal: Terminal) {
    const clipboardRead = navigator.clipboard?.readText;
    if (!clipboardRead) {
      showTerminalClipboardNotice('Clipboard read is not available in this browser');
      return;
    }
    let text: string;
    try {
      text = await clipboardRead.call(navigator.clipboard);
    } catch {
      showTerminalClipboardNotice('Paste failed: clipboard permission denied');
      return;
    }
    if (!text) {
      showTerminalClipboardNotice('Clipboard is empty');
      return;
    }
    terminal.paste(text);
  }

  // Root cause of the clipped-viewport bug: the backend pty is spawned at a
  // fixed size (pty_process.py, 120x30) and FitAddon.fit() independently
  // sizes this xterm instance to whatever the container's actual pixel
  // dimensions allow — nothing ever reconciled the two. A full-screen TUI
  // lays out bottom-anchored chrome (input prompt, status/help line)
  // assuming the pty's size is correct; if xterm actually renders fewer
  // rows than that, the chrome is drawn beyond what is visible. Every real
  // size xterm settles on (initial fit, and every later refit via the
  // ResizeObserver below) must be forwarded to the backend so it can
  // resize the live pty and signal the child to redraw for the corrected
  // size — see resize_pty_process() in pty_process.py for the other half.
  function sendTerminalResize(cols: number, rows: number) {
    const activeSocket = terminalSocketRef.current;
    if (!activeSocket || activeSocket.readyState !== WebSocket.OPEN) return;
    activeSocket.send(JSON.stringify({ type: 'resize', cols, rows }));
  }

  function createTerminal(): Terminal | null {
    const container = terminalContainerRef.current;
    if (!container) return null;

    disposeTerminal();

    const terminal = new Terminal({
      cursorBlink: true,
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
      fontSize: 13,
      // Console mouse interaction contract: plain drag is always normal
      // xterm text selection, for every agent, regardless of whether it
      // enables application mouse tracking (mouseTrackingMode !== 'none',
      // eg. Claude) or not (Codex/Gemini). Alt+mouse is the override that
      // hands click/drag/move to the underlying app; wheel is unaffected.
      // Capability-based on xterm's own mouseTrackingMode, never on
      // agentId. Supersedes the old macOptionClickForcesSelection-based
      // forced-selection workaround (verified against installed
      // @xterm/xterm 6.1.0-beta.302 source: with this option set,
      // SelectionService.shouldForceSelection()'s mouseEventsRequireAlt
      // branch always takes priority over the macOptionClickForcesSelection
      // branch whenever mouse tracking is active, and
      // MouseService._syncMouseModeState() never disables SelectionService
      // while this option is set, making that branch unreachable here).
      mouseEventsRequireAlt: true,
      theme: {
        background: '#111814',
        foreground: '#dfe9e2',
        cursor: '#8bd8a7',
      },
    });
    const fitAddon = new FitAddon();
    terminal.loadAddon(fitAddon);
    terminal.open(container);
    // onResize only fires when xterm's own rows/cols actually change, so
    // this single listener covers the initial fit() above (a no-op send
    // here since no socket exists yet — the guard in sendTerminalResize
    // handles that) and every later refit (Expand/Collapse, browser
    // window resize, switching back into the Console view) for the
    // lifetime of this Terminal instance.
    terminal.onResize(({ cols, rows }) => sendTerminalResize(cols, rows));
    fitAddon.fit();

    // Browser Console Native Clipboard UX: intercept only plain Ctrl+C and
    // Ctrl+V (never Shift/Alt/Meta combinations, never right-click -- the
    // browser context menu is explicitly left alone). customKeyEventHandler
    // fires for both 'keydown' and 'keyup' with the same event.key; without
    // the type guard this would double-fire per physical press. Returning
    // false stops xterm's own default key handling for this event, but
    // xterm does not call preventDefault() on our behalf (confirmed against
    // the library's own attachCustomKeyEventHandler example) -- explicitly
    // calling it here is what stops the browser's native paste/copy default
    // action from also firing (which would otherwise double-paste via
    // xterm's own built-in native 'paste' event listener).
    terminal.attachCustomKeyEventHandler((event) => {
      if (event.type !== 'keydown') return true;
      const isPlainCtrl = event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey;
      if (!isPlainCtrl) return true;

      const key = event.key.toLowerCase();
      if (key === 'c') {
        event.preventDefault();
        handleTerminalCtrlC(terminal);
        return false;
      }
      if (key === 'v') {
        event.preventDefault();
        void pasteClipboardIntoTerminal(terminal);
        return false;
      }
      return true;
    });

    xtermRef.current = terminal;
    fitAddonRef.current = fitAddon;
    return terminal;
  }

  // Every claim below installs a fresh "settled" deferred promise into
  // terminalLifecycleSettledRef and returns it as `markSettled`, for the
  // caller to resolve -- always via a `finally`/explicit-on-every-path
  // call, covering success, failure, and superseded-and-cleaned-up alike
  // -- once its own async work is completely done. The caller passes
  // `ok`: true resolves the settlement normally; false REJECTS it.
  //
  // Implementation Review correction, Must Fix 1: `ok=false` exists
  // specifically for "cleanup could not be confirmed" -- an abandoned
  // backend session may still exist with no frontend owner. A caller
  // awaiting someone else's settlement (stopRuntimeSession(), via
  // `previousSettled`) must be able to tell "that operation finished
  // safely" apart from "that operation finished, but could not confirm
  // its own cleanup" -- treating the latter as ordinary success is
  // exactly the defect this exists to prevent: it would let the slot
  // release, and a replacement Start begin, while an orphaned session may
  // still be alive and now permanently untracked.
  //
  // The rejection is deliberately given a no-op .catch() immediately
  // (does not suppress it for any real, separate awaiter of the same
  // captured promise reference -- each await/.then()/.catch() on a
  // promise is notified independently) purely to avoid an "unhandled
  // promise rejection" console warning for the common case where nothing
  // ever races this claim and nobody awaits it at all.
  //
  // Implementation Review correction (5th round): `orphan`, when present
  // on a false/rejected settlement, is exactly the identity of the
  // backend session whose termination could not be confirmed --
  // propagated through RuntimeLifecycleSettlementError so a caller who
  // never made the terminate call itself (stopRuntimeSession(), awaiting
  // a superseded Start's settlement) can still recover it and offer the
  // user a retry, instead of only being able to say "reload the page".
  function installLifecycleSettlement(): (ok: boolean, orphan?: OrphanRuntimeSessionInfo) => void {
    let settle: (ok: boolean, orphan?: OrphanRuntimeSessionInfo) => void = () => {};
    const settled = new Promise<void>((resolve, reject) => {
      settle = (ok, orphan) => {
        if (ok) resolve();
        else reject(new RuntimeLifecycleSettlementError('Runtime lifecycle settlement failed: cleanup could not be confirmed.', orphan));
      };
    });
    settled.catch(() => {});
    terminalLifecycleSettledRef.current = settled;
    return settle;
  }

  // Synchronously claims lifecycle ownership for a brand-new Start --
  // checked and set in one statement, no await/setState in between, so
  // two rapid invocations of startRuntimeSession() dispatched before
  // React re-renders can never both succeed: the second call always
  // observes the first call's write to the ref. Returns null (the caller
  // must return immediately, as a silent no-op -- a redundant/stale
  // invocation, not an invalid request) when the slot is already owned by
  // anything other than nothing (idle). Reused as-is by the
  // sessionStorage reconciliation effect below (Implementation Review
  // Finding 4): that effect provisionally owns the slot exactly like a
  // Start until it confirms the restored session's real backend status.
  function claimTerminalLifecycleStart():
    | { generation: number; markSettled: (ok: boolean, orphan?: OrphanRuntimeSessionInfo) => void }
    | null {
    if (terminalLifecycleRef.current.phase !== 'idle') return null;
    terminalLifecycleRef.current.phase = 'starting';
    const generation = ++terminalLifecycleRef.current.generation;
    return { generation, markSettled: installLifecycleSettlement() };
  }

  // Same synchronous claim discipline as claimTerminalLifecycleStart(),
  // for the one precondition Resume itself requires: an existing session
  // already detected as interrupted.
  function claimTerminalLifecycleResume():
    | { generation: number; markSettled: (ok: boolean, orphan?: OrphanRuntimeSessionInfo) => void }
    | null {
    if (terminalLifecycleRef.current.phase !== 'interrupted') return null;
    terminalLifecycleRef.current.phase = 'starting';
    const generation = ++terminalLifecycleRef.current.generation;
    return { generation, markSettled: installLifecycleSettlement() };
  }

  // Stop may claim from any owned phase except a Stop already in
  // progress (a rapid duplicate Stop is a safe no-op) -- deliberately
  // including 'starting', so Stop-during-starting is always accepted
  // rather than silently dropped. `previousSettled` is whatever the
  // superseded claim installed for itself; stopRuntimeSession() awaits it
  // before releasing the slot, which is what keeps the slot owned until a
  // superseded Start's own cleanup (nothing created, or an awaited
  // authoritative terminate) is actually finished, so a replacement Start
  // cannot begin any earlier (Implementation Review Finding 2) -- and, if
  // that cleanup could not be confirmed (Must Fix 1), the rejected
  // promise -- carrying the orphan's identity -- is what tells this Stop
  // to refuse to release the slot and instead retain that identity for
  // recovery (5th round).
  function claimTerminalLifecycleStop():
    | {
        generation: number;
        previousSettled: Promise<void>;
        markSettled: (ok: boolean, orphan?: OrphanRuntimeSessionInfo) => void;
      }
    | null {
    if (terminalLifecycleRef.current.phase === 'idle' || terminalLifecycleRef.current.phase === 'stopping') {
      return null;
    }
    terminalLifecycleRef.current.phase = 'stopping';
    const generation = ++terminalLifecycleRef.current.generation;
    const previousSettled = terminalLifecycleSettledRef.current;
    return { generation, previousSettled, markSettled: installLifecycleSettlement() };
  }

  // Releases ownership back to 'idle', but only if the caller's captured
  // generation is still the current one -- a stale caller (superseded by
  // a newer claim while it was awaiting) must never clear a newer
  // operation's ownership out from under it. Safe to call defensively
  // even when the caller already checked currency itself. Deliberately
  // never called when cleanup could not be confirmed (Must Fix 1) --
  // every call site below only reaches this after a successful outcome.
  function releaseTerminalLifecycle(generation: number): void {
    if (terminalLifecycleRef.current.generation === generation) {
      terminalLifecycleRef.current.phase = 'idle';
    }
  }

  function isTerminalLifecycleCurrent(generation: number): boolean {
    return terminalLifecycleRef.current.generation === generation;
  }

  // Implementation Review correction, Finding 1 / Must Fix 1: awaited,
  // validated cleanup for a backend Runtime session that must not
  // survive -- either because the Start that created it was superseded
  // before it could take ownership, or because /start itself failed
  // after /sessions had already created it (leaving a 'created' session
  // with no expiry task scheduled -- only start() schedules that -- so it
  // would otherwise sit forever). Always awaited by its caller and its
  // outcome logged either way, never fire-and-forget. Returns whether
  // termination was actually confirmed (HTTP ok) -- callers must treat
  // `false` as "this lifecycle is not safely recoverable", never as
  // ordinary completion (Must Fix 1: a silently-swallowed cleanup failure
  // is exactly what let an abandoned session become invisible/unowned).
  // Implementation Review correction (6th round), Must Fix 1: every place
  // that sets pendingOrphanSession must use this, not the raw setter --
  // it persists the exact same identity to sessionStorage in the same
  // synchronous step, and clears it (writeSessionValue's own
  // falsy-value branch removes the key) when passed null. Deliberately
  // NOT a reactive useEffect keyed on pendingOrphanSession: a mount-time
  // "sync state to storage" effect would fire before the reconciliation
  // effect below gets a chance to read what a *previous* page load
  // persisted, silently wiping it first. Only the plain identity
  // (sessionId/agentId/providerId) is persisted, never the lifecycle
  // generation -- a generation number from a previous page load is
  // meaningless to a freshly mounted terminalLifecycleRef; the
  // reconciliation effect re-claims a fresh one.
  function setPendingOrphanSessionAndPersist(value: PendingOrphanRuntimeSession | null): void {
    setPendingOrphanSession(value);
    writeSessionValue(
      uiSessionKeys.pendingOrphanRuntimeSession,
      value
        ? JSON.stringify({
            sessionId: value.sessionId,
            agentId: value.agentId,
            providerId: value.providerId,
            projectId: value.projectId,
            workspaceId: value.workspaceId,
          })
        : '',
    );
  }

  async function terminateOrphanedRuntimeSession(
    sessionId: string,
    agentId: string,
    providerId: string,
    projectId: string,
    workspaceId: string,
  ): Promise<boolean> {
    try {
      const query = new URLSearchParams({ project_id: projectId, workspace_id: workspaceId });
      const response = await fetch(`${apiBase}/api/terminal/sessions/${sessionId}/terminate?${query.toString()}`, {
        method: 'POST',
      });
      Diagnostics.log({
        category: response.ok ? 'UI' : 'ERROR',
        component: 'RuntimeSession',
        action: 'TERMINAL_START_ABANDONED',
        reason: 'superseded_or_failed_lifecycle',
        message: response.ok
          ? 'Terminated a Runtime session left behind by a superseded or failed Start.'
          : 'Failed to terminate a Runtime session left behind by a superseded or failed Start.',
        details: { sessionId, agentId, providerId, status: response.status },
      });
      return response.ok;
    } catch (error) {
      Diagnostics.log({
        category: 'ERROR',
        component: 'RuntimeSession',
        action: 'TERMINAL_START_ABANDONED',
        reason: 'superseded_or_failed_lifecycle',
        message: 'Failed to terminate a Runtime session left behind by a superseded or failed Start (network error).',
        details: { sessionId, agentId, providerId, error: formatUnknownDetails(error) },
      });
      return false;
    }
  }

  // Implementation Review correction (5th round, refined 6th round): the
  // user/frontend recovery action for pendingOrphanSession -- retries
  // authoritative termination of that exact, retained session_id, and
  // only that one. On success, releases the specific lifecycle generation
  // this orphan was blocking (never any other) and returns the slot to a
  // normal, startable 'idle' state. On failure, the identity stays
  // retained exactly as it was -- no reload needed, the user may simply
  // retry again.
  //
  // Must Fix 2 (6th round): two protections beyond the 5th round's single
  // release-time check --
  //   1. retryOrphanCleanupInFlightRef is a synchronous, atomic
  //      check-and-set at the very top, exactly like
  //      claimTerminalLifecycleStart() -- two rapid clicks on Retry
  //      Cleanup can never both proceed to independently call terminate
  //      for the same orphan; the second is a silent no-op.
  //   2. Every single state mutation below -- not just the release --
  //      is gated behind one isTerminalLifecycleCurrent(pending.generation)
  //      check performed once, immediately after the await. A stale
  //      completion (this retry resolving after something else has since
  //      superseded pending.generation -- e.g. reconciliation claimed a
  //      fresh generation for the same orphan after a reload that raced
  //      this call) must not touch terminalStatus, terminalErrorMessage,
  //      or pendingOrphanSession belonging to that newer claim. Genuinely
  //      touches terminalSessionId in neither branch -- this action never
  //      creates or attaches to a session, only terminates one.
  async function retryPendingOrphanRuntimeSessionCleanup(): Promise<void> {
    const pending = pendingOrphanSession;
    if (!pending) return;
    if (retryOrphanCleanupInFlightRef.current) return;
    retryOrphanCleanupInFlightRef.current = true;
    try {
      const cleanedUp = await terminateOrphanedRuntimeSession(
        pending.sessionId,
        pending.agentId,
        pending.providerId,
        pending.projectId,
        pending.workspaceId,
      );
      if (!isTerminalLifecycleCurrent(pending.generation)) return;
      if (!cleanedUp) {
        setTerminalErrorMessage(
          `Could not confirm cleanup of a previous Runtime session (${pending.sessionId}). You can retry again.`,
        );
        return;
      }
      setPendingOrphanSessionAndPersist(null);
      releaseTerminalLifecycle(pending.generation);
      setTerminalStatus('idle');
      setTerminalErrorMessage('');
    } finally {
      retryOrphanCleanupInFlightRef.current = false;
    }
  }

  // Runtime Sessions Concurrency and Live System Panel Foundation Phase 1
  // ADR SS5-SS6, Alternative C: the frontend UX guard -- a preemptive
  // explanation before the user attempts Start, reusing the same GET
  // /api/terminal/sessions the Runtime Sessions overlay already uses (no
  // second endpoint). This is UX only: the backend's own atomic count
  // check inside TerminalSessionManager.create() remains authoritative
  // regardless (see the 409 handling in startRuntimeSession() below) -- a
  // failed or stale pre-check can only delay the explanation to that
  // authoritative rejection, never let a third live session through.
  async function handleStartRuntimeButtonClick() {
    try {
      const response = await fetch(`${apiBase}/api/terminal/sessions`);
      if (response.ok) {
        const data = (await response.json()) as { sessions: RuntimeSessionSummary[] };
        const liveCount = data.sessions.filter((session) => liveRuntimeSessionStatuses.has(session.status)).length;
        if (liveCount >= 2) {
          setTerminalErrorMessage(
            'Two Terminal Runtime sessions are already active instance-wide. Terminate one (see Processes) before starting another.',
          );
          return;
        }
      }
    } catch {
      // Pre-check itself failed (network error) -- fall through to the
      // safety notice; the backend remains authoritative underneath it.
    }
    setTerminalErrorMessage('');
    setIsRuntimeSafetyNoticeOpen(true);
  }

  async function startRuntimeSession() {
    if (!selectedProject || !selectedWorkspace) {
      setTerminalErrorMessage('Select a project and workspace first.');
      setTerminalStatus('error');
      return;
    }

    // Generic Runtime Adapter resolution: whichever agent is currently
    // active determines the Runtime, via its own provider capability data
    // (already fetched for the chat agent selector) — never a hardcoded
    // agent name. No fallback to the diagnostic runtime if the active
    // agent has no selectable terminal provider.
    if (!activeAgent) {
      setTerminalErrorMessage('Select an agent first.');
      setTerminalStatus('error');
      return;
    }
    const terminalProvider = activeAgent.providers?.find((provider) => provider.surfaces.selectable_terminal);
    if (!terminalProvider) {
      setTerminalErrorMessage(`${activeAgent.name} does not expose a Console yet.`);
      setTerminalStatus('error');
      return;
    }

    // Synchronous, atomic claim -- see claimTerminalLifecycleStart() for
    // why this (not a terminalStatus read) is what makes two rapid Start
    // invocations mutually exclusive.
    const claim = claimTerminalLifecycleStart();
    if (claim === null) return;
    const { generation, markSettled } = claim;

    setTerminalStatus('starting');
    setTerminalErrorMessage('');
    setTerminalSafetyWarning('');

    const terminal = createTerminal();
    if (!terminal) {
      releaseTerminalLifecycle(generation);
      markSettled(true);
      setTerminalErrorMessage('Terminal view is not ready yet.');
      setTerminalStatus('error');
      return;
    }

    let createdSessionId: string | null = null;
    let markSettledOk = true;
    let markSettledOrphan: OrphanRuntimeSessionInfo | undefined;
    try {
      const createResponse = await fetch(`${apiBase}/api/terminal/sessions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: selectedProject.id,
          workspace_id: selectedWorkspace.id,
          agent_id: activeAgent.id,
          provider_id: terminalProvider.id,
        }),
      });
      if (!createResponse.ok) {
        // Runtime Sessions Concurrency and Live System Panel Foundation
        // Phase 1 ADR SS6: the authoritative backend rejection (409) when
        // this tab's own frontend pre-check (handleStartRuntimeButtonClick
        // below) was stale -- another tab/client/direct API call claimed
        // the second slot between the pre-check and this call. No session
        // was created (the backend's atomic count check runs before
        // insertion), so there is nothing here for this catch block's own
        // orphan-cleanup branch below to do.
        const errorBody = (await createResponse.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not create terminal session (${createResponse.status}).`);
      }
      const session = (await createResponse.json()) as TerminalSession;
      createdSessionId = session.session_id;

      const startResponse = await fetch(`${apiBase}/api/terminal/sessions/${session.session_id}/start`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          acknowledgement: {
            acknowledged: true,
            notice: runtimeSafetyNoticeText,
          },
        }),
      });
      if (!startResponse.ok) throw new Error(`Could not start terminal session (${startResponse.status}).`);

      if (!isTerminalLifecycleCurrent(generation)) {
        // Superseded before this Start's own backend calls resolved --
        // most likely a Stop-during-starting (stopRuntimeSession() claims
        // ownership immediately even with no session_id of its own yet
        // to terminate, precisely so this branch is reachable, and
        // awaits this exact cleanup before releasing the slot -- see
        // claimTerminalLifecycleStop()). The session created above is
        // real and this Start's own closure is the only place that knows
        // its id; terminate it, awaited, through the same authoritative
        // path Stop itself uses, so it is never left detached from any
        // frontend ownership.
        const cleanedUp = await terminateOrphanedRuntimeSession(
          session.session_id,
          activeAgent.id,
          terminalProvider.id,
          selectedProject.id,
          selectedWorkspace.id,
        );
        // Must Fix 1: this Start is no longer current, so it never owned
        // terminalStatus/terminalErrorMessage to begin with -- nothing
        // for it to show. Its only remaining responsibility is reporting
        // cleanup success/failure -- and, on failure, this exact session's
        // identity (5th round) -- through the settlement promise (below,
        // finally), which is exactly what a superseding Stop is awaiting.
        markSettledOk = cleanedUp;
        if (!cleanedUp) {
          markSettledOrphan = {
            sessionId: session.session_id,
            agentId: activeAgent.id,
            providerId: terminalProvider.id,
            projectId: selectedProject.id,
            workspaceId: selectedWorkspace.id,
          };
        }
        return;
      }

      setTerminalSessionId(session.session_id);
      setTerminalSessionProjectId(selectedProject.id);
      setTerminalSessionWorkspaceId(selectedWorkspace.id);
      attachTerminalSocket(session.session_id, terminal, generation);

      Diagnostics.log({
        category: 'UI',
        component: 'RuntimeSession',
        action: 'TERMINAL_STARTED',
        reason: 'user_click',
        message: 'Terminal runtime session started',
        details: { sessionId: session.session_id, agentId: activeAgent.id, providerId: terminalProvider.id },
      });
    } catch (error) {
      let cleanedUp = true;
      if (createdSessionId) {
        // /sessions succeeded but something after it (most commonly
        // /start) failed -- the backend session exists in 'created' with
        // no expiry task scheduled and must not be left behind, whether
        // or not this Start is still the current lifecycle owner.
        cleanedUp = await terminateOrphanedRuntimeSession(
          createdSessionId,
          activeAgent.id,
          terminalProvider.id,
          selectedProject.id,
          selectedWorkspace.id,
        );
      }
      markSettledOk = cleanedUp;
      if (isTerminalLifecycleCurrent(generation)) {
        if (cleanedUp) {
          releaseTerminalLifecycle(generation);
          setTerminalStatus('error');
          setTerminalErrorMessage(error instanceof Error ? error.message : 'Could not start the terminal.');
        } else {
          // Implementation Review correction (5th round): cleanup could
          // not be confirmed -- retain this exact session's identity
          // (never release ownership, never present a plain retryable
          // "error") so the user has a safe retry path without reload,
          // instead of only being told to reload (which would discard the
          // only remaining frontend tracking of this session).
          const orphan: OrphanRuntimeSessionInfo = {
            sessionId: createdSessionId!,
            agentId: activeAgent.id,
            providerId: terminalProvider.id,
            projectId: selectedProject.id,
            workspaceId: selectedWorkspace.id,
          };
          markSettledOrphan = orphan;
          setPendingOrphanSessionAndPersist({ ...orphan, generation });
          setTerminalStatus('error');
          setTerminalErrorMessage(
            `Could not confirm cleanup of a Runtime session (${orphan.sessionId}). Retry termination below before starting a new Console session.`,
          );
        }
      } else if (!cleanedUp) {
        markSettledOrphan = {
          sessionId: createdSessionId!,
          agentId: activeAgent.id,
          providerId: terminalProvider.id,
          projectId: selectedProject.id,
          workspaceId: selectedWorkspace.id,
        };
      }
      Diagnostics.log({
        category: 'ERROR',
        component: 'RuntimeSession',
        action: 'TERMINAL_START_FAILED',
        reason: 'user_click',
        message: 'Failed to start Runtime session',
        details: formatUnknownDetails(error),
      });
    } finally {
      markSettled(markSettledOk, markSettledOrphan);
    }
  }

  // Shared by startRuntimeSession (a freshly created session) and
  // resumeRuntimeSession (Execution Safety State Foundation Phase 1A: an
  // existing, still-running session the user explicitly chose to
  // reattach to). Never creates a session or a process itself -- purely
  // the WebSocket half, opened against whatever session_id the caller
  // already has.
  function attachTerminalSocket(sessionId: string, terminal: Terminal, generation: number) {
    const wsProtocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(`${wsProtocol}//${window.location.host}/ws/terminal/${sessionId}`);
    terminalSocketRef.current = socket;

    // Ordinary typed input and terminal.paste()-driven input (Ctrl+V/Paste
    // button) both raise this same event -- one shared sender, same 'input'
    // WebSocket frame shape as before.
    terminal.onData((data) => sendTerminalInput(data));

    // Implementation Review correction: every handler below is scoped to
    // the exact generation this socket was attached under. A Stop that
    // supersedes a 'running' session already nulls these handlers before
    // closing the socket (closeTerminalSocket()), so this check is a
    // defensive backstop for any path that reaches here without going
    // through that -- it must never fire for a socket whose lifecycle has
    // since been superseded.
    socket.onopen = () => {
      if (!isTerminalLifecycleCurrent(generation)) return;
      terminalLifecycleRef.current.phase = 'running';
      setTerminalStatus('running');
      terminal.focus();
      // The initial fitAddon.fit() in createTerminal() ran before this
      // socket existed, so its result was never sent (sendTerminalResize
      // silently no-ops without an open socket). Send the terminal's
      // current, already-correct size explicitly now, or the backend
      // pty stays at its hardcoded spawn-time default (120x30) for this
      // session's entire lifetime.
      sendTerminalResize(terminal.cols, terminal.rows);
    };
    socket.onmessage = (event) => {
      if (!isTerminalLifecycleCurrent(generation)) return;
      try {
        const frame = JSON.parse(event.data as string) as { type: string; data?: string; message?: string };
        if (frame.type === 'output') {
          terminal.write(frame.data ?? '');
        } else if (frame.type === 'exited') {
          releaseTerminalLifecycle(generation);
          setTerminalStatus('stopped');
          terminal.write('\r\n\x1b[90m[Console session exited]\x1b[0m\r\n');
        } else if (frame.type === 'error') {
          releaseTerminalLifecycle(generation);
          setTerminalErrorMessage(frame.message ?? 'Terminal error.');
          setTerminalStatus('error');
          terminal.write(`\r\n\x1b[31m[error] ${frame.message ?? 'Terminal error.'}\x1b[0m\r\n`);
        }
      } catch {
        // Ignore malformed frames; the terminal view stays best-effort.
      }
    };
    socket.onerror = () => {
      if (!isTerminalLifecycleCurrent(generation)) return;
      setTerminalErrorMessage('Terminal connection error.');
      // Execution Safety State Foundation Phase 1A (post-implementation
      // review, Finding #1): closeTerminalSocket() (the user-initiated
      // Stop path) nulls out onerror/onclose before calling socket.close(),
      // so these handlers only ever fire for a connection that broke on
      // its own. The backend's terminal_socket() finally block already
      // marks the session interrupted in that case -- this must reach the
      // same conclusion, or the still-running session becomes invisible
      // behind a misleading "error"/"stopped" label with no way back to
      // RuntimeInterruptedOverlay short of a page reload. Only sessions
      // that were actually 'running' (a real, established attach) become
      // 'interrupted'; a failed initial connection attempt (still
      // 'starting') has nothing to resume and stays 'error'. 'interrupted'
      // keeps ownership of the slot (resumable); a failed 'starting'
      // attempt releases it.
      if (terminalLifecycleRef.current.phase === 'running') {
        terminalLifecycleRef.current.phase = 'interrupted';
        setTerminalStatus('interrupted');
      } else {
        releaseTerminalLifecycle(generation);
        setTerminalStatus('error');
      }
    };
    socket.onclose = () => {
      // Implementation Review correction, Finding 3: only clear the ref
      // if it still points at THIS socket. A stale socket's onclose can
      // otherwise fire after a newer socket has already been attached
      // (e.g. a late native close event for an old connection that was
      // never explicitly closed) and would null out the current, live
      // socket reference out from under it -- checked by identity, not
      // generation, because this is specifically about not corrupting
      // terminalSocketRef itself, independent of whether any UI state
      // below ends up mutated.
      if (terminalSocketRef.current === socket) {
        terminalSocketRef.current = null;
      }
      if (!isTerminalLifecycleCurrent(generation)) return;
      // Same reasoning as onerror above -- an unexpected close while
      // 'running' is a lost connection, not a stopped session. If the
      // process itself already exited, the 'exited' message frame above
      // has already released ownership and moved status to 'stopped'
      // before this fires, so the 'running' check here correctly leaves
      // that alone.
      if (terminalLifecycleRef.current.phase === 'running') {
        terminalLifecycleRef.current.phase = 'interrupted';
        setTerminalStatus('interrupted');
      }
    };
  }

  // Execution Safety State Foundation Phase 1A: the explicit "Continue"
  // action for a session detected as interrupted (never automatic). Calls
  // the ownership-validated resume endpoint, then reattaches a WebSocket
  // to the same session_id -- no new session, no new process.
  async function resumeRuntimeSession() {
    const sessionId = terminalSessionId;
    if (!sessionId || !selectedProject || !selectedWorkspace) {
      setTerminalErrorMessage('Select a project and workspace first.');
      setTerminalStatus('error');
      return;
    }

    // Synchronous, atomic claim -- see claimTerminalLifecycleResume().
    // Requires the slot to currently be 'interrupted'; a stale/duplicate
    // Resume click (e.g. the overlay clicked twice) is a silent no-op.
    const claim = claimTerminalLifecycleResume();
    if (claim === null) return;
    const { generation, markSettled } = claim;

    setTerminalStatus('starting');
    setTerminalErrorMessage('');

    const terminal = createTerminal();
    if (!terminal) {
      releaseTerminalLifecycle(generation);
      // Resume never creates a backend resource of its own -- there is
      // never anything for it to fail to clean up, so its settlement is
      // always "ok" regardless of outcome.
      markSettled(true);
      setTerminalErrorMessage('Terminal view is not ready yet.');
      setTerminalStatus('error');
      return;
    }

    try {
      const query = new URLSearchParams({ project_id: selectedProject.id, workspace_id: selectedWorkspace.id });
      const resumeResponse = await fetch(
        `${apiBase}/api/terminal/sessions/${encodeURIComponent(sessionId)}/resume?${query.toString()}`,
        { method: 'POST' },
      );
      if (!resumeResponse.ok) throw new Error(`Could not resume terminal session (${resumeResponse.status}).`);

      if (!isTerminalLifecycleCurrent(generation)) {
        // Superseded while /resume was in flight -- most likely Cancel
        // (stopRuntimeSession()) on the same session_id, which already
        // issued its own authoritative /terminate independently of this
        // call. Nothing further to clean up here: unlike Start, Resume
        // never creates a new backend session of its own.
        return;
      }

      // The resume endpoint itself already validated project_id/workspace_id
      // against this exact session's recorded ownership (unchanged by this
      // ADR's hardening) -- backfills terminalSessionProjectId/
      // terminalSessionWorkspaceId in case they were missing (e.g. an older
      // sessionStorage entry from before this phase) or already correct.
      setTerminalSessionProjectId(selectedProject.id);
      setTerminalSessionWorkspaceId(selectedWorkspace.id);
      attachTerminalSocket(sessionId, terminal, generation);

      Diagnostics.log({
        category: 'UI',
        component: 'RuntimeSession',
        action: 'TERMINAL_RESUMED',
        reason: 'user_click',
        message: 'Terminal runtime session resumed',
        details: { sessionId },
      });
    } catch (error) {
      if (isTerminalLifecycleCurrent(generation)) {
        releaseTerminalLifecycle(generation);
        setTerminalStatus('error');
        setTerminalErrorMessage(error instanceof Error ? error.message : 'Could not resume the terminal.');
      }
      Diagnostics.log({
        category: 'ERROR',
        component: 'RuntimeSession',
        action: 'TERMINAL_RESUME_FAILED',
        reason: 'user_click',
        message: 'Failed to resume Runtime session',
        details: formatUnknownDetails(error),
      });
    } finally {
      markSettled(true);
    }
  }

  async function stopRuntimeSession() {
    closeTerminalSocket();
    disposeTerminal();
    const sessionId = terminalSessionId;
    // Captured now, before the state clears below: this is the exact
    // project_id/workspace_id sessionId was created/resumed under (ADR
    // SS9), not necessarily "currently selected" -- a Project/Workspace
    // switch may already have changed selectedProject/selectedWorkspace by
    // the time this Stop (triggered by that same switch's chat-reset
    // effect) actually runs its own terminate call below.
    const sessionProjectId = terminalSessionProjectId;
    const sessionWorkspaceId = terminalSessionWorkspaceId;

    // Synchronous, atomic claim -- see claimTerminalLifecycleStop().
    // Deliberately claimed even when sessionId is still empty (a Stop
    // reaching here while a Start is between claiming and learning its
    // own session_id): claiming immediately is what invalidates that
    // Start's captured generation, so its own tail -- once it does learn
    // the session_id it just created -- recognizes it has been superseded
    // and terminates that session itself (see startRuntimeSession()).
    // Without claiming here, a Stop-during-starting would have nothing to
    // invalidate and the in-flight Start would land unopposed.
    const claim = claimTerminalLifecycleStop();
    if (claim === null) return;
    const { generation, previousSettled, markSettled } = claim;

    setTerminalStatus('stopping');
    setTerminalSessionId('');
    setTerminalSessionProjectId('');
    setTerminalSessionWorkspaceId('');
    setTerminalSafetyWarning('');

    // Implementation Review correction, Finding 2: always wait for
    // whatever this Stop is superseding to finish its own settlement
    // first. For an already-running session this resolves immediately
    // (the Start/Resume that reached 'running' already marked itself
    // settled once it handed ownership to the socket). For
    // Stop-during-starting, this is what keeps the slot owned by this
    // Stop -- blocking any replacement Start/Resume/Stop, since phase
    // stays 'stopping' the whole time -- until the superseded Start has
    // actually finished (nothing to clean up, or an awaited authoritative
    // terminate of the session it created). Only after that may this Stop
    // decide there is nothing further of its own to terminate.
    try {
      await previousSettled;
    } catch (settlementError) {
      // Must Fix 1: the operation this Stop superseded could not confirm
      // its own cleanup -- an abandoned backend session may still exist
      // with no frontend owner. This Stop has nothing of its own to
      // terminate (Stop-during-starting never has a session_id yet), so
      // it must not pretend the slot is safe either: surface the failure
      // and refuse to release ownership -- releasing here would free the
      // slot for a replacement Start on top of a possibly still-alive,
      // now permanently untracked session.
      //
      // Implementation Review correction (5th round): the rejection
      // carries the orphan's exact identity (RuntimeLifecycleSettlementError,
      // set by the superseded Start's own cleanup attempt) -- retain it so
      // the user has a safe retry path without reload, instead of only
      // being told to reload.
      const orphan =
        settlementError instanceof RuntimeLifecycleSettlementError ? settlementError.orphan : undefined;
      if (isTerminalLifecycleCurrent(generation)) {
        setTerminalStatus('error');
        if (orphan) {
          setPendingOrphanSessionAndPersist({ ...orphan, generation });
          setTerminalErrorMessage(
            `Could not confirm cleanup of a previous Runtime session (${orphan.sessionId}). Retry termination below before starting a new Console session.`,
          );
        } else {
          setTerminalErrorMessage(
            'Could not confirm cleanup of a previous Runtime session. Retry termination below before starting a new Console session.',
          );
        }
      }
      markSettled(false, orphan);
      return;
    }

    if (!sessionId) {
      if (isTerminalLifecycleCurrent(generation)) {
        releaseTerminalLifecycle(generation);
        setTerminalStatus('stopped');
      }
      markSettled(true);
      return;
    }

    try {
      const query = new URLSearchParams({ project_id: sessionProjectId, workspace_id: sessionWorkspaceId });
      const response = await fetch(`${apiBase}/api/terminal/sessions/${sessionId}/terminate?${query.toString()}`, {
        method: 'POST',
      });
      if (!response.ok) throw new Error(`Could not stop the Runtime session (${response.status}).`);
      if (isTerminalLifecycleCurrent(generation)) {
        releaseTerminalLifecycle(generation);
        setTerminalStatus('stopped');
      }
    } catch (error) {
      // This Stop's own /terminate call failing (for an already-known,
      // already-tracked session_id) is unchanged from prior rounds --
      // Must Fix 1 names only the abandoned-Start cleanup path above, not
      // this pre-existing, already-accepted retry-via-Start behavior.
      if (isTerminalLifecycleCurrent(generation)) {
        releaseTerminalLifecycle(generation);
        setTerminalStatus('error');
        setTerminalErrorMessage(error instanceof Error ? error.message : 'Could not stop the Runtime session.');
      }
      Diagnostics.log({
        category: 'ERROR',
        component: 'RuntimeSession',
        action: 'TERMINAL_STOP_FAILED',
        reason: 'user_click_or_view_switch',
        message: 'Failed to terminate Runtime session',
        details: formatUnknownDetails(error),
      });
    } finally {
      markSettled(true);
    }
  }

  async function stopChatRun() {
    // Chat Run Cancellation Foundation Phase 1: mirrors stopRuntimeSession()'s
    // fire-and-forget fetch pattern. The response is intentionally not read
    // here -- waitForChatRun()'s own poll loop (already running for this
    // exact run) is what detects and surfaces the resulting terminal state;
    // this function only has to ask the backend to cancel and guard against
    // duplicate clicks while that request is in flight.
    if (!activeChatRun || isCancellingChatRun || !selectedProject || !selectedWorkspace) return;
    const { runId } = activeChatRun;

    setIsCancellingChatRun(true);
    try {
      const query = new URLSearchParams({ project_id: selectedProject.id, workspace_id: selectedWorkspace.id });
      await fetch(`${apiBase}/api/chat/runs/${encodeURIComponent(runId)}/cancel?${query.toString()}`, {
        method: 'POST',
      });
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'CHAT_RUN_CANCEL_REQUESTED',
        reason: 'user_click',
        message: 'Chat run cancel requested',
        details: { runId },
      });
    } catch (error) {
      Diagnostics.log({
        category: 'ERROR',
        component: 'ChatService',
        action: 'CHAT_RUN_CANCEL_FAILED',
        reason: 'user_click',
        message: 'Failed to request Chat Run cancellation',
        details: formatUnknownDetails(error),
      });
    } finally {
      setIsCancellingChatRun(false);
    }
  }

  async function startAgentInteractionSession() {
    const taskPrompt = agentTaskPrompt.trim();
    if (!selectedProject || !selectedWorkspace) {
      setAgentInteractionErrorMessage('Select a project and workspace first.');
      return;
    }
    if (!taskPrompt) {
      setAgentInteractionErrorMessage('Enter a task prompt.');
      return;
    }

    setAgentInteractionStatus('starting');
    setAgentInteractionErrorMessage('');
    setAgentInteractionPendingRequest(null);

    try {
      const response = await fetch(`${apiBase}/api/codex-acp/sessions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: selectedProject.id,
          workspace_id: selectedWorkspace.id,
          prompt: taskPrompt,
        }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not start Agent Task (${response.status}).`);
      }

      const session = (await response.json()) as { session_id: string; status: AgentInteractionStatus };
      setAgentInteractionSessionId(session.session_id);
      setAgentInteractionStatus(session.status === 'starting' ? 'starting' : 'running');
      setAgentTaskPrompt('');
      setIsAgentTaskModalOpen(false);
      setActiveWorkspaceView('runtime');
      Diagnostics.log({
        category: 'UI',
        component: 'AgentInteraction',
        action: 'AGENT_INTERACTION_STARTED',
        reason: 'user_click',
        message: 'Agent Interaction session started',
        details: { sessionId: session.session_id },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not start Agent Task.';
      setAgentInteractionStatus('failed');
      setAgentInteractionErrorMessage(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'AgentInteraction',
        action: 'AGENT_INTERACTION_START_FAILED',
        reason: 'api_response',
        message: 'Failed to start Agent Interaction session',
        details: formatUnknownDetails(error),
      });
    }
  }

  async function submitAgentInteractionDecision(decision: AgentInteractionDecision) {
    const sessionId = agentInteractionSessionId;
    const pendingRequest = agentInteractionPendingRequest;
    if (!sessionId || !pendingRequest || isAgentInteractionActionPending) return;

    setIsAgentInteractionActionPending(true);
    setAgentInteractionErrorMessage('');
    try {
      const response = await fetch(
        `${apiBase}/api/codex-acp/sessions/${encodeURIComponent(sessionId)}/decisions`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ request_id: pendingRequest.requestId, decision }),
        },
      );
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not resolve Agent Approval (${response.status}).`);
      }
      setAgentInteractionPendingRequest(null);
    } catch (error) {
      setAgentInteractionErrorMessage(
        error instanceof Error ? error.message : 'Could not resolve Agent Approval.',
      );
      Diagnostics.log({
        category: 'ERROR',
        component: 'AgentInteraction',
        action: 'AGENT_INTERACTION_DECISION_FAILED',
        reason: 'api_response',
        message: 'Failed to resolve Agent Interaction request',
        details: formatUnknownDetails(error),
      });
    } finally {
      setIsAgentInteractionActionPending(false);
    }
  }

  async function stopAgentInteractionSession() {
    const sessionId = agentInteractionSessionId;
    if (!sessionId || isAgentInteractionActionPending) return;

    setIsAgentInteractionActionPending(true);
    setAgentInteractionErrorMessage('');
    try {
      const response = await fetch(
        `${apiBase}/api/codex-acp/sessions/${encodeURIComponent(sessionId)}/cancel`,
        { method: 'POST' },
      );
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not stop Agent Task (${response.status}).`);
      }
      setAgentInteractionStatus('cancelled');
      setAgentInteractionPendingRequest(null);
    } catch (error) {
      setAgentInteractionErrorMessage(error instanceof Error ? error.message : 'Could not stop Agent Task.');
      Diagnostics.log({
        category: 'ERROR',
        component: 'AgentInteraction',
        action: 'AGENT_INTERACTION_STOP_FAILED',
        reason: 'api_response',
        message: 'Failed to stop Agent Interaction session',
        details: formatUnknownDetails(error),
      });
    } finally {
      setIsAgentInteractionActionPending(false);
    }
  }

  function applyQuickAction(promptText: string) {
    setPrompt(promptText);
    clearTransientError();
    attachmentInputRef.current?.closest('.prompt-bar')?.scrollIntoView({ block: 'nearest' });
  }

  function applyWorkspaceAction(promptText: string) {
    if (activeWorkspaceView !== 'chat') {
      setActiveWorkspaceView('chat');
    }
    applyQuickAction(promptText);
  }

  // Project Workflow Product Model Clarification Revision 2 (docs/decisions/
  // project-workflow-product-model-clarification-adr.md SS5.7): the sole
  // entry point into Project View -- clicking the single `Project` button in
  // the composer toolbar. No other code path opens it. `focusSection` is
  // optional and unused by that button today (there is only one entry point
  // left to distinguish), but the scroll-to-section mechanism itself is kept
  // or a future, more specific entry point (e.g. a contextual link) to reuse
  // without reintroducing this function's signature.
  function openProjectView(focusSection?: 'architecture' | 'plan') {
    setProjectViewFocusSection(focusSection ?? null);
    setIsProjectViewOpen(true);
    Diagnostics.log({
      category: 'UI',
      component: 'ProjectView',
      action: 'PROJECT_VIEW_OPENED',
      reason: 'user_click',
      message: 'PROJECT_VIEW_OPENED',
      details: { projectId: selectedProject?.id ?? '', focusSection: focusSection ?? 'none' },
    });
  }

  function closeProjectView() {
    setIsProjectViewOpen(false);
    setProjectViewFocusSection(null);
  }

  // Project Workflow Product Model Clarification Revision 3 (ADR §5.5):
  // opening the editor initializes its working buffer from the currently
  // saved Workspace Prompt (GET /api/workspace-prompt) -- never from the
  // Chat composer's own `prompt` state. The `Prompt` button is disabled
  // without a selected Project/Workspace (below), so the guard here is
  // defensive, matching every other such handler in this file.
  //
  // Implementation Review Finding 1: a request-generation token
  // (promptEditorRequestTokenRef, same pattern as
  // artifactMilestoneLinkMutationRequestTokenRef) is captured here and
  // re-checked before this call's response is ever applied to state. If
  // the editor was closed/reopened, or a newer open/save started, while
  // this fetch was in flight, the token will have moved on and the stale
  // result is discarded instead of silently overwriting a different
  // Workspace's buffer.
  async function openPromptEditor() {
    if (!selectedProject || !selectedWorkspace) return;

    const requestToken = ++promptEditorRequestTokenRef.current;
    setIsPromptEditorOpen(true);
    setPromptEditorError('');
    setIsPromptEditorLoading(true);
    setPromptGeneratorRoles([]);
    setPromptGeneratorTargetRole('');
    setPromptGeneratorIntent('');
    setPromptGeneratorError('');
    try {
      const url = `${apiBase}/api/workspace-prompt?project_id=${encodeURIComponent(selectedProject.id)}&workspace_id=${encodeURIComponent(selectedWorkspace.id)}`;
      // Phase 2 SS5.6: the platform-wide role list, not scoped to
      // project_id/workspace_id -- identical for every Project/Workspace.
      const rolesUrl = `${apiBase}/api/platform-roles`;
      const [response, rolesResponse] = await Promise.all([fetch(url), fetch(rolesUrl)]);
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load the saved Prompt (${response.status}).`);
      }
      const data = (await response.json()) as { text: string };
      if (requestToken !== promptEditorRequestTokenRef.current) return;
      setPromptEditorText(data.text);
      promptEditorSavedTextRef.current = data.text;
      // Role-listing failure degrades to "no role-backed generation
      // offered" rather than failing the whole editor open (SS5.10: no
      // platform roles installed is not an error).
      if (rolesResponse.ok) {
        const rolesData = (await rolesResponse.json()) as { roles: PlatformRoleSummary[] };
        if (requestToken === promptEditorRequestTokenRef.current) {
          setPromptGeneratorRoles(rolesData.roles.map((role) => role.name));
        }
      }
    } catch (error) {
      if (requestToken !== promptEditorRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not load the saved Prompt.';
      setPromptEditorError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'PromptEditor',
        action: 'PROMPT_EDITOR_LOAD_FAILED',
        reason: 'api_response',
        message: 'Prompt editor load failed',
        details: { error: message },
      });
    } finally {
      if (requestToken === promptEditorRequestTokenRef.current) {
        setIsPromptEditorLoading(false);
      }
    }
  }

  // Cancel's exact semantics (ADR §5.5): closes the editor and discards the
  // working buffer's unsaved changes; does not alter the backend-saved
  // Prompt and does not alter the Chat composer. Reused, unchanged, for the
  // Workspace-switch-while-open case, which the ADR states must behave
  // identically to Cancel.
  //
  // Implementation Review Finding 1: also bumps
  // promptEditorRequestTokenRef, so any load/save still in flight for the
  // session being closed can never apply its result afterward.
  function closePromptEditor() {
    promptEditorRequestTokenRef.current += 1;
    setIsPromptEditorOpen(false);
    setPromptEditorText('');
    setPromptEditorError('');
    promptEditorSavedTextRef.current = '';
    setPromptGeneratorRoles([]);
    setPromptGeneratorTargetRole('');
    setPromptGeneratorIntent('');
    setPromptGeneratorError('');
    setIsGeneratingPrompt(false);
    setPendingPromptGeneratorOverwrite(false);
  }

  // Implementation Review Finding 1: same request-generation token guard
  // as openPromptEditor() above, applied to the write path.
  async function savePromptEditor() {
    if (!selectedProject || !selectedWorkspace) return;

    const requestToken = ++promptEditorRequestTokenRef.current;
    setIsPromptEditorSaving(true);
    setPromptEditorError('');
    try {
      const response = await fetch(`${apiBase}/api/workspace-prompt`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: selectedProject.id,
          workspace_id: selectedWorkspace.id,
          text: promptEditorText,
        }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not save the Prompt (${response.status}).`);
      }
      const data = (await response.json()) as { text: string };
      if (requestToken !== promptEditorRequestTokenRef.current) return;
      setPromptEditorText(data.text);
      promptEditorSavedTextRef.current = data.text;
      Diagnostics.log({
        category: 'INFO',
        component: 'PromptEditor',
        action: 'PROMPT_EDITOR_SAVED',
        reason: 'user_click',
        message: 'Prompt saved',
        details: { projectId: selectedProject.id, workspaceId: selectedWorkspace.id, length: promptEditorText.length },
      });
    } catch (error) {
      if (requestToken !== promptEditorRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not save the Prompt.';
      setPromptEditorError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'PromptEditor',
        action: 'PROMPT_EDITOR_SAVE_FAILED',
        reason: 'api_response',
        message: 'Prompt save failed',
        details: { error: message },
      });
    } finally {
      if (requestToken === promptEditorRequestTokenRef.current) {
        setIsPromptEditorSaving(false);
      }
    }
  }

  // Clean's exact semantics (ADR §5.5): clears only the working buffer; no
  // backend effect by itself. The backend-saved Prompt only changes if the
  // user subsequently presses Save with the now-empty buffer.
  function cleanPromptEditorBuffer() {
    setPromptEditorText('');
  }

  // Role-Aware Prompt Builder Phase 1 (ADR SS5.8): if the working buffer
  // already holds unsaved text at the moment Generate is invoked, an
  // explicit confirmation is required before it is replaced -- Generate
  // never proceeds silently over it, mirroring exactly how Revision 3
  // already rejected silently discarding unsaved text on Workspace switch.
  function generateWorkspacePrompt() {
    if (promptEditorText !== promptEditorSavedTextRef.current) {
      setPendingPromptGeneratorOverwrite(true);
      return;
    }
    void performGenerateWorkspacePrompt();
  }

  function confirmPromptGeneratorOverwrite() {
    setPendingPromptGeneratorOverwrite(false);
    void performGenerateWorkspacePrompt();
  }

  function cancelPromptGeneratorOverwrite() {
    setPendingPromptGeneratorOverwrite(false);
  }

  // Reuses promptEditorRequestTokenRef -- the same single generation-token
  // guard already covering Load/Save above -- rather than a second,
  // Generate-specific token (ADR SS5.8: an explicit architectural
  // requirement, not an implementation-detail suggestion).
  async function performGenerateWorkspacePrompt() {
    if (!selectedProject || !selectedWorkspace) return;

    const requestToken = ++promptEditorRequestTokenRef.current;
    setIsGeneratingPrompt(true);
    setPromptGeneratorError('');
    try {
      const response = await fetch(`${apiBase}/api/workspace-prompt/generate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: selectedProject.id,
          workspace_id: selectedWorkspace.id,
          target_role: promptGeneratorTargetRole,
          user_intent: promptGeneratorIntent,
          selected_agent: activeAgentId || null,
        }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not generate a prompt (${response.status}).`);
      }
      const data = (await response.json()) as {
        status: 'ok' | 'missing_prerequisite' | 'agent_error' | 'timeout';
        draft_text: string | null;
        missing_prerequisite: string | null;
        error: string | null;
        agent_id: string;
      };
      if (requestToken !== promptEditorRequestTokenRef.current) return;
      if (data.status === 'ok' && data.draft_text) {
        setPromptEditorText(data.draft_text);
        Diagnostics.log({
          category: 'INFO',
          component: 'PromptEditor',
          action: 'PROMPT_GENERATED',
          reason: 'user_click',
          message: 'Prompt generated',
          details: {
            projectId: selectedProject.id,
            workspaceId: selectedWorkspace.id,
            targetRole: promptGeneratorTargetRole,
            agentId: data.agent_id,
          },
        });
      } else if (data.status === 'missing_prerequisite') {
        setPromptGeneratorError(data.missing_prerequisite || 'A prerequisite is missing.');
      } else {
        setPromptGeneratorError(data.error || 'Could not generate a prompt.');
      }
    } catch (error) {
      if (requestToken !== promptEditorRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not generate a prompt.';
      setPromptGeneratorError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'PromptEditor',
        action: 'PROMPT_GENERATION_FAILED',
        reason: 'api_response',
        message: 'Prompt generation failed',
        details: { error: message },
      });
    } finally {
      // Unconditional, unlike the token-guarded state above: the Generate
      // button is disabled for the whole in-flight duration, so at most one
      // generation call is ever in flight -- this one finishing, however
      // stale its result turned out to be, always means generation is no
      // longer in progress. Guarding this on the token (as Load/Save do for
      // the state they actually apply) would leave the button stuck on
      // "Generating..." whenever a newer Save/Load bumped the shared token
      // first (Implementation Review F2).
      setIsGeneratingPrompt(false);
    }
  }

  // Settings -- Platform Roles Management Phase 3 (ADR SS5.1/SS5.2):
  // Settings' Roles section -- list, view, import, delete. No
  // Workspace/Project dependency anywhere below, unlike Prompt editor's
  // handlers above: the platform role list is the same regardless of what
  // is selected elsewhere in the app.
  function openSettings() {
    setIsSettingsOpen(true);
    setSettingsSelectedRoleId('');
    setSettingsSelectedRoleDetail(null);
    setSettingsRoleDetailError('');
    setSettingsImportError('');
    setPendingDeletePlatformRole(null);
    setDeletePlatformRoleError('');
    void fetchSettingsRoles();
  }

  function closeSettings() {
    setIsSettingsOpen(false);
    setSettingsRoles([]);
    setSettingsRolesError('');
    setSettingsSelectedRoleId('');
    setSettingsSelectedRoleDetail(null);
    setSettingsRoleDetailError('');
    setSettingsImportError('');
    setPendingDeletePlatformRole(null);
    setDeletePlatformRoleError('');
  }

  async function fetchSettingsRoles() {
    setIsSettingsRolesLoading(true);
    setSettingsRolesError('');
    try {
      const response = await fetch(`${apiBase}/api/platform-roles`);
      if (!response.ok) {
        throw new Error(`Could not load platform roles (${response.status}).`);
      }
      const data = (await response.json()) as { roles: PlatformRoleSummary[] };
      setSettingsRoles(data.roles);
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not load platform roles.';
      setSettingsRolesError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'Settings',
        action: 'PLATFORM_ROLES_LOAD_FAILED',
        reason: 'api_response',
        message: 'Platform roles list failed to load',
        details: { error: message },
      });
    } finally {
      setIsSettingsRolesLoading(false);
    }
  }

  async function selectSettingsRole(roleId: string) {
    const requestToken = ++settingsRoleRequestTokenRef.current;
    setSettingsSelectedRoleId(roleId);
    setSettingsSelectedRoleDetail(null);
    setSettingsRoleDetailError('');
    setIsSettingsRoleDetailLoading(true);
    try {
      const response = await fetch(`${apiBase}/api/platform-roles/${encodeURIComponent(roleId)}`);
      if (!response.ok) {
        throw new Error(`Could not load this role (${response.status}).`);
      }
      const data = (await response.json()) as PlatformRoleDetail;
      if (requestToken !== settingsRoleRequestTokenRef.current) return;
      setSettingsSelectedRoleDetail(data);
    } catch (error) {
      if (requestToken !== settingsRoleRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not load this role.';
      setSettingsRoleDetailError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'Settings',
        action: 'PLATFORM_ROLE_DETAIL_LOAD_FAILED',
        reason: 'api_response',
        message: 'Platform role detail failed to load',
        details: { roleId, error: message },
      });
    } finally {
      if (requestToken === settingsRoleRequestTokenRef.current) {
        setIsSettingsRoleDetailLoading(false);
      }
    }
  }

  // ADR SS5.8: name defaults from the file on the backend when omitted
  // here; a name collision (case-insensitive, trimmed) is rejected (409)
  // and surfaced verbatim, never silently overwriting the existing role.
  async function importSettingsRole(file: File, name: string) {
    setIsImportingSettingsRole(true);
    setSettingsImportError('');
    try {
      const formData = new FormData();
      if (name.trim()) {
        formData.append('name', name.trim());
      }
      formData.append('file', file);
      const response = await fetch(`${apiBase}/api/platform-roles/import`, {
        method: 'POST',
        body: formData,
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not import this role (${response.status}).`);
      }
      const data = (await response.json()) as PlatformRoleDetail;
      Diagnostics.log({
        category: 'INFO',
        component: 'Settings',
        action: 'PLATFORM_ROLE_IMPORTED',
        reason: 'user_click',
        message: 'Platform role imported',
        details: { roleId: data.id, name: data.name },
      });
      await fetchSettingsRoles();
      void selectSettingsRole(data.id);
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not import this role.';
      setSettingsImportError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'Settings',
        action: 'PLATFORM_ROLE_IMPORT_FAILED',
        reason: 'api_response',
        message: 'Platform role import failed',
        details: { error: message },
      });
    } finally {
      setIsImportingSettingsRole(false);
    }
  }

  // Phase 3 ADR SS5.4/SS5.5: opens the confirm dialog for one Added role.
  // SettingsOverlay never renders a Delete control for an is_builtin row,
  // so this is not reachable for a built-in role through the UI in
  // practice -- the backend's own guard (PlatformRoleStore.delete_role())
  // remains the real enforcement regardless.
  function requestDeletePlatformRole(role: PlatformRoleSummary) {
    setPendingDeletePlatformRole(role);
    setDeletePlatformRoleError('');
  }

  function cancelDeletePlatformRole() {
    setPendingDeletePlatformRole(null);
    setDeletePlatformRoleError('');
  }

  // Phase 3 ADR SS5.2/SS5.6: on success, refetches the role list the same
  // way importSettingsRole() already does (fetchSettingsRoles()) rather
  // than a separate mechanism, and, if the just-deleted role was the one
  // currently shown in the detail pane, resets that pane to the same
  // empty/placeholder state openSettings()/closeSettings() already reset
  // it to -- not a new reset mechanism. On failure, the confirm dialog
  // stays open with the error shown, mirroring RemoveProjectConfirmModal's
  // own error-stays-open behavior.
  //
  // Implementation Review finding: deleting the role currently selected in
  // selectSettingsRole() (still loading, or already loaded) must also
  // invalidate that role's own in-flight/stale detail request via the
  // same settingsRoleRequestTokenRef guard selectSettingsRole() itself
  // already checks (main.tsx:11436/11447/11450/11462) -- otherwise a
  // late-arriving response for the just-deleted role (now a 404 from the
  // backend) can overwrite this reset's placeholder with a stale "Could
  // not load this role" error. Bumping the token here is the same
  // discipline promptEditorRequestTokenRef already requires across
  // Load/Save/Generate (Phase 1 ADR SS5.8) applied to this second,
  // structurally identical case -- not a new, uncoordinated guard.
  async function confirmDeletePlatformRole() {
    if (!pendingDeletePlatformRole) return;
    const role = pendingDeletePlatformRole;
    setIsDeletingPlatformRole(true);
    setDeletePlatformRoleError('');
    try {
      const response = await fetch(`${apiBase}/api/platform-roles/${encodeURIComponent(role.id)}`, {
        method: 'DELETE',
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not delete this role (${response.status}).`);
      }
      Diagnostics.log({
        category: 'INFO',
        component: 'Settings',
        action: 'PLATFORM_ROLE_DELETED',
        reason: 'user_click',
        message: 'Platform role deleted',
        details: { roleId: role.id, name: role.name },
      });
      setPendingDeletePlatformRole(null);
      if (settingsSelectedRoleId === role.id) {
        settingsRoleRequestTokenRef.current += 1;
        setSettingsSelectedRoleId('');
        setSettingsSelectedRoleDetail(null);
        setSettingsRoleDetailError('');
      }
      await fetchSettingsRoles();
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not delete this role.';
      setDeletePlatformRoleError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'Settings',
        action: 'PLATFORM_ROLE_DELETE_FAILED',
        reason: 'api_response',
        message: 'Platform role delete failed',
        details: { roleId: role.id, error: message },
      });
    } finally {
      setIsDeletingPlatformRole(false);
    }
  }

  // Revision 2: relocated verbatim from the right panel's inline onChange
  // handlers (project-create-form / project-rename-form) -- clearing the
  // relevant bounded-form error as the user edits is existing behavior,
  // preserved unchanged, only moved into named functions since
  // ProjectViewOverlay takes these as props rather than inlining them.
  function updateNewProjectName(value: string) {
    setNewProjectName(value);
    setNewProjectError('');
  }

  function updateNewProjectPath(value: string) {
    setNewProjectPath(value);
    setNewProjectError('');
  }

  function updateRenameProjectValue(value: string) {
    setRenameProjectValue(value);
    setRenameProjectError('');
  }

  // Implementation Review Finding 1: the moment a field actually diverges
  // from server state, mark it dirty so the resync effect/
  // applyServerLifecycleToForm above never overwrites it out from under the
  // user.
  function updateLifecycleFormField(field: keyof LifecycleFormState, value: string) {
    lifecycleFormDirtyFieldsRef.current.add(field);
    setLifecycleForm((current) => ({ ...current, [field]: value }));
  }

  function updateMilestoneFormState(milestoneId: string, form: MilestoneFormState) {
    milestoneFormsDirtyIdsRef.current.add(milestoneId);
    setMilestoneForms((current) => ({ ...current, [milestoneId]: form }));
  }

  // ADR SS5.3/SS5.4/SS9: the same compose-and-insert mechanism Architecture
  // Plan/Project Plan already used when they were direct composer buttons,
  // reused unchanged -- only retargeted from an explicit action inside
  // Project View, which closes once the prompt has been handed to Prompt
  // Craft.
  function useArchitecturePlanAsChatContext() {
    applyWorkspaceAction(composeArchitecturePlanPrompt(selectedProject?.lifecycle));
    closeProjectView();
  }

  function useProjectPlanAsChatContext() {
    applyWorkspaceAction(composeProjectPlanPrompt(selectedProject?.lifecycle));
    closeProjectView();
  }

  // First-Run Guidance Foundation Phase 1 (ADR SS8), narrowed by UI Cleanup:
  // Post-MVP Utilities & Right Panel Cleanup -- the single render path for
  // every workspaceActions entry (now only the "Workspace information"
  // overlay group; the former "Post-MVP utilities" prompt-macro group and
  // its distinct prompt-insertion branch were removed as obsolete).
  // Architecture Plan/Project Plan/Orchestrator no longer render through
  // this shared path -- see the Project workflow group below.
  function renderWorkspaceActionButton(action: WorkspaceActionContribution, onClickOverride?: () => void) {
    return (
      <button
        type="button"
        key={action.label}
        title={action.title}
        disabled={
          onClickOverride
            ? !selectedProject || !selectedWorkspace
            : (action.action === 'activity' ||
                action.action === 'artifacts' ||
                action.action === 'pendingOperations' ||
                action.action === 'files') &&
              (!selectedProject || !selectedWorkspace)
        }
        onClick={() => {
          if (onClickOverride) {
            onClickOverride();
            return;
          }
          if (action.action === 'snapshot') {
            setIsSnapshotPanelOpen(true);
            void fetchWorkspaceSnapshot();
            return;
          }
          if (action.action === 'tools') {
            setIsToolsOverlayOpen(true);
            void fetchTools();
            return;
          }
          if (action.action === 'pendingOperations') {
            setPendingOperationsError('');
            setIsPendingOperationsOverlayOpen(true);
            void fetchPendingOperations();
            return;
          }
          if (action.action === 'activity') {
            setWorkspaceActivity(null);
            setActivityError('');
            setIsActivityPanelOpen(true);
            void loadWorkspaceActivityTimeline();
            return;
          }
          if (action.action === 'artifacts') {
            setWorkspaceArtifacts(null);
            setArtifactsError('');
            setIsArtifactsPanelOpen(true);
            void loadWorkspaceArtifacts();
            return;
          }
          if (action.action === 'files') {
            setIsProjectFilesOverlayOpen(true);
            return;
          }
        }}
      >
        {action.label}
      </button>
    );
  }

  function addPendingAttachments(fileList: FileList | File[]) {
    const files = Array.from(fileList).filter(isUploadableFile);
    if (files.length === 0) return;

    const nextAttachments = files.map((file) => ({ id: createId(), file }));
    setPendingAttachments((current) => [...current, ...nextAttachments]);
    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_ADDED',
      reason: 'user_select',
      message: 'ATTACHMENT_ADDED',
      details: { count: nextAttachments.length, filenames: nextAttachments.map((attachment) => attachment.file.name) },
    });
  }

  function removePendingAttachment(attachmentId: string) {
    const attachment = pendingAttachments.find((item) => item.id === attachmentId);
    setPendingAttachments((current) => current.filter((item) => item.id !== attachmentId));
    if (attachmentInputRef.current) {
      attachmentInputRef.current.value = '';
    }
    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_REMOVED',
      reason: 'user_click',
      message: 'ATTACHMENT_REMOVED',
      details: { attachmentId, filename: attachment?.file.name ?? '' },
    });
  }

  function addPendingArtifactInput(artifact: ArtifactReference) {
    setPendingArtifactInputs((current) => {
      if (current.some((item) => item.id === artifact.id)) return current;
      if (current.length >= MAX_PENDING_ARTIFACT_INPUTS) return current;
      return [...current, artifact];
    });
    Diagnostics.log({
      category: 'CHAT',
      component: 'ArtifactInputs',
      action: 'ARTIFACT_INPUT_ADDED',
      reason: 'user_click',
      message: 'ARTIFACT_INPUT_ADDED',
      details: { artifactId: artifact.id, filename: artifact.filename },
    });
  }

  function removePendingArtifactInput(artifactId: string) {
    setPendingArtifactInputs((current) => current.filter((item) => item.id !== artifactId));
    Diagnostics.log({
      category: 'CHAT',
      component: 'ArtifactInputs',
      action: 'ARTIFACT_INPUT_REMOVED',
      reason: 'user_click',
      message: 'ARTIFACT_INPUT_REMOVED',
      details: { artifactId },
    });
  }

  async function uploadPendingAttachments(context: { promptLength: number }) {
    if (pendingAttachments.length === 0) return [];

    const uploadUrl = `${apiBase}/api/attachments`;
    const uploadRequestId = createId();
    const uploadStartedAt = performance.now();
    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_FILE_VALIDATION_STARTED',
      reason: 'send_prompt',
      message: 'ATTACHMENT_FILE_VALIDATION_STARTED',
      details: {
        selectedChatId,
        chatId: selectedChatId,
        uploadRequestId,
        requestId: uploadRequestId,
        pendingAttachmentCount: pendingAttachments.length,
        attachments: pendingAttachments.map(summarizePendingAttachment),
      },
    });
    const invalidAttachments = pendingAttachments.filter((attachment) => !isUploadableFile((attachment as PendingAttachment & { file?: unknown }).file));
    if (invalidAttachments.length > 0) {
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Attachments',
        action: 'ATTACHMENT_FILE_INVALID',
        reason: 'invalid_file',
        message: 'ATTACHMENT_FILE_INVALID',
        details: {
          selectedChatId,
          chatId: selectedChatId,
          uploadRequestId,
          requestId: uploadRequestId,
          pendingAttachmentCount: pendingAttachments.length,
          invalidAttachments: invalidAttachments.map(summarizePendingAttachment),
        },
      });
      throw new AttachmentUploadError('Please re-attach this file.');
    }
    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_FILE_VALIDATED',
      reason: 'send_prompt',
      message: 'ATTACHMENT_FILE_VALIDATED',
      details: {
        selectedChatId,
        chatId: selectedChatId,
        uploadRequestId,
        requestId: uploadRequestId,
        pendingAttachmentCount: pendingAttachments.length,
      },
    });
    const uploadFiles = pendingAttachments.map((attachment) => ({
      filename: attachment.file.name,
      size: attachment.file.size,
      mimeType: attachment.file.type || 'application/octet-stream',
    }));
    const formData = new FormData();
    pendingAttachments.forEach((attachment) => {
      Diagnostics.log({
        category: 'CHAT',
        component: 'Attachments',
        action: 'ATTACHMENT_FORM_DATA_APPEND_STARTED',
        reason: 'send_prompt',
        message: 'ATTACHMENT_FORM_DATA_APPEND_STARTED',
        details: {
          selectedChatId,
          chatId: selectedChatId,
          uploadRequestId,
          requestId: uploadRequestId,
          attachment: summarizePendingAttachment(attachment),
        },
      });
      formData.append('files', attachment.file, attachment.file.name);
    });
    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_FORM_DATA_READY',
      reason: 'send_prompt',
      message: 'ATTACHMENT_FORM_DATA_READY',
      details: {
        selectedChatId,
        chatId: selectedChatId,
        uploadRequestId,
        requestId: uploadRequestId,
        pendingAttachmentCount: pendingAttachments.length,
        files: uploadFiles,
      },
    });

    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_UPLOAD_STARTED',
      reason: 'send_prompt',
      message: 'ATTACHMENT_UPLOAD_STARTED',
      details: {
        selectedChatId,
        chatId: selectedChatId,
        isSending: true,
        promptLength: context.promptLength,
        pendingAttachmentCount: pendingAttachments.length,
        uploadedAttachmentCount: 0,
        uploadRequestId,
        requestId: uploadRequestId,
        files: uploadFiles,
      },
    });

    let response: Response;
    const uploadRequestController = new AbortController();
    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_UPLOAD_TIMEOUT_CREATED',
      reason: 'send_prompt',
      message: 'ATTACHMENT_UPLOAD_TIMEOUT_CREATED',
      details: {
        selectedChatId,
        chatId: selectedChatId,
        uploadRequestId,
        requestId: uploadRequestId,
        timeoutMs: attachmentUploadTimeoutMs,
      },
    });
    const uploadRequestTimeoutId = window.setTimeout(() => uploadRequestController.abort(), attachmentUploadTimeoutMs);
    try {
      Diagnostics.log({
        category: 'CHAT',
        component: 'Attachments',
        action: 'ATTACHMENT_UPLOAD_FETCH_STARTED',
        reason: 'send_prompt',
        message: 'ATTACHMENT_UPLOAD_FETCH_STARTED',
        details: {
          uploadUrl,
          selectedChatId,
          chatId: selectedChatId,
          uploadRequestId,
          requestId: uploadRequestId,
          pendingAttachmentCount: pendingAttachments.length,
          files: uploadFiles,
        },
      });
      response = await fetch(uploadUrl, {
        method: 'POST',
        headers: { 'X-ADC-Request-ID': uploadRequestId },
        body: formData,
        signal: uploadRequestController.signal,
      });
    } catch (error) {
      const message =
        error instanceof DOMException && error.name === 'AbortError'
          ? `timed out after ${Math.round(attachmentUploadTimeoutMs / 1000)} seconds`
          : error instanceof Error
            ? error.message
            : 'network error';
      const durationMs = Math.round(performance.now() - uploadStartedAt);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Attachments',
        action: 'ATTACHMENT_UPLOAD_REQUEST_FAILED',
        reason: 'network_error',
        message: 'ATTACHMENT_UPLOAD_REQUEST_FAILED',
        details: { uploadUrl, uploadRequestId, durationMs, selectedChatId, chatId: selectedChatId, files: uploadFiles, error: message },
      });
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Attachments',
        action: 'ATTACHMENT_UPLOAD_FAILED',
        reason: 'network_error',
        message: 'ATTACHMENT_UPLOAD_FAILED',
        details: {
          uploadUrl,
          uploadRequestId,
          requestId: uploadRequestId,
          durationMs,
          selectedChatId,
          chatId: selectedChatId,
          isSending: true,
          promptLength: context.promptLength,
          pendingAttachmentCount: pendingAttachments.length,
          uploadedAttachmentCount: 0,
          files: uploadFiles,
          error: message,
        },
      });
      throw new AttachmentUploadError(`Attachment upload request failed: ${message}`);
    } finally {
      window.clearTimeout(uploadRequestTimeoutId);
    }

    const responseText = await response.text();
    const durationMs = Math.round(performance.now() - uploadStartedAt);
    if (!response.ok) {
      let responseDetail = responseText.trim();
      try {
        const parsed = JSON.parse(responseText) as { detail?: unknown };
        if (typeof parsed.detail === 'string') responseDetail = parsed.detail;
      } catch {
        // Keep the raw response body for diagnostics.
      }
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Attachments',
        action: 'ATTACHMENT_UPLOAD_FAILED',
        reason: 'api_response',
        message: 'ATTACHMENT_UPLOAD_FAILED',
        details: {
          status: response.status,
          uploadUrl,
          uploadRequestId,
          requestId: uploadRequestId,
          durationMs,
          selectedChatId,
          chatId: selectedChatId,
          isSending: true,
          promptLength: context.promptLength,
          pendingAttachmentCount: pendingAttachments.length,
          uploadedAttachmentCount: 0,
          files: uploadFiles,
          responseBody: responseText,
          responseDetail,
          error: responseDetail || `status ${response.status}`,
        },
      });
      const uploadMessage =
        response.status === 404
          ? 'The upload endpoint for attachments was not found. Restart the backend and try again.'
          : `Attachment upload failed with status ${response.status}${responseDetail ? `: ${responseDetail}` : ''} (request ${uploadRequestId}, ${durationMs} ms)`;
      throw new AttachmentUploadError(uploadMessage);
    }

    let data: { attachments: AttachmentMetadata[] };
    try {
      data = JSON.parse(responseText) as { attachments: AttachmentMetadata[] };
    } catch (error) {
      const message = error instanceof Error ? error.message : 'invalid JSON response';
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Attachments',
        action: 'ATTACHMENT_UPLOAD_FAILED',
        reason: 'parse_error',
        message: 'ATTACHMENT_UPLOAD_FAILED',
        details: {
          uploadUrl,
          uploadRequestId,
          requestId: uploadRequestId,
          durationMs,
          selectedChatId,
          chatId: selectedChatId,
          isSending: true,
          promptLength: context.promptLength,
          pendingAttachmentCount: pendingAttachments.length,
          uploadedAttachmentCount: 0,
          files: uploadFiles,
          responseBody: responseText,
          error: message,
        },
      });
      throw new AttachmentUploadError(`Attachment upload returned an unusable response: ${message}`);
    }
    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_UPLOADED',
      reason: 'api_response',
      message: 'ATTACHMENT_UPLOADED',
      details: {
        count: data.attachments.length,
        attachmentIds: data.attachments.map((attachment) => attachment.id),
        uploadRequestId,
        requestId: uploadRequestId,
        durationMs,
        selectedChatId,
        chatId: selectedChatId,
        promptLength: context.promptLength,
      },
    });
    Diagnostics.log({
      category: 'CHAT',
      component: 'Attachments',
      action: 'ATTACHMENT_UPLOAD_COMPLETED',
      reason: 'api_response',
      message: 'ATTACHMENT_UPLOAD_COMPLETED',
      details: {
        selectedChatId,
        chatId: selectedChatId,
        isSending: true,
        promptLength: context.promptLength,
        pendingAttachmentCount: pendingAttachments.length,
        uploadedAttachmentCount: data.attachments.length,
        attachmentIds: data.attachments.map((attachment) => attachment.id),
        uploadRequestId,
        requestId: uploadRequestId,
        durationMs,
      },
    });
    return data.attachments;
  }

  async function fetchWorkspaceMemoryDocuments() {
    if (!selectedProject || !selectedWorkspace) {
      setWorkspaceMemoryDocuments([]);
      return;
    }

    try {
      const url = `${apiBase}/api/workspace-memory?project_id=${encodeURIComponent(selectedProject.id)}&workspace_id=${encodeURIComponent(selectedWorkspace.id)}`;
      const response = await fetch(url);
      if (!response.ok) throw new Error(`Could not list workspace memory documents (${response.status}).`);
      const data = (await response.json()) as { documents: WorkspaceMemoryDocument[] };
      setWorkspaceMemoryDocuments(data.documents);
    } catch (error) {
      Diagnostics.log({
        category: 'NETWORK',
        component: 'WorkspaceMemory',
        action: 'WORKSPACE_MEMORY_LIST_FAILED',
        reason: 'api_response',
        message: 'WORKSPACE_MEMORY_LIST_FAILED',
        details: { error: error instanceof Error ? error.message : String(error) },
      });
    }
  }

  async function fetchWorkspaceSnapshot() {
    if (!selectedProject || !selectedWorkspace) {
      setWorkspaceSnapshot(null);
      setWorkspaceSnapshotError('Select a project and workspace first.');
      return;
    }

    return fetchWorkspaceSnapshotFor(selectedProject.id, selectedWorkspace.id);
  }

  // Phase 9 ADR SS5.3: SnapshotPanel navigation calls this directly, with
  // the just-selected Project/Workspace id, instead of
  // fetchWorkspaceSnapshot() -- selectProject()/selectWorkspace()'s own
  // setSelectedProjectId/setSelectedWorkspaceId calls have not re-rendered
  // yet at the point navigation fires, so selectedProject/selectedWorkspace
  // (memoized off that state) would still read the previous selection.
  async function fetchWorkspaceSnapshotFor(projectId: string, workspaceId: string) {
    setIsSnapshotLoading(true);
    setWorkspaceSnapshotError('');
    try {
      const url = `${apiBase}/api/workspace-snapshot?project_id=${encodeURIComponent(projectId)}&workspace_id=${encodeURIComponent(workspaceId)}`;
      const response = await fetch(url);
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load workspace snapshot (${response.status}).`);
      }
      const data = (await response.json()) as WorkspaceSnapshot;
      setWorkspaceSnapshot(data);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'WorkspaceSnapshot',
        action: 'WORKSPACE_SNAPSHOT_LOADED',
        reason: 'api_response',
        message: 'Workspace snapshot loaded',
        details: {
          projectId: data.project_id,
          workspaceId: data.workspace_id,
          memoryDocumentCount: data.memory_document_count,
          artifactCount: data.artifact_count,
          activeRuntimeSessionCount: data.active_runtime_sessions.length,
        },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not load workspace snapshot.';
      setWorkspaceSnapshotError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'WorkspaceSnapshot',
        action: 'WORKSPACE_SNAPSHOT_LOAD_FAILED',
        reason: 'api_response',
        message: 'Workspace snapshot load failed',
        details: { error: message },
      });
    } finally {
      setIsSnapshotLoading(false);
    }
  }

  // Workspace Activity Timeline UI Foundation Phase 1. Mirrors
  // fetchWorkspaceSnapshot()'s guard/loading/error/Diagnostics.log
  // conventions, plus the same clear-before-fetch discipline
  // loadChats() already established (never show a stale response while
  // a new request is in flight), plus a request-token guard so a
  // delayed response from a superseded call (an old Workspace, or an
  // earlier Refresh click) can never repopulate state after something
  // newer has already started or the Workspace has changed.
  async function loadWorkspaceActivityTimeline() {
    const requestToken = ++activityRequestTokenRef.current;
    setWorkspaceActivity(null);
    setActivityError('');

    if (!selectedProject || !selectedWorkspace) {
      setActivityError('Select a project and workspace first.');
      return;
    }

    setIsActivityLoading(true);
    try {
      const url = `${apiBase}/api/workspace-timeline?project_id=${encodeURIComponent(selectedProject.id)}&workspace_id=${encodeURIComponent(selectedWorkspace.id)}&limit=50`;
      const response = await fetch(url);
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load workspace activity (${response.status}).`);
      }
      const data = (await response.json()) as WorkspaceActivityTimelineResponse;
      if (requestToken !== activityRequestTokenRef.current) return;
      setWorkspaceActivity(data);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'WorkspaceActivityTimeline',
        action: 'WORKSPACE_ACTIVITY_TIMELINE_LOADED',
        reason: 'api_response',
        message: 'Workspace activity timeline loaded',
        details: {
          projectId: data.project_id,
          workspaceId: data.workspace_id,
          entryCount: data.entries.length,
          sourceErrorCount: data.source_errors.length,
        },
      });
    } catch (error) {
      if (requestToken !== activityRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not load workspace activity.';
      setActivityError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'WorkspaceActivityTimeline',
        action: 'WORKSPACE_ACTIVITY_TIMELINE_LOAD_FAILED',
        reason: 'api_response',
        message: 'Workspace activity timeline load failed',
        details: { error: message },
      });
    } finally {
      if (requestToken === activityRequestTokenRef.current) setIsActivityLoading(false);
    }
  }

  // Closing must invalidate any in-flight request the same way a
  // Workspace change already does -- otherwise a response that started
  // before Close could still land afterward and set hidden state. This
  // was not previously visible (reopening already clears state before
  // rendering anything), but it left unnecessary stale state around and
  // was inconsistent with the Workspace-change cleanup effect.
  function closeWorkspaceActivity() {
    activityRequestTokenRef.current += 1;
    setIsActivityPanelOpen(false);
    setWorkspaceActivity(null);
    setActivityError('');
    setIsActivityLoading(false);
  }

  // Workspace Overview and Work Result Projection Foundation (docs/decisions/
  // workspace-overview-work-result-projection-foundation-adr.md SS3.5):
  // reads only already-existing, already-bounded APIs -- no new backend
  // endpoint. Reuses fetchWorkspaceSnapshot()/loadWorkspaceArtifacts()
  // directly for Current Goal/Workspace State/Artifacts (the same cached
  // global state Snapshot/Artifacts overlays already own), and fetches
  // Chat Run History + Agent Interaction Session History + Workspace
  // Timeline (the only existing read path over Terminal Execution History)
  // itself, since no existing overlay reads those yet. Decisions are
  // fetched only for the workspaceOverviewDecisionsSessionLimit most
  // recent Agent Interaction sessions -- there is no bulk decisions
  // endpoint, and this ADR does not authorize adding one (SS3.5/SS6).
  // Mirrors loadWorkspaceActivityTimeline()'s guard/token/Diagnostics.log
  // conventions.
  async function loadWorkspaceOverview() {
    const requestToken = ++workspaceOverviewRequestTokenRef.current;
    setWorkspaceOverviewError('');
    setWorkspaceOverviewChatRuns([]);
    setWorkspaceOverviewAgentInteractionSessions([]);
    setWorkspaceOverviewDecisions([]);
    setWorkspaceOverviewDecisionsFetchedSessionIds([]);
    setWorkspaceOverviewProposalDecisions([]);
    setWorkspaceOverviewTimeline(null);

    if (!selectedProject || !selectedWorkspace) {
      setWorkspaceOverviewError('Select a project and workspace first.');
      return;
    }

    setIsWorkspaceOverviewLoading(true);
    void fetchWorkspaceSnapshot();
    void loadWorkspaceArtifacts();

    try {
      const projectId = encodeURIComponent(selectedProject.id);
      const workspaceId = encodeURIComponent(selectedWorkspace.id);

      const [chatRunsResponse, agentInteractionResponse, timelineResponse] = await Promise.all([
        fetch(
          `${apiBase}/api/chat-runs/history?project_id=${projectId}&workspace_id=${workspaceId}&limit=${workspaceOverviewRecentWorkResultsLimit}`,
        ),
        fetch(
          `${apiBase}/api/agent-interaction/executions?project_id=${projectId}&workspace_id=${workspaceId}&limit=${workspaceOverviewRecentWorkResultsLimit}`,
        ),
        fetch(`${apiBase}/api/workspace-timeline?project_id=${projectId}&workspace_id=${workspaceId}&limit=50`),
      ]);

      if (!chatRunsResponse.ok) {
        const errorBody = (await chatRunsResponse.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load chat run history (${chatRunsResponse.status}).`);
      }
      if (!agentInteractionResponse.ok) {
        const errorBody = (await agentInteractionResponse.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load Agent Task history (${agentInteractionResponse.status}).`);
      }
      if (!timelineResponse.ok) {
        const errorBody = (await timelineResponse.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load Workspace timeline (${timelineResponse.status}).`);
      }

      const chatRunsData = (await chatRunsResponse.json()) as ChatRunHistoryListResponse;
      const agentInteractionData = (await agentInteractionResponse.json()) as AgentInteractionSessionHistoryListResponse;
      const timelineData = (await timelineResponse.json()) as WorkspaceActivityTimelineResponse;

      const recentSessions = [...agentInteractionData.executions]
        .sort((a, b) => b.completed_at.localeCompare(a.completed_at))
        .slice(0, workspaceOverviewDecisionsSessionLimit);

      const decisionResponses = await Promise.all(
        recentSessions.map((session) =>
          fetch(
            `${apiBase}/api/agent-interaction/executions/${encodeURIComponent(session.session_id)}/decisions?project_id=${projectId}&workspace_id=${workspaceId}&limit=20`,
          ),
        ),
      );
      const decisionLists = await Promise.all(
        decisionResponses.map(async (response) => {
          if (!response.ok) return [] as AgentInteractionDecisionHistoryRecord[];
          const data = (await response.json().catch(() => null)) as AgentInteractionDecisionHistoryListResponse | null;
          return data && Array.isArray(data.decisions) ? data.decisions : [];
        }),
      );

      // Workspace Update Proposal Decision History Frontend Phase 2: a
      // bounded, Workspace-scoped read over the existing GET endpoint from
      // Backend Phase 1. Degrades gracefully like the per-session Agent
      // Interaction decision fetches above -- a failure here narrows this
      // one source to empty rather than failing the whole Overview load.
      const proposalDecisionsResponse = await fetch(
        `${apiBase}/api/workspace-update-proposal-decisions?project_id=${projectId}&workspace_id=${workspaceId}&limit=${workspaceOverviewRecentWorkResultsLimit}`,
      ).catch(() => null);
      const proposalDecisionsData =
        proposalDecisionsResponse && proposalDecisionsResponse.ok
          ? ((await proposalDecisionsResponse.json().catch(() => null)) as WorkspaceUpdateProposalDecisionListResponse | null)
          : null;
      const proposalDecisions =
        proposalDecisionsData && Array.isArray(proposalDecisionsData.decisions) ? proposalDecisionsData.decisions : [];

      if (requestToken !== workspaceOverviewRequestTokenRef.current) return;
      setWorkspaceOverviewChatRuns(chatRunsData.executions);
      setWorkspaceOverviewAgentInteractionSessions(agentInteractionData.executions);
      setWorkspaceOverviewDecisions(decisionLists.flat());
      setWorkspaceOverviewDecisionsFetchedSessionIds(recentSessions.map((session) => session.session_id));
      setWorkspaceOverviewProposalDecisions(proposalDecisions);
      setWorkspaceOverviewTimeline(timelineData);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'WorkspaceOverview',
        action: 'WORKSPACE_OVERVIEW_LOADED',
        reason: 'api_response',
        message: 'Workspace overview loaded',
        details: {
          projectId: selectedProject.id,
          workspaceId: selectedWorkspace.id,
          chatRunCount: chatRunsData.executions.length,
          agentInteractionCount: agentInteractionData.executions.length,
          decisionCount: decisionLists.flat().length,
        },
      });
    } catch (error) {
      if (requestToken !== workspaceOverviewRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not load Workspace Overview.';
      setWorkspaceOverviewError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'WorkspaceOverview',
        action: 'WORKSPACE_OVERVIEW_LOAD_FAILED',
        reason: 'api_response',
        message: 'Workspace overview load failed',
        details: { error: message },
      });
    } finally {
      if (requestToken === workspaceOverviewRequestTokenRef.current) setIsWorkspaceOverviewLoading(false);
    }
  }

  function closeWorkspaceOverview() {
    workspaceOverviewRequestTokenRef.current += 1;
    setIsWorkspaceOverviewOpen(false);
    setWorkspaceOverviewError('');
    setWorkspaceOverviewChatRuns([]);
    setWorkspaceOverviewAgentInteractionSessions([]);
    setWorkspaceOverviewDecisions([]);
    setWorkspaceOverviewDecisionsFetchedSessionIds([]);
    setWorkspaceOverviewProposalDecisions([]);
    setWorkspaceOverviewTimeline(null);
    setIsWorkspaceOverviewLoading(false);
    orchestratorRecommendationRequestTokenRef.current += 1;
    setIsOrchestratorRecommendationLoading(false);
    setOrchestratorRecommendationError('');
    setOrchestratorRecommendationText(null);
    setOrchestratorRecommendationAgentId(null);
  }

  // User-invoked Orchestrator Foundation Phase 1 (docs/decisions/
  // user-invoked-orchestrator-foundation-phase1-adr.md): explicit
  // user-triggered call only -- never invoked from loadWorkspaceOverview()
  // or any other existing action (ADR SS4.4). agentId is optional so a
  // caller with no chat open yet in this Workspace can omit it and let
  // the backend fall back to get_default_agent_id() (ADR SS4.3, F3),
  // exactly as POST /api/chats already does.
  async function requestOrchestratorRecommendation(agentId: string | null) {
    if (!selectedProject || !selectedWorkspace) return;
    if (isOrchestratorRecommendationLoading) return;

    const requestToken = ++orchestratorRecommendationRequestTokenRef.current;
    setIsOrchestratorRecommendationLoading(true);
    setOrchestratorRecommendationError('');

    try {
      const response = await fetch(`${apiBase}/api/workspace-orchestrator/recommendation`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: selectedProject.id,
          workspace_id: selectedWorkspace.id,
          selected_agent: agentId,
        }),
      });
      if (requestToken !== orchestratorRecommendationRequestTokenRef.current) return;

      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not get a recommendation (${response.status}).`);
      }

      const data = (await response.json()) as OrchestratorRecommendationResult;
      if (requestToken !== orchestratorRecommendationRequestTokenRef.current) return;

      if (data.status === 'ok') {
        setOrchestratorRecommendationText(data.recommendation);
        setOrchestratorRecommendationAgentId(data.agent_id);
      } else {
        setOrchestratorRecommendationError(data.error || 'The agent could not produce a recommendation.');
        setOrchestratorRecommendationAgentId(data.agent_id);
      }
    } catch (error) {
      if (requestToken !== orchestratorRecommendationRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not get a recommendation.';
      setOrchestratorRecommendationError(message);
    } finally {
      if (requestToken === orchestratorRecommendationRequestTokenRef.current) setIsOrchestratorRecommendationLoading(false);
    }
  }

  // Smallest local guard against acting on a Timeline response that no
  // longer belongs to the currently selected Workspace -- not a general
  // authorization framework, just a direct comparison against the
  // already-loaded response's own project_id/workspace_id. In practice
  // the Workspace-change effect already closes/clears the overlay before
  // this could be reached, but Open Chat/Open Artifact re-check it
  // explicitly rather than trusting that timing.
  function isWorkspaceActivityStillCurrent(): boolean {
    if (!selectedProject || !selectedWorkspace || !workspaceActivity) return false;
    return (
      workspaceActivity.project_id === selectedProject.id && workspaceActivity.workspace_id === selectedWorkspace.id
    );
  }

  function openWorkspaceActivityChat(chatId: string) {
    if (!isWorkspaceActivityStillCurrent()) {
      setIsActivityPanelOpen(false);
      setWorkspaceActivity(null);
      setActivityError('');
      return;
    }

    // Reuse the existing Workspace-scoped chats list and the existing
    // selectChat() path -- no Timeline-specific message fetch, no new
    // chat is ever created, and Chat ownership resolution is untouched.
    const chat = chats.find((item) => item.id === chatId);
    if (!chat) {
      setActivityError('This chat is no longer available in the current Workspace.');
      return;
    }

    void selectChat(chat);
    setIsActivityPanelOpen(false);
    setWorkspaceActivity(null);
    setActivityError('');
  }

  function openWorkspaceActivityArtifact(artifactId: string, filename: string, mimeType: string | undefined) {
    if (!isWorkspaceActivityStillCurrent()) {
      setIsActivityPanelOpen(false);
      setWorkspaceActivity(null);
      setActivityError('');
      return;
    }

    // Reuse the existing openArtifact()/artifactUrl() flow unchanged --
    // it only reads .id (URL) and .filename (its own Diagnostics log), so
    // a minimal reference built from already-known Timeline fields is
    // enough; no new Artifact detail screen or backend call is added.
    // openArtifact() opens a new tab, so the Activity overlay stays open.
    openArtifact({ id: artifactId, filename, mime_type: mimeType ?? '', size: 0 });
  }

  // Milestone Activity Linkage Foundation Phase 1 (docs/decisions/
  // milestone-activity-linkage-foundation-phase1-adr.md): the lightweight
  // bulk link list for the active Project/Workspace (ADR Option B) --
  // loaded by the Project/Workspace-change effect above, not by opening
  // the Artifacts Overlay. Clear-before-fetch, same as
  // loadWorkspaceArtifacts() below, so a context switch never leaves a
  // previous context's badges/counts visible while the new fetch is in
  // flight. Uses its own request token, independent of
  // artifactsRequestTokenRef/artifactDeleteRequestTokenRef/
  // artifactMilestoneLinkMutationRequestTokenRef, so none of those four
  // request classes can ever be judged against another's token.
  async function loadArtifactMilestoneLinks() {
    const requestToken = ++artifactMilestoneLinksRequestTokenRef.current;
    setArtifactMilestoneLinks({});
    setArtifactMilestoneLinksError('');

    if (!selectedProject || !selectedWorkspace) return;
    const requestedProjectId = selectedProject.id;
    const requestedWorkspaceId = selectedWorkspace.id;

    setIsArtifactMilestoneLinksLoading(true);
    try {
      const url = `${apiBase}/api/artifact-milestone-links?project_id=${encodeURIComponent(requestedProjectId)}&workspace_id=${encodeURIComponent(requestedWorkspaceId)}`;
      const response = await fetch(url);
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load milestone links (${response.status}).`);
      }
      // Bounded success-path parsing (does not reproduce TD-001's gap):
      // .catch(() => null) means a 200 response with an invalid JSON body
      // degrades to the same bounded error below instead of throwing an
      // unbounded, browser-internal SyntaxError message.
      const data = (await response.json().catch(() => null)) as ArtifactMilestoneLinkListResponse | null;
      if (requestToken !== artifactMilestoneLinksRequestTokenRef.current) return;
      if (!data) {
        throw new Error('Could not load milestone links: unexpected response.');
      }
      // Defensive, per-field validation (does not reproduce TD-002's
      // unchecked-field pattern): a malformed individual entry is skipped,
      // not allowed to produce a partially-typed map entry or throw during
      // a later render. Ownership is re-checked here too, not just typed --
      // an entry structurally valid but claiming a different project_id/
      // workspace_id than the one just requested must not be accepted
      // merely because its fields happen to be strings.
      const nextLinks: Record<string, ArtifactMilestoneLink> = {};
      if (Array.isArray(data.links)) {
        for (const entry of data.links) {
          if (
            entry &&
            typeof entry.artifact_id === 'string' &&
            typeof entry.milestone_id === 'string' &&
            entry.project_id === requestedProjectId &&
            entry.workspace_id === requestedWorkspaceId
          ) {
            nextLinks[entry.artifact_id] = entry;
          }
        }
      }
      setArtifactMilestoneLinks(nextLinks);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ArtifactMilestoneLink',
        action: 'ARTIFACT_MILESTONE_LINKS_LOADED',
        reason: 'api_response',
        message: 'Artifact milestone links loaded',
        details: {
          projectId: requestedProjectId,
          workspaceId: requestedWorkspaceId,
          linkCount: Object.keys(nextLinks).length,
        },
      });
    } catch (error) {
      if (requestToken !== artifactMilestoneLinksRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not load milestone links.';
      setArtifactMilestoneLinksError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'ArtifactMilestoneLink',
        action: 'ARTIFACT_MILESTONE_LINKS_LOAD_FAILED',
        reason: 'api_response',
        message: 'Artifact milestone links load failed',
        details: { error: message },
      });
    } finally {
      if (requestToken === artifactMilestoneLinksRequestTokenRef.current) setIsArtifactMilestoneLinksLoading(false);
    }
  }

  // Milestone Activity Linkage Foundation Phase 1: opens/updates/closes
  // the link selector. Temporary overlay-interaction state only -- never
  // touches artifactMilestoneLinks itself (ADR SS5/SS10).
  function openMilestoneLinkSelector(artifact: ArtifactMetadata) {
    const existingLink = artifactMilestoneLinks[artifact.id];
    const currentMilestones = selectedProject?.lifecycle.milestones ?? [];
    // Only preselect the existing link's milestone_id if it actually
    // matches a currently-loaded Milestone -- an "Unknown milestone" link
    // (deleted/foreign/stale milestone_id) must not preselect an id the
    // <select> has no matching <option> for, which would otherwise leave
    // Save enabled (selectedMilestoneId non-empty) while nothing is
    // visibly selected in the dropdown. Leaving it unselected instead
    // forces an explicit, valid choice, exactly like linking a
    // never-linked Artifact.
    const preselectedMilestoneId =
      existingLink && currentMilestones.some((milestone) => milestone.id === existingLink.milestone_id)
        ? existingLink.milestone_id
        : '';
    setLinkMutationError('');
    setMilestoneLinkSelector({
      artifactId: artifact.id,
      artifactFilename: artifact.filename,
      milestoneId: preselectedMilestoneId,
    });
  }

  // Backdrop-click-to-cancel is deliberately allowed here even while a
  // mutation is submitting (unlike the disabled Cancel *button*), the
  // same way closing the whole Artifacts Overlay is allowed during a
  // pending mutation -- and for the same reason: the selector's own
  // backdrop is the only dismissal a user can actually reach once
  // submitting (its full-viewport backdrop physically covers the
  // Artifacts Overlay underneath, including its Close button). Applies
  // the identical abandon semantics as closeWorkspaceArtifacts(): a
  // still-in-flight, still-same-context mutation's eventual success must
  // still update artifactMilestoneLinks silently; only a later failure's
  // bounded error is suppressed, since the user already left this
  // interaction.
  function closeMilestoneLinkSelector() {
    if (mutatingLinkArtifactId !== '') {
      artifactMilestoneLinkMutationAbandonedRef.current = true;
    }
    setMilestoneLinkSelector(undefined);
  }

  function selectMilestoneLinkChoice(milestoneId: string) {
    setMilestoneLinkSelector((current) => (current ? { ...current, milestoneId } : current));
  }

  // Server-confirmed only: the link map is written exclusively from the
  // validated PUT response body, never optimistically before the request
  // resolves and never by re-deriving from milestoneLinkSelector. Uses its
  // own artifactMilestoneLinkMutationRequestTokenRef, independent of the
  // list-load token, matching deleteWorkspaceArtifact()'s own independent-
  // token rationale below.
  async function confirmMilestoneLink() {
    if (!selectedProject || !selectedWorkspace) return;
    if (!milestoneLinkSelector || !milestoneLinkSelector.milestoneId) return;
    const { artifactId, milestoneId } = milestoneLinkSelector;
    const projectId = selectedProject.id;
    const workspaceId = selectedWorkspace.id;

    const requestToken = ++artifactMilestoneLinkMutationRequestTokenRef.current;
    artifactMilestoneLinkMutationAbandonedRef.current = false;
    setMutatingLinkArtifactId(artifactId);
    setLinkMutationError('');
    Diagnostics.log({
      category: 'UI',
      component: 'ArtifactMilestoneLink',
      action: 'ARTIFACT_MILESTONE_LINK_STARTED',
      reason: 'user_click',
      message: 'ARTIFACT_MILESTONE_LINK_STARTED',
      details: { projectId, workspaceId, artifactId, milestoneId },
    });

    try {
      const data = await putArtifactMilestoneLink({ artifactId, milestoneId, projectId, workspaceId });
      if (requestToken !== artifactMilestoneLinkMutationRequestTokenRef.current) return;
      // Milestone counters are never mutated separately -- they are
      // computed (below, in the Lifecycle panel) directly from this same
      // artifactMilestoneLinks map, so writing the map here is the only
      // count-update logic that exists. Written even if the owning
      // overlay/selector was already closed while this request was in
      // flight (artifactMilestoneLinkMutationAbandonedRef) -- the
      // Project/Workspace context is still current (the token check above
      // already proved that), so this is durable, correctly-owned state
      // that must not be discarded just because the transient UI moved on.
      setArtifactMilestoneLinks((current) => ({ ...current, [data.artifact_id]: data }));
      setMutatingLinkArtifactId('');
      setMilestoneLinkSelector(undefined);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ArtifactMilestoneLink',
        action: 'ARTIFACT_MILESTONE_LINK_COMPLETED',
        reason: 'api_response',
        message: 'ARTIFACT_MILESTONE_LINK_COMPLETED',
        details: { artifactId: data.artifact_id, milestoneId: data.milestone_id },
      });
    } catch (error) {
      if (requestToken !== artifactMilestoneLinkMutationRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not link artifact.';
      // The selector stays open (milestoneLinkSelector is untouched) so
      // the user can retry without reopening it; the previous badge/count
      // are untouched too, since artifactMilestoneLinks is never written
      // on failure. If the overlay/selector was already closed while this
      // request was in flight, the failure is logged but never surfaced
      // as a bounded error -- a stale error banner reappearing on a later,
      // unrelated overlay open would itself be a stale-response defect.
      setMutatingLinkArtifactId('');
      if (!artifactMilestoneLinkMutationAbandonedRef.current) {
        setLinkMutationError(message);
      }
      Diagnostics.log({
        category: 'ERROR',
        component: 'ArtifactMilestoneLink',
        action: 'ARTIFACT_MILESTONE_LINK_FAILED',
        reason: 'api_response',
        message: 'Artifact milestone link failed',
        details: { artifactId, milestoneId, error: message },
      });
    }
  }

  // Agent-Proposed Artifact->Milestone Link Foundation Phase 1 (ADR SS9),
  // corrected by Multi-Artifact Selection Phase 1 (ADR SS11.2): the only
  // mutation path for an artifact_milestone_link proposal. `durableArtifactId`/
  // `durableMilestoneId` come from the durable decision record the caller
  // already confirmed matches its own submission -- never from the
  // current local selection map, which may have changed since the claim
  // (e.g. after a reload). Forcing resolveArtifactMilestoneLinkProposal()'s
  // selection to this exact durable id reuses its existing candidate-
  // membership/already-linked/link-state checks unchanged, without
  // re-deriving identity from whatever is currently selected. Shares the
  // exact same PUT call, request-token, and mutating-state infrastructure
  // the manual linking flow above already uses (ADR SS16) -- no second,
  // parallel mutation mechanism. Reusable both from the claim-gated
  // approve flow below and from "Retry applying"
  // (retryApplyArtifactMilestoneLinkProposal) after a mutation_failed
  // state.
  async function applyArtifactMilestoneLinkMutation(
    message: Message,
    proposal: ArtifactMilestoneLinkProposal,
    durableArtifactId: string,
    durableMilestoneId: string,
  ) {
    const resolution = resolveArtifactMilestoneLinkProposal(
      message,
      proposal,
      selectedProject,
      artifactMilestoneLinks,
      isArtifactMilestoneLinksLoading,
      artifactMilestoneLinksError,
      durableArtifactId,
    );
    if (resolution.kind === 'ready' && resolution.milestone.id !== durableMilestoneId) {
      // Defensive: the durable record's Milestone somehow differs from
      // what the current proposal text resolves to -- never silently
      // substitute the proposal's own Milestone for the durable one.
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'mutation_failed' }));
      setArtifactMilestoneProposalError((current) => ({
        ...current,
        [message.id]: 'This proposal can no longer be resolved (its Artifact or Milestone may have changed).',
      }));
      return;
    }
    if (resolution.kind === 'ready' && resolution.alreadyLinkedToProposedMilestone) {
      // The desired end state already holds -- e.g. a concurrent
      // duplicate Approve already applied it (ADR SS11.1, harmless
      // redundant application). Status must not be left stuck at
      // 'pending' here; the decision is already durably "approved" and
      // this outcome is a success, not a failure.
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'approved' }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      return;
    }
    if (resolution.kind !== 'ready') {
      // Resolution genuinely regressed since the claim (e.g. the
      // Artifact or Milestone was removed) -- surface this as
      // mutation_failed rather than leaving 'pending' stuck forever.
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'mutation_failed' }));
      setArtifactMilestoneProposalError((current) => ({
        ...current,
        [message.id]: 'This proposal can no longer be resolved (its Artifact or Milestone may have changed).',
      }));
      return;
    }
    if (!selectedProject || !selectedWorkspace) return;

    const { artifact, milestone } = resolution;
    const projectId = selectedProject.id;
    const workspaceId = selectedWorkspace.id;

    const requestToken = ++artifactMilestoneLinkMutationRequestTokenRef.current;
    artifactMilestoneLinkMutationAbandonedRef.current = false;
    setMutatingLinkArtifactId(artifact.id);
    Diagnostics.log({
      category: 'UI',
      component: 'ArtifactMilestoneProposal',
      action: 'ARTIFACT_MILESTONE_PROPOSAL_APPROVE_STARTED',
      reason: 'user_click',
      message: 'ARTIFACT_MILESTONE_PROPOSAL_APPROVE_STARTED',
      details: { projectId, workspaceId, artifactId: artifact.id, milestoneId: milestone.id, messageId: message.id },
    });

    try {
      const data = await putArtifactMilestoneLink({
        artifactId: artifact.id,
        milestoneId: milestone.id,
        projectId,
        workspaceId,
      });
      if (requestToken !== artifactMilestoneLinkMutationRequestTokenRef.current) return;
      setArtifactMilestoneLinks((current) => ({ ...current, [data.artifact_id]: data }));
      setMutatingLinkArtifactId('');
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'approved' }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      // CraftCore MVP Demo Experience Phase 1: transient "this is what just
      // changed" signal for the linked Milestone's right-panel row -- reuses
      // the already-resolved milestone.id, auto-clears itself.
      setWorkspaceUpdateHighlight({ kind: 'milestone', milestoneId: milestone.id });
      setTimeout(() => {
        setWorkspaceUpdateHighlight((current) =>
          current?.kind === 'milestone' && current.milestoneId === milestone.id ? null : current,
        );
      }, 2500);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ArtifactMilestoneProposal',
        action: 'ARTIFACT_MILESTONE_PROPOSAL_APPROVED',
        reason: 'api_response',
        message: 'ARTIFACT_MILESTONE_PROPOSAL_APPROVED',
        details: { artifactId: data.artifact_id, milestoneId: data.milestone_id, messageId: message.id },
      });
    } catch (error) {
      if (requestToken !== artifactMilestoneLinkMutationRequestTokenRef.current) return;
      const errorMessage = error instanceof Error ? error.message : 'Could not link artifact.';
      setMutatingLinkArtifactId('');
      // Decision Episode Completion Phase 1 (ADR SS7.3 Option 1): the
      // decision claim already durably succeeded as "approved" -- only
      // the application failed, so this is 'mutation_failed', never
      // 'error'. Same abandon posture as confirmMilestoneLink() above
      // otherwise.
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'mutation_failed' }));
      setArtifactMilestoneProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      Diagnostics.log({
        category: 'ERROR',
        component: 'ArtifactMilestoneProposal',
        action: 'ARTIFACT_MILESTONE_PROPOSAL_APPROVE_FAILED',
        reason: 'api_response',
        message: 'Artifact milestone proposal approval failed',
        details: { artifactId: artifact.id, milestoneId: milestone.id, messageId: message.id, error: errorMessage },
      });
    }
  }

  // Decision Episode Completion Phase 1 (ADR SS7.2/SS13.1): claim-before-
  // mutation, applied to artifact_milestone_link. Corrected by
  // Multi-Artifact Selection Phase 1 (ADR SS11.2): after the claim
  // returns, the returned record's own target context -- never merely
  // `record.decision === 'approved'` -- gates whether mutation proceeds,
  // and the mutation is always invoked with the record's own
  // artifact_id/target_id, never the current local selection.
  async function approveArtifactMilestoneLinkProposal(message: Message, proposal: ArtifactMilestoneLinkProposal) {
    const resolution = resolveArtifactMilestoneLinkProposal(
      message,
      proposal,
      selectedProject,
      artifactMilestoneLinks,
      isArtifactMilestoneLinksLoading,
      artifactMilestoneLinksError,
      artifactMilestoneLinkSelection[message.id],
    );
    if (resolution.kind !== 'ready' || resolution.alreadyLinkedToProposedMilestone) return;
    if (!selectedProject || !selectedWorkspace) return;

    const { artifact, milestone } = resolution;
    const projectId = selectedProject.id;
    const workspaceId = selectedWorkspace.id;

    applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    setArtifactMilestoneProposalError((current) => {
      if (!(message.id in current)) return current;
      const next = { ...current };
      delete next[message.id];
      return next;
    });

    let record: WorkspaceUpdateProposalDecisionRecord;
    try {
      record = await recordWorkspaceUpdateProposalDecision({
        project_id: projectId,
        workspace_id: workspaceId,
        proposal_type: 'artifact_milestone_link',
        target_type: 'artifact_milestone_link',
        target_id: milestone.id,
        target_field: null,
        artifact_id: artifact.id,
        previous_value: resolution.currentLink?.milestone_id ?? null,
        applied_value: milestone.id,
        reason: proposal.reason,
        chat_id: selectedChatId,
        message_id: message.id,
        decision: 'approved',
      });
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : 'Request failed.';
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'error' }));
      setArtifactMilestoneProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      markChatDecisionHydrationUncertainAfterClaimFailure();
      return;
    }

    // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
    // Phase 1 (ADR SS11.2): the durable record's own target context is
    // authoritative -- an "approved" decision for a different Artifact or
    // Milestone than what was just submitted must never be treated as
    // this submission's own success (the exact unsafe sequence ADR SS11.1
    // documents: durable Artifact A approved elsewhere, this submission
    // named Artifact B).
    const targetContextMatches =
      record.decision === 'approved' &&
      record.target_type === 'artifact_milestone_link' &&
      record.artifact_id === artifact.id &&
      record.target_id === milestone.id &&
      record.applied_value === milestone.id;

    if (!targetContextMatches) {
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'conflict' }));
      setArtifactMilestoneProposalConflict((current) => ({ ...current, [message.id]: record.decision }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      Diagnostics.log({
        category: 'INFO',
        component: 'ArtifactMilestoneProposal',
        action: 'ARTIFACT_MILESTONE_PROPOSAL_DECISION_CONFLICT',
        reason: 'persisted_decision_mismatch',
        message: 'Artifact milestone proposal already decided elsewhere',
        details: {
          projectId,
          artifactId: artifact.id,
          milestoneId: milestone.id,
          messageId: message.id,
          persistedDecision: record.decision,
          persistedArtifactId: record.artifact_id,
          persistedTargetId: record.target_id,
        },
      });
      return;
    }

    // record.artifact_id/record.target_id are non-null and identical to
    // artifact.id/milestone.id here (targetContextMatches just confirmed
    // it) -- captured for "Retry applying" so it never re-derives from a
    // possibly-since-changed local selection (ADR SS11.2).
    setArtifactMilestoneApprovedTarget((current) => ({
      ...current,
      [message.id]: { artifactId: record.artifact_id as string, milestoneId: record.target_id as string },
    }));

    await applyArtifactMilestoneLinkMutation(message, proposal, record.artifact_id as string, record.target_id as string);
  }

  // Decision Episode Completion Phase 1 (ADR SS9, SS13.1): in-session
  // "Retry applying" -- mutation endpoint only, never a second decision
  // POST. Multi-Artifact Selection Phase 1 (ADR SS11.2): bound to the
  // durably-approved Artifact/Milestone captured at claim time, never to
  // whatever the current local selection map holds -- choosing another
  // candidate is never a recovery path for an already-persisted decision.
  async function retryApplyArtifactMilestoneLinkProposal(message: Message) {
    const proposal = parseWorkspaceUpdateProposal(message);
    if (proposal?.proposalType !== 'artifact_milestone_link') return;
    const approvedTarget = artifactMilestoneApprovedTarget[message.id];
    if (!approvedTarget) return;
    applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    await applyArtifactMilestoneLinkMutation(message, proposal, approvedTarget.artifactId, approvedTarget.milestoneId);
  }

  // Decision Episode Completion Phase 1 (ADR SS7.2, SS13.2): Reject's
  // entire effect is this claim -- the link mutation endpoint is never
  // called, unconditionally, in any branch. Only offered by the card when
  // resolution is already 'ready' (mirrors the approve gate), so the
  // trusted artifact/milestone identity is always available here.
  // Multi-Artifact Selection Phase 1 (ADR SS8.1): the same durable
  // target-context comparison Approve applies (SS11.2) now applies
  // symmetrically here -- a durable 'rejected' record for a *different*
  // Artifact than the one just submitted must never be reported as a
  // successful rejection of this submission.
  async function rejectArtifactMilestoneLinkProposal(message: Message, proposal: ArtifactMilestoneLinkProposal) {
    const resolution = resolveArtifactMilestoneLinkProposal(
      message,
      proposal,
      selectedProject,
      artifactMilestoneLinks,
      isArtifactMilestoneLinksLoading,
      artifactMilestoneLinksError,
      artifactMilestoneLinkSelection[message.id],
    );
    if (resolution.kind !== 'ready') return;
    if (!selectedProject || !selectedWorkspace) return;

    const { artifact, milestone } = resolution;
    const projectId = selectedProject.id;
    const workspaceId = selectedWorkspace.id;

    applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    setArtifactMilestoneProposalError((current) => {
      if (!(message.id in current)) return current;
      const next = { ...current };
      delete next[message.id];
      return next;
    });

    let record: WorkspaceUpdateProposalDecisionRecord;
    try {
      record = await recordWorkspaceUpdateProposalDecision({
        project_id: projectId,
        workspace_id: workspaceId,
        proposal_type: 'artifact_milestone_link',
        target_type: 'artifact_milestone_link',
        target_id: milestone.id,
        target_field: null,
        artifact_id: artifact.id,
        previous_value: resolution.currentLink?.milestone_id ?? null,
        applied_value: null,
        reason: proposal.reason,
        chat_id: selectedChatId,
        message_id: message.id,
        decision: 'rejected',
      });
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : 'Request failed.';
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'error' }));
      setArtifactMilestoneProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      markChatDecisionHydrationUncertainAfterClaimFailure();
      return;
    }

    // ADR SS8.1: match on the full target context, not merely
    // `record.decision === 'rejected'` -- a durable rejection of a
    // different Artifact/Milestone must show 'conflict', never a false
    // "successfully rejected" for the Artifact just selected here.
    const targetContextMatches =
      record.decision === 'rejected' &&
      record.target_type === 'artifact_milestone_link' &&
      record.artifact_id === artifact.id &&
      record.target_id === milestone.id &&
      record.applied_value === null;

    if (targetContextMatches) {
      applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'rejected' }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      return;
    }

    applyArtifactMilestoneProposalStatus((current) => ({ ...current, [message.id]: 'conflict' }));
    setArtifactMilestoneProposalConflict((current) => ({ ...current, [message.id]: record.decision }));
    setDismissedActionMessageIds((current) => new Set(current).add(message.id));
  }

  // Milestone Status Update Proposal Foundation Phase 1 ADR SS6: the only
  // mutation path for a milestone_status_update proposal. Revalidates
  // resolution fresh (never trusts a resolution object computed at an
  // earlier render pass) and reuses the exact same request-token
  // (artifactMilestoneLinkMutationRequestTokenRef, per ADR SS4 -- no new
  // race-protection mechanism is introduced) and PATCH helper
  // (putMilestoneStatusUpdate()) the manual Lifecycle panel edit already
  // uses, read-merging title/description/notes from the freshly-resolved
  // Milestone so an unrelated manual edit made while this proposal was
  // pending is never silently reverted (ADR SS7 race 2).
  // Decision Episode Completion Phase 1 (ADR SS13.1 step 5, applied to
  // milestone_status_update): the mutation half only, reusable both from
  // the claim-gated approve flow below and from "Retry applying"
  // (retryApplyMilestoneStatusUpdateProposal) after a mutation_failed
  // state.
  async function applyMilestoneStatusUpdateMutation(message: Message, proposal: MilestoneStatusUpdateProposal) {
    const resolution = resolveMilestoneStatusUpdateProposal(proposal, selectedProject);
    if (resolution.kind === 'ready' && resolution.alreadyAtProposedStatus) {
      // The desired end state already holds -- e.g. a concurrent
      // duplicate Approve already applied it (ADR SS11.1). Status must
      // not be left stuck at 'pending'; the decision is already durably
      // "approved" and this outcome is a success, not a failure.
      setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'approved' }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      return;
    }
    if (resolution.kind !== 'ready') {
      // Resolution genuinely regressed since the claim (e.g. the
      // Milestone was removed) -- surface this as mutation_failed rather
      // than leaving 'pending' stuck forever.
      setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'mutation_failed' }));
      setMilestoneStatusUpdateProposalError((current) => ({
        ...current,
        [message.id]: 'This proposal can no longer be resolved (its Milestone may have been removed).',
      }));
      return;
    }
    if (!selectedProject) return;

    const { milestone } = resolution;
    const projectId = selectedProject.id;

    const requestToken = ++artifactMilestoneLinkMutationRequestTokenRef.current;
    Diagnostics.log({
      category: 'UI',
      component: 'MilestoneStatusUpdateProposal',
      action: 'MILESTONE_STATUS_UPDATE_PROPOSAL_APPROVE_STARTED',
      reason: 'user_click',
      message: 'MILESTONE_STATUS_UPDATE_PROPOSAL_APPROVE_STARTED',
      details: { projectId, milestoneId: milestone.id, proposedStatus: proposal.proposedStatus, messageId: message.id },
    });

    try {
      const project = await putMilestoneStatusUpdate({
        projectId,
        milestoneId: milestone.id,
        currentMilestone: milestone,
        proposedStatus: proposal.proposedStatus,
      });
      if (requestToken !== artifactMilestoneLinkMutationRequestTokenRef.current) return;
      updateProjectState(project);
      setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'approved' }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      // CraftCore MVP Demo Experience Phase 1: transient "this is what just
      // changed" signal for this Milestone's right-panel row -- reuses the
      // already-resolved milestone.id, auto-clears itself.
      setWorkspaceUpdateHighlight({ kind: 'milestone', milestoneId: milestone.id });
      setTimeout(() => {
        setWorkspaceUpdateHighlight((current) =>
          current?.kind === 'milestone' && current.milestoneId === milestone.id ? null : current,
        );
      }, 2500);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'MilestoneStatusUpdateProposal',
        action: 'MILESTONE_STATUS_UPDATE_PROPOSAL_APPROVED',
        reason: 'api_response',
        message: 'MILESTONE_STATUS_UPDATE_PROPOSAL_APPROVED',
        details: { projectId, milestoneId: milestone.id, proposedStatus: proposal.proposedStatus, messageId: message.id },
      });
    } catch (error) {
      if (requestToken !== artifactMilestoneLinkMutationRequestTokenRef.current) return;
      // Decision Episode Completion Phase 1 (ADR SS7.3 Option 1): the
      // decision claim already durably succeeded as "approved" -- only
      // the application failed, so this is 'mutation_failed', never
      // 'error'.
      const errorMessage = error instanceof Error ? error.message : 'Could not update milestone status.';
      setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'mutation_failed' }));
      setMilestoneStatusUpdateProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      Diagnostics.log({
        category: 'ERROR',
        component: 'MilestoneStatusUpdateProposal',
        action: 'MILESTONE_STATUS_UPDATE_PROPOSAL_APPROVE_FAILED',
        reason: 'api_response',
        message: 'Milestone status update proposal approval failed',
        details: {
          projectId,
          milestoneId: milestone.id,
          proposedStatus: proposal.proposedStatus,
          messageId: message.id,
          error: errorMessage,
        },
      });
    }
  }

  // Decision Episode Completion Phase 1 (ADR SS7.2/SS13.1): claim-before-
  // mutation, applied to milestone_status_update.
  async function approveMilestoneStatusUpdateProposal(message: Message, proposal: MilestoneStatusUpdateProposal) {
    const resolution = resolveMilestoneStatusUpdateProposal(proposal, selectedProject);
    if (resolution.kind !== 'ready' || resolution.alreadyAtProposedStatus) return;
    if (!selectedProject || !selectedWorkspace) return;

    const { milestone } = resolution;
    const projectId = selectedProject.id;
    const previousStatus = milestone.status;

    setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    setMilestoneStatusUpdateProposalError((current) => {
      if (!(message.id in current)) return current;
      const next = { ...current };
      delete next[message.id];
      return next;
    });

    let record: WorkspaceUpdateProposalDecisionRecord;
    try {
      record = await recordWorkspaceUpdateProposalDecision({
        project_id: projectId,
        workspace_id: selectedWorkspace.id,
        proposal_type: 'milestone_status_update',
        target_type: 'milestone',
        target_id: milestone.id,
        target_field: null,
        artifact_id: null,
        previous_value: previousStatus,
        applied_value: proposal.proposedStatus,
        reason: proposal.reason,
        chat_id: selectedChatId,
        message_id: message.id,
        decision: 'approved',
      });
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : 'Request failed.';
      setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'error' }));
      setMilestoneStatusUpdateProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      markChatDecisionHydrationUncertainAfterClaimFailure();
      return;
    }

    if (record.decision !== 'approved') {
      setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'conflict' }));
      setMilestoneStatusUpdateProposalConflict((current) => ({ ...current, [message.id]: record.decision }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      Diagnostics.log({
        category: 'INFO',
        component: 'MilestoneStatusUpdateProposal',
        action: 'MILESTONE_STATUS_UPDATE_PROPOSAL_DECISION_CONFLICT',
        reason: 'persisted_decision_mismatch',
        message: 'Milestone status update proposal already decided elsewhere',
        details: {
          projectId,
          milestoneId: milestone.id,
          messageId: message.id,
          persistedDecision: record.decision,
        },
      });
      return;
    }

    await applyMilestoneStatusUpdateMutation(message, proposal);
  }

  // Decision Episode Completion Phase 1 (ADR SS9, SS13.1): in-session
  // "Retry applying" -- mutation endpoint only, never a second decision
  // POST.
  async function retryApplyMilestoneStatusUpdateProposal(message: Message) {
    const proposal = parseWorkspaceUpdateProposal(message);
    if (proposal?.proposalType !== 'milestone_status_update') return;
    setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    await applyMilestoneStatusUpdateMutation(message, proposal);
  }

  // Decision Episode Completion Phase 1 (ADR SS7.2, SS13.2): Reject's
  // entire effect is this claim -- the milestone-status mutation endpoint
  // is never called, unconditionally, in any branch. Only offered by the
  // card when resolution is already 'ready' (mirrors the approve gate).
  async function rejectMilestoneStatusUpdateProposal(message: Message, proposal: MilestoneStatusUpdateProposal) {
    const resolution = resolveMilestoneStatusUpdateProposal(proposal, selectedProject);
    if (resolution.kind !== 'ready') return;
    if (!selectedProject || !selectedWorkspace) return;

    const { milestone } = resolution;
    const projectId = selectedProject.id;

    setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'pending' }));
    setMilestoneStatusUpdateProposalError((current) => {
      if (!(message.id in current)) return current;
      const next = { ...current };
      delete next[message.id];
      return next;
    });

    let record: WorkspaceUpdateProposalDecisionRecord;
    try {
      record = await recordWorkspaceUpdateProposalDecision({
        project_id: projectId,
        workspace_id: selectedWorkspace.id,
        proposal_type: 'milestone_status_update',
        target_type: 'milestone',
        target_id: milestone.id,
        target_field: null,
        artifact_id: null,
        previous_value: milestone.status,
        applied_value: null,
        reason: proposal.reason,
        chat_id: selectedChatId,
        message_id: message.id,
        decision: 'rejected',
      });
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : 'Request failed.';
      setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'error' }));
      setMilestoneStatusUpdateProposalError((current) => ({ ...current, [message.id]: errorMessage }));
      markChatDecisionHydrationUncertainAfterClaimFailure();
      return;
    }

    if (record.decision === 'rejected') {
      setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'rejected' }));
      setDismissedActionMessageIds((current) => new Set(current).add(message.id));
      return;
    }

    setMilestoneStatusUpdateProposalStatus((current) => ({ ...current, [message.id]: 'conflict' }));
    setMilestoneStatusUpdateProposalConflict((current) => ({ ...current, [message.id]: record.decision }));
    setDismissedActionMessageIds((current) => new Set(current).add(message.id));
  }

  // Server-confirmed only: the map entry is removed exclusively after a
  // validated {"success": true} response, never optimistically.
  async function removeArtifactMilestoneLink(artifact: ArtifactMetadata) {
    if (!selectedProject || !selectedWorkspace) return;
    if (!artifactMilestoneLinks[artifact.id]) return;
    const projectId = selectedProject.id;
    const workspaceId = selectedWorkspace.id;
    const artifactId = artifact.id;

    const requestToken = ++artifactMilestoneLinkMutationRequestTokenRef.current;
    artifactMilestoneLinkMutationAbandonedRef.current = false;
    setMutatingLinkArtifactId(artifactId);
    setLinkMutationError('');
    Diagnostics.log({
      category: 'UI',
      component: 'ArtifactMilestoneLink',
      action: 'ARTIFACT_MILESTONE_UNLINK_STARTED',
      reason: 'user_click',
      message: 'ARTIFACT_MILESTONE_UNLINK_STARTED',
      details: { projectId, workspaceId, artifactId },
    });

    try {
      const url = `${apiBase}/api/artifacts/${encodeURIComponent(artifactId)}/milestone?project_id=${encodeURIComponent(projectId)}&workspace_id=${encodeURIComponent(workspaceId)}`;
      const response = await fetch(url, { method: 'DELETE' });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not remove milestone link (${response.status}).`);
      }
      const data = (await response.json().catch(() => null)) as { success?: boolean } | null;
      if (requestToken !== artifactMilestoneLinkMutationRequestTokenRef.current) return;
      if (!data || data.success !== true) {
        throw new Error('Could not remove milestone link: unexpected response.');
      }
      // Durable, context-owned state write -- applied even if the owning
      // overlay was already closed while this request was in flight (see
      // confirmMilestoneLink()'s identical rationale above).
      setArtifactMilestoneLinks((current) => {
        if (!(artifactId in current)) return current;
        const next = { ...current };
        delete next[artifactId];
        return next;
      });
      setMutatingLinkArtifactId('');
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ArtifactMilestoneLink',
        action: 'ARTIFACT_MILESTONE_UNLINK_COMPLETED',
        reason: 'api_response',
        message: 'ARTIFACT_MILESTONE_UNLINK_COMPLETED',
        details: { artifactId },
      });
    } catch (error) {
      if (requestToken !== artifactMilestoneLinkMutationRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not remove milestone link.';
      setMutatingLinkArtifactId('');
      // See confirmMilestoneLink()'s identical rationale: a failure for an
      // already-abandoned (overlay closed while pending) interaction must
      // not surface a bounded error the user never asked to see again.
      if (!artifactMilestoneLinkMutationAbandonedRef.current) {
        setLinkMutationError(message);
      }
      Diagnostics.log({
        category: 'ERROR',
        component: 'ArtifactMilestoneLink',
        action: 'ARTIFACT_MILESTONE_UNLINK_FAILED',
        reason: 'api_response',
        message: 'Artifact milestone unlink failed',
        details: { artifactId, error: message },
      });
    }
  }

  // Workspace Artifacts Management Foundation Phase 2 (docs/decisions/
  // workspace-artifacts-management-foundation-phase2-adr.md). Mirrors
  // loadWorkspaceActivityTimeline()'s clear-before-fetch/lazy/request-token
  // shape exactly -- the complete, unbounded Artifact inventory, no
  // `limit` parameter, newest-first order already applied by the backend
  // and never re-sorted here.
  async function loadWorkspaceArtifacts() {
    const requestToken = ++artifactsRequestTokenRef.current;
    setWorkspaceArtifacts(null);
    setArtifactsError('');

    if (!selectedProject || !selectedWorkspace) {
      setArtifactsError('Select a project and workspace first.');
      return;
    }

    setIsArtifactsLoading(true);
    try {
      const url = `${apiBase}/api/artifacts?project_id=${encodeURIComponent(selectedProject.id)}&workspace_id=${encodeURIComponent(selectedWorkspace.id)}`;
      const response = await fetch(url);
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load artifacts (${response.status}).`);
      }
      const data = (await response.json()) as ArtifactListResponse;
      if (requestToken !== artifactsRequestTokenRef.current) return;
      setWorkspaceArtifacts(data);
      // Milestone Activity Linkage Foundation Phase 1: reconcile the
      // Project/Workspace-owned link map against this freshly-confirmed,
      // complete Artifact inventory every time it loads (including a
      // manual Refresh) -- an Artifact that disappeared through some
      // means other than this session's own Delete action (e.g. deleted
      // via another tab/session) must not leave a phantom Milestone
      // count behind merely because no card renders for it anymore.
      if (Array.isArray(data.artifacts)) {
        setArtifactMilestoneLinks((current) => pruneArtifactMilestoneLinksToExisting(current, data.artifacts));
      }
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Artifacts',
        action: 'WORKSPACE_ARTIFACTS_LOADED',
        reason: 'api_response',
        message: 'Workspace artifacts loaded',
        details: {
          projectId: selectedProject.id,
          workspaceId: selectedWorkspace.id,
          // Defensive: data is only cast, never runtime-validated, so a
          // malformed 200 response (missing/non-array artifacts) must
          // never throw here -- the same Array.isArray guard the render
          // path already applies (a throw here would otherwise surface
          // as a raw, unbounded TypeError in artifactsError instead of
          // the intended bounded empty-safe state).
          artifactCount: Array.isArray(data.artifacts) ? data.artifacts.length : 0,
        },
      });
    } catch (error) {
      if (requestToken !== artifactsRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not load artifacts.';
      setArtifactsError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'Artifacts',
        action: 'WORKSPACE_ARTIFACTS_LOAD_FAILED',
        reason: 'api_response',
        message: 'Workspace artifacts load failed',
        details: { error: message },
      });
    } finally {
      if (requestToken === artifactsRequestTokenRef.current) setIsArtifactsLoading(false);
    }
  }

  // Closing must invalidate any in-flight request the same way a
  // Workspace change already does (see closeWorkspaceActivity()) --
  // both the list token and the independent delete token are bumped, so
  // neither a delayed GET nor a delayed DELETE response can repopulate
  // state after Close. Also explicitly cancels a pending DELETE-404
  // follow-up refresh: a scheduled setTimeout is not implicitly
  // cancelled by any of the above, and would otherwise still fire later
  // against a Workspace context that no longer applies.
  function closeWorkspaceArtifacts() {
    artifactsRequestTokenRef.current += 1;
    artifactDeleteRequestTokenRef.current += 1;
    if (artifactDeleteFollowUpTimeoutRef.current !== null) {
      window.clearTimeout(artifactDeleteFollowUpTimeoutRef.current);
      artifactDeleteFollowUpTimeoutRef.current = null;
    }
    setIsArtifactsPanelOpen(false);
    setWorkspaceArtifacts(null);
    setArtifactsError('');
    setIsArtifactsLoading(false);
    setDeletingArtifactId('');
    setPendingArtifactDelete(undefined);
    // Milestone Activity Linkage Foundation Phase 1 (ADR SS5): the bulk
    // link list is Project/Workspace-owned, not overlay-owned -- Lifecycle
    // Milestone counts depend on it outside the overlay, so Close must NOT
    // clear artifactMilestoneLinks or its own load state/token, and must
    // NOT invalidate the mutation request token either: a link/change/
    // unlink already in flight for the still-current Project/Workspace is
    // a durable, correctly-owned server write, not overlay UI -- its
    // eventual successful response must still update artifactMilestoneLinks
    // (so reopening the overlay reflects it without a manual reload), it
    // is only the *transient* interaction (the selector, and surfacing a
    // fresh bounded error for it) that Close ends. If a mutation is
    // currently pending, mark it abandoned so its eventual failure logs
    // but never re-surfaces a stale error banner the next time the
    // overlay opens; mutatingLinkArtifactId is deliberately left alone
    // while a mutation is genuinely still in flight, so link controls
    // correctly stay disabled (preventing a conflicting second mutation)
    // until it actually settles.
    if (mutatingLinkArtifactId !== '') {
      artifactMilestoneLinkMutationAbandonedRef.current = true;
    }
    setLinkMutationError('');
    setMilestoneLinkSelector(undefined);
  }

  // Opens the bounded Delete confirmation for one Artifact. Only one
  // pending delete can exist at a time -- pendingArtifactDelete is
  // singular state, so a second Delete click simply replaces it.
  function requestArtifactDelete(artifact: ArtifactMetadata) {
    setPendingArtifactDelete(artifact);
  }

  function cancelArtifactDelete() {
    setPendingArtifactDelete(undefined);
  }

  // Server-confirmed delete: the returned ArtifactListResponse is the
  // only thing ever written to workspaceArtifacts -- no optimistic
  // removal. Uses its own artifactDeleteRequestTokenRef, independent of
  // the list-load token, because a stale DELETE response must never be
  // judged against a token an unrelated Refresh call already bumped, and
  // vice versa.
  async function deleteWorkspaceArtifact(artifactId: string) {
    if (!selectedProject || !selectedWorkspace) return;
    if (!pendingArtifactDelete || pendingArtifactDelete.id !== artifactId) return;

    const requestToken = ++artifactDeleteRequestTokenRef.current;
    setDeletingArtifactId(artifactId);
    setArtifactsError('');
    Diagnostics.log({
      category: 'UI',
      component: 'Artifacts',
      action: 'ARTIFACT_DELETE_STARTED',
      reason: 'user_click',
      message: 'ARTIFACT_DELETE_STARTED',
      details: { projectId: selectedProject.id, workspaceId: selectedWorkspace.id, artifactId },
    });

    try {
      const url = `${apiBase}/api/artifacts/${encodeURIComponent(artifactId)}?project_id=${encodeURIComponent(selectedProject.id)}&workspace_id=${encodeURIComponent(selectedWorkspace.id)}`;
      const response = await fetch(url, { method: 'DELETE' });

      if (response.status === 404) {
        if (requestToken !== artifactDeleteRequestTokenRef.current) return;
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        // Already gone (deleted elsewhere, or a stale row) -- close the
        // confirmation, clear deletingArtifactId before the follow-up
        // fetch so it can never get stuck on a request that will never
        // resolve it, then explicitly refresh the inventory.
        setPendingArtifactDelete(undefined);
        setDeletingArtifactId('');
        setArtifactsError(errorBody?.detail || 'Artifact not found.');
        Diagnostics.log({
          category: 'UI',
          component: 'Artifacts',
          action: 'ARTIFACT_DELETE_ALREADY_GONE',
          reason: 'api_response',
          message: 'ARTIFACT_DELETE_ALREADY_GONE',
          details: { artifactId },
        });
        // Deferred, not called inline: React 18 batches every setState
        // from this same tick into one commit, so an inline call here
        // would let loadWorkspaceArtifacts()'s own clear-before-fetch
        // step (setArtifactsError('')) collapse into the exact same
        // commit as the message just set above -- the bounded "Artifact
        // not found." message would never actually be visible to a
        // human (confirmed live: a 0ms defer still paints it for under
        // 10ms, imperceptible). A short, fixed delay gives it a real
        // human-readable window before the refreshed inventory silently
        // supersedes it.
        //
        // A plain setTimeout survives Close, a Workspace switch, and any
        // re-render on its own -- confirmed live to otherwise fire a GET
        // against a Workspace context that no longer applies, and to be
        // able to overwrite a since-selected Workspace's inventory. Two
        // independent guards close that gap: the timer id is stored so
        // closeWorkspaceArtifacts()/the Workspace-change effect can
        // cancel it outright, and the callback itself re-checks the same
        // delete token captured above immediately before doing anything
        // -- Close/Workspace-change both bump that token, so a callback
        // that survives cancellation (there should be none, but this is
        // the second, independent line of defense) still refuses to run
        // against a stale context.
        if (artifactDeleteFollowUpTimeoutRef.current !== null) {
          window.clearTimeout(artifactDeleteFollowUpTimeoutRef.current);
        }
        artifactDeleteFollowUpTimeoutRef.current = window.setTimeout(() => {
          artifactDeleteFollowUpTimeoutRef.current = null;
          if (requestToken !== artifactDeleteRequestTokenRef.current) return;
          void loadWorkspaceArtifacts();
        }, 1200);
        return;
      }

      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Delete failed (${response.status}).`);
      }

      const data = (await response.json()) as ArtifactListResponse;
      if (requestToken !== artifactDeleteRequestTokenRef.current) return;
      setWorkspaceArtifacts(data);
      setPendingArtifactDelete(undefined);
      setDeletingArtifactId('');
      // Milestone Activity Linkage Foundation Phase 1 (ADR SS12): local-
      // only cleanup after this server-confirmed successful Artifact
      // deletion -- no separate link DELETE request is sent, and backend
      // cleanup success is never assumed; this is safe purely because the
      // Artifact no longer exists in the inventory response just written
      // above. Shares the same prune-against-fresh-inventory reconciliation
      // loadWorkspaceArtifacts() uses (rather than only ever removing this
      // one artifactId), so any other Artifact that also vanished in this
      // same response is corrected too, not only the one just deleted.
      if (Array.isArray(data.artifacts)) {
        setArtifactMilestoneLinks((current) => pruneArtifactMilestoneLinksToExisting(current, data.artifacts));
      }
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Artifacts',
        action: 'ARTIFACT_DELETE_COMPLETED',
        reason: 'api_response',
        message: 'ARTIFACT_DELETE_COMPLETED',
        // Same defensive guard as loadWorkspaceArtifacts(): never throw
        // on a malformed response shape from inside a Diagnostics.log
        // call.
        details: { artifactId, remainingCount: Array.isArray(data.artifacts) ? data.artifacts.length : 0 },
      });
    } catch (error) {
      if (requestToken !== artifactDeleteRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not delete artifact.';
      // 500/network: the confirmation stays open (pendingArtifactDelete is
      // untouched) so the user can retry without re-finding the row.
      setDeletingArtifactId('');
      setArtifactsError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'Artifacts',
        action: 'ARTIFACT_DELETE_FAILED',
        reason: 'api_response',
        message: 'Workspace artifact delete failed',
        details: { artifactId, error: message },
      });
    }
  }

  // Managed-Machine Governance and Device Connections ADR SS13 item 11.
  // Corrective pass (independent Implementation Review FAIL, blocker 1):
  // a Device list response may update state ONLY if, at completion time,
  // it still belongs to the currently active project_id + workspace_id AND
  // its request generation is still the latest. `selectedChatScopeRef` is
  // the repository's already-established "true current selection" ref
  // (kept in sync by the effect near its declaration); the token guards
  // against a newer same-scope refresh. A stale response is dropped
  // fail-closed -- it never sets devices, never overwrites the current
  // Workspace's error, and never toggles loading for a newer request.


  // SS13 item 18: resolve the Run-level managed-machine indicator for a
  // chat strictly from backend Run provenance. Finds the newest run for
  // the chat via the existing Workspace-scoped chat-run history, then
  // reads that run's status projection (now carrying the immutable
  // managed-machine provenance columns). Never derived from the composer
  // selection, so it stays correct across reload/refetch.
  //
  // Corrective pass (independent Implementation Review FAIL): a request
  // started for Project A / Workspace A / Chat X must not populate
  // indicator state after a Workspace, Project, Chat, or newer-request
  // supersession. Guarded by a generation token plus the true-current
  // project/workspace/chat identity. Exactly two bounded fetches per
  // call -- no polling loop, no request amplification.

  // PEO Enforcement Foundation ADR Amendment 1 (docs/decisions/
  // peo-enforcement-foundation-adr.md SS5.26a requirement 8): re-derive
  // whether a Chat is currently paused at an approval boundary from durable
  // authoritative state that is *addressable for this Chat*, so a browser
  // reload, a fresh tab, or a dropped-and-restored connection reconstructs
  // the paused banner and its path to Pending Operations without any
  // earlier in-memory event.
  //
  // Implementation Review blocker 3: neither GET /api/chat-runs/history nor
  // an UNFILTERED GET /api/tool-invocations/pending can be used as negative
  // proof -- both are Workspace-wide and bounded, so absence of this Chat's
  // row from a bounded first page is not proof of absence. This now
  // requests the CHAT-FILTERED durable pending list (backend filters in SQL
  // before the bound), so an empty result IS authoritative for this Chat.
  // Then: chat_id -> a still-`prepared` PEO for this Chat -> its run_id ->
  // GET /api/chat/runs/{run_id} -> show the banner only if that exact Run
  // is `waiting_for_human_approval` and still belongs to this Chat. Any row
  // of a multi-PEO boundary carries the same run_id; the run-status
  // confirmation is the deciding check regardless.
  //
  // New blocker (reload/reconnect transient failure): returns a
  // discriminated outcome so the caller can distinguish a confirmed
  // waiting boundary, an authoritative "no boundary" (do NOT retry), a
  // transient error (retry at the polling cadence), and a scope
  // supersession (a newer resolve owns the state).
  //
  // Pending Operations stays the canonical detailed approval surface; no
  // Device Plan data is copied into any frontend model here. Skipped while
  // sendPrompt() is in flight -- waitForChatRun() is the live owner then.
  async function resolveWaitingApprovalForChat(
    chatId: string,
  ): Promise<'resolved_waiting' | 'resolved_none' | 'error' | 'superseded'> {
    const capturedProjectId = selectedChatScopeRef.current.projectId;
    const capturedWorkspaceId = selectedChatScopeRef.current.workspaceId;
    if (!capturedProjectId || !capturedWorkspaceId || !chatId) return 'superseded';
    const token = ++waitingApprovalResolveTokenRef.current;
    const capturedGeneration = uiScopeGenerationRef.current;
    const isStale = () =>
      token !== waitingApprovalResolveTokenRef.current ||
      capturedGeneration !== uiScopeGenerationRef.current ||
      selectedChatScopeRef.current.chatId !== chatId ||
      selectedChatScopeRef.current.projectId !== capturedProjectId ||
      selectedChatScopeRef.current.workspaceId !== capturedWorkspaceId;
    const clearForThisChat = () =>
      setPausedApprovalRun((current) => (current && current.chatId === chatId ? undefined : current));
    try {
      const operations = await fetchPendingExternalOperations({
        projectId: capturedProjectId,
        workspaceId: capturedWorkspaceId,
        chatId,
      });
      if (isStale()) return 'superseded';
      // The list is already Chat-scoped; a still-`prepared` row is an
      // unresolved approval boundary (approved/executing => the boundary
      // resolved and the Run resumed).
      const boundaryOp = operations.find((op) => op.state === 'prepared');
      if (!boundaryOp) {
        clearForThisChat();
        return 'resolved_none';
      }
      const runResponse = await fetch(`${apiBase}/api/chat/runs/${encodeURIComponent(boundaryOp.run_id)}`);
      if (isStale()) return 'superseded';
      if (!runResponse.ok) return 'error';
      const run = (await runResponse.json()) as ChatRunStatus;
      if (isStale()) return 'superseded';
      if (run.chat_id === chatId && run.status === 'waiting_for_human_approval') {
        setPausedApprovalRun((current) =>
          current && current.runId === run.run_id && current.chatId === chatId
            ? current
            : { runId: run.run_id, chatId },
        );
        // Browser Verification FAIL: also arm the Run-scoped observer, so
        // that once the operator decides and the PEO goes terminal (which
        // clears the banner), this same Run keeps being polled to
        // completion and its durable continuation messages get hydrated.
        // Identity-preserving so a repeat resolve does not churn the poll
        // effect.
        setReloadRunObserver((current) =>
          current && current.runId === run.run_id && current.chatId === chatId
            ? current
            : { runId: run.run_id, chatId },
        );
        return 'resolved_waiting';
      }
      clearForThisChat();
      return 'resolved_none';
    } catch {
      // Transient fetch/parse failure -- leave any existing banner in
      // place; the caller retries at the polling cadence.
      return 'error';
    }
  }

  // Runs resolveWaitingApprovalForChat() and records its outcome so the
  // bounded retry effect knows whether to reschedule (only on a transient
  // `error`) or stop (`resolved_*`). `superseded` and a post-await Chat
  // change are ignored -- a newer resolve owns the state.
  async function runWaitingApprovalResolve(chatId: string) {
    const outcome = await resolveWaitingApprovalForChat(chatId);
    if (outcome === 'superseded') return;
    if (selectedChatScopeRef.current.chatId !== chatId) return;
    if (outcome === 'error') {
      setWaitingApprovalResolve((current) => ({
        phase: 'error',
        chatId,
        attempt: current.phase === 'error' && current.chatId === chatId ? current.attempt + 1 : 1,
      }));
    } else {
      setWaitingApprovalResolve({ phase: 'resolved', chatId });
    }
  }

  function openPendingOperationsOverlay() {
    setPendingOperationsError('');
    setIsPendingOperationsOverlayOpen(true);
    void fetchPendingOperations();
  }

  async function fetchPendingOperations() {
    if (!selectedProject || !selectedWorkspace) {
      setPendingOperationsError('Select a project and workspace first.');
      return;
    }
    setIsPendingOperationsLoading(true);
    setPendingOperationsError('');
    try {
      const operations = await fetchPendingExternalOperations({
        projectId: selectedProject.id,
        workspaceId: selectedWorkspace.id,
      });
      setPendingOperations(operations);
    } catch (error) {
      setPendingOperationsError(error instanceof Error ? error.message : 'Could not load pending operations.');
    } finally {
      setIsPendingOperationsLoading(false);
    }
  }

  async function handleDecidePendingOperation(operation: PendingExternalOperationRecord, decision: 'approve' | 'reject') {
    setDecidingPendingOperationId(operation.id);
    try {
      const updated = await decidePendingExternalOperation(operation.id, decision);
      setPendingOperations((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      // PEO Enforcement Foundation ADR Amendment 1 (SS5.26a): the operator
      // just decided a boundary from the canonical Pending Operations
      // surface. If it belongs to the visible Chat, re-derive the paused
      // banner and refresh that Chat's transcript from durable state now,
      // so the pause indication and the resumed execution's turns update
      // without waiting for a manual reload. The live path (waitForChatRun)
      // also converges on its own; this is the immediate feedback for the
      // reload/reconnect path.
      if (operation.chat_id && operation.chat_id === selectedChatScopeRef.current.chatId) {
        const decidedChatId = operation.chat_id;
        const decidedGeneration = uiScopeGenerationRef.current;
        // Browser Verification FAIL: on the reload path (no live send /
        // waitForChatRun) the same Chat Run continues
        // waiting_for_human_approval -> running -> completed after this
        // decision. runWaitingApprovalResolve() below clears the banner
        // (correct: the PEO is now terminal), which previously also tore
        // down the only Run observer. Arm the Run-scoped observer FIRST --
        // from the PEO's own run_id, the exact same Run -- so the reload
        // poll keeps observing that Run to completion and hydrates its
        // durable continuation messages. Identity-preserving. Not armed
        // during a live send: waitForChatRun() owns the lifecycle then.
        if (!isSending) {
          setReloadRunObserver((current) =>
            current && current.runId === operation.run_id && current.chatId === decidedChatId
              ? current
              : { runId: operation.run_id, chatId: decidedChatId },
          );
        }
        void runWaitingApprovalResolve(decidedChatId);
        // blocker 2: backgroundRefresh + captured generation so a Chat
        // switch before this follow-up returns cannot overwrite the
        // newly-visible Chat.
        void loadChatMessages(decidedChatId, {
          showLoadingState: false,
          hydrateDurableDecisions: false,
          backgroundRefresh: true,
          expectedUiScopeGeneration: decidedGeneration,
        });
      }
    } catch (error) {
      setPendingOperationsError(error instanceof Error ? error.message : 'Could not record this decision.');
    } finally {
      setDecidingPendingOperationId('');
    }
  }

  // Runtime Sessions Concurrency and Live System Panel Foundation Phase 1
  // ADR SS8: sourced from the existing instance-wide GET
  // /api/terminal/sessions (no new list endpoint) -- filtered client-side
  // to non-terminated statuses only, matching _SLOT_CONSUMING_STATUSES on
  // the backend (apps/server/app/terminal_sessions.py). This is a
  // diagnostic/recovery surface, not a live registry: it reflects
  // whatever GET returned at the moment of the last (re)open or Refresh
  // click, exactly like PendingExternalOperationsOverlay's own list above.
  async function refreshRuntimeSessionsOverlay() {
    // Implementation Review correction (Must Fix 1): captured before any
    // await, exactly like promptEditorRequestTokenRef's own call sites --
    // re-checked before every state mutation this response could still
    // produce, so a GET that started before a newer Refresh, a successful
    // Terminate, or an overlay close/reopen can never land afterward and
    // overwrite that newer state.
    const requestToken = ++runtimeSessionsOverlayRequestTokenRef.current;
    setIsRuntimeSessionsOverlayLoading(true);
    setRuntimeSessionsOverlayError('');
    try {
      const response = await fetch(`${apiBase}/api/terminal/sessions`);
      if (!response.ok) throw new Error(`Could not load Runtime sessions (${response.status}).`);
      const data = (await response.json()) as { sessions: RuntimeSessionSummary[] };
      if (requestToken !== runtimeSessionsOverlayRequestTokenRef.current) return;
      setRuntimeSessionsOverlayList(data.sessions.filter((session) => liveRuntimeSessionStatuses.has(session.status)));
    } catch (error) {
      if (requestToken !== runtimeSessionsOverlayRequestTokenRef.current) return;
      setRuntimeSessionsOverlayError(
        error instanceof Error ? error.message : 'Could not load Runtime sessions.',
      );
    } finally {
      if (requestToken === runtimeSessionsOverlayRequestTokenRef.current) {
        setIsRuntimeSessionsOverlayLoading(false);
      }
    }
  }

  function openRuntimeSessionsOverlay() {
    setIsRuntimeSessionsOverlayOpen(true);
    void refreshRuntimeSessionsOverlay();
  }

  // Implementation Review correction (Must Fix 1): mirrors
  // closePromptEditor()'s own token bump -- closing must invalidate any
  // Refresh/Terminate response this overlay lifecycle is still waiting on,
  // so a request begun before close can never mutate state a later reopen
  // (or nothing at all, if never reopened) should own instead.
  function closeRuntimeSessionsOverlay() {
    runtimeSessionsOverlayRequestTokenRef.current += 1;
    setIsRuntimeSessionsOverlayOpen(false);
  }

  // Selected-session authoritative Terminate (ADR SS8-SS9): uses the exact
  // session row's own project_id/workspace_id -- never selectedProject/
  // selectedWorkspace, which may be a different Workspace entirely (the
  // narrow cross-Workspace Terminate the overlay's list intentionally
  // makes reachable, SS9.1) -- through the same hardened, ownership-
  // validated /terminate endpoint Stop itself uses. If this exact
  // session_id happens to be this tab's own tracked terminalSessionId
  // while it is not actively WebSocket-attached (interrupted, so no
  // incoming "exited" frame will ever arrive to reconcile it the way
  // attachTerminalSocket's onmessage handler already does for the
  // attached/running case), release this tab's own lifecycle slot too --
  // otherwise it would keep showing a stale Interrupted/Resume UI for a
  // session that authoritatively no longer exists.
  //
  // Implementation Review correction (Must Fix 1): captures the overlay's
  // own request token at the same discipline as refreshRuntimeSessionsOverlay
  // -- an overlay close/reopen while this call is in flight must not let
  // its error land in a newer overlay lifecycle. On success, bumps the
  // shared token itself: a Refresh GET already in flight when this
  // Terminate completes captured the OLD (still-live) list and must not be
  // allowed to resolve afterward and reinsert the session this just
  // authoritatively removed.
  async function terminateRuntimeSessionFromOverlay(session: RuntimeSessionSummary) {
    const requestToken = runtimeSessionsOverlayRequestTokenRef.current;
    setTerminatingRuntimeSessionId(session.session_id);
    setRuntimeSessionsOverlayError('');
    try {
      const query = new URLSearchParams({ project_id: session.project_id, workspace_id: session.workspace_id });
      const response = await fetch(
        `${apiBase}/api/terminal/sessions/${encodeURIComponent(session.session_id)}/terminate?${query.toString()}`,
        { method: 'POST' },
      );
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not terminate this Runtime session (${response.status}).`);
      }
      // Invalidate any Refresh still in flight for this overlay lifecycle
      // before applying the authoritative removal below -- see this
      // function's own comment above and runtimeSessionsOverlayRequestTokenRef.
      runtimeSessionsOverlayRequestTokenRef.current += 1;
      setRuntimeSessionsOverlayList((current) => current.filter((item) => item.session_id !== session.session_id));

      if (
        session.session_id === terminalSessionId &&
        terminalLifecycleRef.current.phase === 'interrupted'
      ) {
        const generation = terminalLifecycleRef.current.generation;
        releaseTerminalLifecycle(generation);
        setTerminalStatus('stopped');
        setTerminalSessionId('');
        setTerminalSessionProjectId('');
        setTerminalSessionWorkspaceId('');
      }

      Diagnostics.log({
        category: 'UI',
        component: 'RuntimeSession',
        action: 'RUNTIME_SESSION_TERMINATED_FROM_OVERLAY',
        reason: 'user_click',
        message: 'Runtime session terminated from the Runtime Sessions overlay',
        details: { sessionId: session.session_id, agentId: session.agent_id, providerId: session.provider_id },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not terminate this Runtime session.';
      if (requestToken === runtimeSessionsOverlayRequestTokenRef.current) {
        setRuntimeSessionsOverlayError(message);
      }
      Diagnostics.log({
        category: 'ERROR',
        component: 'RuntimeSession',
        action: 'RUNTIME_SESSION_TERMINATE_FROM_OVERLAY_FAILED',
        reason: 'user_click',
        message: 'Failed to terminate a Runtime session from the Runtime Sessions overlay',
        details: { sessionId: session.session_id, error: message },
      });
    } finally {
      // Functional update, not a plain '' set: a stale settle here must
      // never clear a *different*, newer terminateRuntimeSessionFromOverlay
      // call's own in-flight marker (terminatingRuntimeSessionId is one
      // shared slot, not keyed per session_id).
      setTerminatingRuntimeSessionId((current) => (current === session.session_id ? '' : current));
    }
  }

  async function fetchTools() {
    setIsToolsLoading(true);
    setToolsError('');
    try {
      const response = await fetch(`${apiBase}/api/tools`);
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load tools (${response.status}).`);
      }
      const data = (await response.json()) as { tools: ToolInfo[] };
      setTools(data.tools);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ToolRegistry',
        action: 'TOOL_REGISTRY_LOADED',
        reason: 'api_response',
        message: 'Tool registry loaded',
        details: { toolCount: data.tools.length },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not load tools.';
      setToolsError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'ToolRegistry',
        action: 'TOOL_REGISTRY_LOAD_FAILED',
        reason: 'api_response',
        message: 'Tool registry load failed',
        details: { error: message },
      });
    } finally {
      setIsToolsLoading(false);
    }
  }

  async function runGitToolAction(action: GitToolAction) {
    if (!selectedProject || !selectedWorkspace) {
      setGitToolRunError('Select a project and workspace first.');
      return;
    }

    setRunningGitToolAction(action);
    setGitToolRunError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/git/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: selectedProject.id,
          workspace_id: selectedWorkspace.id,
          action,
        }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not run git ${action} (${response.status}).`);
      }
      const result = (await response.json()) as ToolExecutionResult;
      setGitToolResult(result);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ToolsOverlay',
        action: 'GIT_TOOL_ACTION_COMPLETED',
        reason: 'api_response',
        message: 'Git tool action completed',
        details: {
          action,
          status: result.status,
          exitCode: result.exit_code,
          truncated: result.truncated,
        },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : `Could not run git ${action}.`;
      setGitToolRunError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'ToolsOverlay',
        action: 'GIT_TOOL_ACTION_FAILED',
        reason: 'api_response',
        message: 'Git tool action failed',
        details: { action, error: message },
      });
    } finally {
      setRunningGitToolAction('');
    }
  }

  async function runDockerToolAction(action: DockerToolAction) {
    setRunningDockerToolAction(action);
    setDockerToolRunError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/docker/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not run docker ${action} (${response.status}).`);
      }
      const result = (await response.json()) as ToolExecutionResult;
      setDockerToolResult(result);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ToolsOverlay',
        action: 'DOCKER_TOOL_ACTION_COMPLETED',
        reason: 'api_response',
        message: 'Docker tool action completed',
        details: {
          action,
          status: result.status,
          exitCode: result.exit_code,
          truncated: result.truncated,
        },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : `Could not run docker ${action}.`;
      setDockerToolRunError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'ToolsOverlay',
        action: 'DOCKER_TOOL_ACTION_FAILED',
        reason: 'api_response',
        message: 'Docker tool action failed',
        details: { action, error: message },
      });
    } finally {
      setRunningDockerToolAction('');
    }
  }

  async function runPostgresToolAction(action: PostgresToolAction) {
    setRunningPostgresToolAction(action);
    setPostgresToolRunError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/postgres/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not run PostgreSQL ${action} (${response.status}).`);
      }
      const result = (await response.json()) as ToolExecutionResult;
      setPostgresToolResult(result);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'ToolsOverlay',
        action: 'POSTGRES_TOOL_ACTION_COMPLETED',
        reason: 'api_response',
        message: 'PostgreSQL tool action completed',
        details: {
          action,
          status: result.status,
          exitCode: result.exit_code,
          truncated: result.truncated,
        },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : `Could not run PostgreSQL ${action}.`;
      setPostgresToolRunError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'ToolsOverlay',
        action: 'POSTGRES_TOOL_ACTION_FAILED',
        reason: 'api_response',
        message: 'PostgreSQL tool action failed',
        details: { action, error: message },
      });
    } finally {
      setRunningPostgresToolAction('');
    }
  }

  async function checkWordPressTool() {
    setIsCheckingWordPress(true);
    setWordPressToolRunError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/wordpress/check`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not check WordPress readiness (${response.status}).`);
      }
      setWordPressReadiness((await response.json()) as WordPressReadinessResult);
    } catch (error) {
      setWordPressToolRunError(error instanceof Error ? error.message : 'Could not check WordPress readiness.');
    } finally {
      setIsCheckingWordPress(false);
    }
  }

  async function runWordPressToolAction(action: WordPressToolAction) {
    setRunningWordPressToolAction(action);
    setWordPressToolRunError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/wordpress/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not run WordPress ${action} (${response.status}).`);
      }
      setWordPressToolResult((await response.json()) as ToolExecutionResult);
    } catch (error) {
      setWordPressToolRunError(error instanceof Error ? error.message : `Could not run WordPress ${action}.`);
    } finally {
      setRunningWordPressToolAction('');
    }
  }

  async function checkTelegramBotTool() {
    setIsCheckingTelegramBot(true);
    setTelegramBotRunError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/telegram_bot/check`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not check Telegram Bot readiness (${response.status}).`);
      }
      setTelegramBotReadiness((await response.json()) as TelegramBotReadinessResult);
    } catch (error) {
      setTelegramBotRunError(error instanceof Error ? error.message : 'Could not check Telegram Bot readiness.');
    } finally {
      setIsCheckingTelegramBot(false);
    }
  }

  async function runTelegramBotAction(action: TelegramBotToolAction) {
    setRunningTelegramBotAction(action);
    setTelegramBotRunError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/telegram_bot/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not run Telegram Bot ${action} (${response.status}).`);
      }
      setTelegramBotResult((await response.json()) as ToolExecutionResult);
    } catch (error) {
      setTelegramBotRunError(error instanceof Error ? error.message : `Could not run Telegram Bot ${action}.`);
    } finally {
      setRunningTelegramBotAction('');
    }
  }

  // Telegram MTProto Tool Execution Phase 1 (docs/decisions/
  // telegram-mtproto-tool-execution-phase1-adr.md SS5.8/SS5.12): every
  // handler below sends exactly one POST with a JSON body (never a query
  // string), clears its own transient input immediately after sending
  // (before the response resolves, so it clears on both success and
  // failure), and never calls Diagnostics.log with the submitted value or
  // the raw request/response -- mirroring checkTelegramBotTool/
  // runTelegramBotAction above, which already omit Diagnostics entirely
  // for credential-bearing calls.
  async function fetchTelegramMtprotoStatus() {
    setIsTelegramMtprotoBusy(true);
    setTelegramMtprotoError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/telegram_mtproto/status`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not check Telegram MTProto status (${response.status}).`);
      }
      setTelegramMtprotoStatus((await response.json()) as TelegramMtprotoStatusResult);
    } catch (error) {
      setTelegramMtprotoError(error instanceof Error ? error.message : 'Could not check Telegram MTProto status.');
    } finally {
      setIsTelegramMtprotoBusy(false);
    }
  }

  async function submitTelegramMtprotoPhone() {
    const phone = telegramMtprotoPhone;
    setTelegramMtprotoPhone('');
    setIsTelegramMtprotoBusy(true);
    setTelegramMtprotoError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/telegram_mtproto/login/phone`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ phone }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not start Telegram MTProto login (${response.status}).`);
      }
      setTelegramMtprotoStatus((await response.json()) as TelegramMtprotoStatusResult);
    } catch (error) {
      setTelegramMtprotoError(error instanceof Error ? error.message : 'Could not start Telegram MTProto login.');
    } finally {
      setIsTelegramMtprotoBusy(false);
    }
  }

  async function submitTelegramMtprotoCode() {
    const code = telegramMtprotoCode;
    setTelegramMtprotoCode('');
    setIsTelegramMtprotoBusy(true);
    setTelegramMtprotoError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/telegram_mtproto/login/code`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not submit the Telegram MTProto login code (${response.status}).`);
      }
      setTelegramMtprotoStatus((await response.json()) as TelegramMtprotoStatusResult);
    } catch (error) {
      setTelegramMtprotoError(error instanceof Error ? error.message : 'Could not submit the Telegram MTProto login code.');
    } finally {
      setIsTelegramMtprotoBusy(false);
    }
  }

  async function submitTelegramMtprotoPassword() {
    const password = telegramMtprotoPassword;
    setTelegramMtprotoPassword('');
    setIsTelegramMtprotoBusy(true);
    setTelegramMtprotoError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/telegram_mtproto/login/password`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not submit the Telegram MTProto password (${response.status}).`);
      }
      setTelegramMtprotoStatus((await response.json()) as TelegramMtprotoStatusResult);
    } catch (error) {
      setTelegramMtprotoError(error instanceof Error ? error.message : 'Could not submit the Telegram MTProto password.');
    } finally {
      setIsTelegramMtprotoBusy(false);
    }
  }

  async function cancelTelegramMtprotoLogin() {
    setTelegramMtprotoCode('');
    setTelegramMtprotoPassword('');
    setIsTelegramMtprotoBusy(true);
    setTelegramMtprotoError('');
    try {
      const response = await fetch(`${apiBase}/api/tools/telegram_mtproto/login/cancel`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not cancel the Telegram MTProto login attempt (${response.status}).`);
      }
      setTelegramMtprotoStatus((await response.json()) as TelegramMtprotoStatusResult);
    } catch (error) {
      setTelegramMtprotoError(error instanceof Error ? error.message : 'Could not cancel the Telegram MTProto login attempt.');
    } finally {
      setIsTelegramMtprotoBusy(false);
    }
  }

  // Telegram MTProto Tool Execution Phase 1 Review Fix (Finding 4):
  // closing ToolsOverlay is a UI-abandonment path -- any unsubmitted
  // phone/code/password must not survive close/reopen. This is the only
  // place ToolsOverlay's isToolsOverlayOpen is ever set back to false, so
  // clearing here covers every close trigger (explicit Close button,
  // backdrop click, or any future close affordance) without duplicating
  // the clear at each call site.
  function closeToolsOverlay() {
    setTelegramMtprotoPhone('');
    setTelegramMtprotoCode('');
    setTelegramMtprotoPassword('');
    setIsToolsOverlayOpen(false);
  }

  async function fetchDiagnosticsTimelineEvents() {
    setIsDiagnosticsTimelineLoading(true);
    setDiagnosticsTimelineError('');
    try {
      const response = await fetch(`${apiBase}/api/events`);
      if (!response.ok) throw new Error(`Could not load events (status ${response.status}).`);
      const data = (await response.json()) as { events: BackendDiagnosticsEvent[] };
      setDiagnosticsTimelineEvents(data.events);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'DiagnosticsTimeline',
        action: 'DIAGNOSTICS_TIMELINE_LOADED',
        reason: 'api_response',
        message: 'DIAGNOSTICS_TIMELINE_LOADED',
        details: { count: data.events.length },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not load events.';
      setDiagnosticsTimelineError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'DiagnosticsTimeline',
        action: 'DIAGNOSTICS_TIMELINE_LOAD_FAILED',
        reason: 'api_response',
        message: 'DIAGNOSTICS_TIMELINE_LOAD_FAILED',
        details: { error: message },
      });
    } finally {
      setIsDiagnosticsTimelineLoading(false);
    }
  }

  // Agent Health Durable History Foundation Phase 1 (docs/decisions/
  // agent-health-durable-history-foundation-phase1-adr.md section 4.2):
  // reuses the existing, unmodified GET /api/chat-runs/history endpoint --
  // no new query parameter, no new endpoint. Records are filtered per agent
  // by the caller (buildAgentHealth()), the same client-side-filter pattern
  // already used for EventBus events.
  async function fetchAgentHealthChatRunHistory() {
    const requestToken = agentHealthChatRunHistoryRequestTokenRef.current;
    if (!selectedProject || !selectedWorkspace) {
      // Section 4.7: nothing to query -- leave the durable source as
      // unavailable (null) rather than attempting a request.
      return;
    }
    try {
      const projectId = encodeURIComponent(selectedProject.id);
      const workspaceId = encodeURIComponent(selectedWorkspace.id);
      const response = await fetch(
        `${apiBase}/api/chat-runs/history?project_id=${projectId}&workspace_id=${workspaceId}&limit=${agentHealthChatRunHistoryLimit}`,
      );
      if (requestToken !== agentHealthChatRunHistoryRequestTokenRef.current) return;
      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Could not load Chat Run history for Agent Health (status ${response.status}).`);
      }
      const data = (await response.json()) as ChatRunHistoryListResponse;
      if (requestToken !== agentHealthChatRunHistoryRequestTokenRef.current) return;
      setAgentHealthChatRunHistory(data.executions);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'AgentsOverlay',
        action: 'AGENT_HEALTH_CHAT_RUN_HISTORY_LOADED',
        reason: 'api_response',
        message: 'AGENT_HEALTH_CHAT_RUN_HISTORY_LOADED',
        details: { count: data.executions.length },
      });
    } catch (error) {
      if (requestToken !== agentHealthChatRunHistoryRequestTokenRef.current) return;
      const message = error instanceof Error ? error.message : 'Could not load Chat Run history for Agent Health.';
      setAgentHealthChatRunHistory(null);
      setAgentHealthChatRunHistoryError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'AgentsOverlay',
        action: 'AGENT_HEALTH_CHAT_RUN_HISTORY_LOAD_FAILED',
        reason: 'api_response',
        message: 'AGENT_HEALTH_CHAT_RUN_HISTORY_LOAD_FAILED',
        details: { error: message },
      });
    }
  }

  async function exportUnifiedDiagnostics() {
    let backendEvents: BackendDiagnosticsEvent[];
    try {
      const response = await fetch(`${apiBase}/api/events`);
      if (!response.ok) throw new Error(`Could not export diagnostics events (status ${response.status}).`);
      const data = (await response.json()) as { events: BackendDiagnosticsEvent[] };
      backendEvents = Array.isArray(data.events) ? data.events : [];
      setDiagnosticsTimelineEvents(backendEvents);
      setDiagnosticsTimelineError('');
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not export diagnostics events.';
      setDiagnosticsTimelineError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'DiagnosticsTimeline',
        action: 'UNIFIED_DIAGNOSTICS_EXPORT_FAILED',
        reason: 'api_response',
        message: 'Unified diagnostics export failed',
        details: { error: message },
      });
      throw new Error(message);
    }

    const exportedAt = new Date().toISOString();
    const payload: UnifiedDiagnosticsExport = {
      export_version: 1,
      exported_at: exportedAt,
      notes: [
        'backend_events reflects only events recorded since the last backend restart (EventBus is in-memory).',
        'frontend_debug_logs reflects only this browser session/tab (sessionStorage, capped at 300 entries).',
        'diagnostics export may contain sensitive data from logs, errors, command previews, and event payloads.',
      ],
      frontend_debug_logs: Diagnostics.getEvents(),
      backend_events: backendEvents,
      agent_health_snapshot: buildAgentHealthSnapshot(agents, agentCheckStates, backendEvents),
    };
    const filename = `ai-platform-diagnostics-${safeExportTimestamp(new Date(exportedAt))}.json`;
    downloadJsonFile(filename, JSON.stringify(payload, null, 2));
    Diagnostics.log({
      category: 'UI',
      component: 'DiagnosticsTimeline',
      action: 'UNIFIED_DIAGNOSTICS_EXPORTED',
      reason: 'manual_button',
      message: 'Unified diagnostics exported',
      details: {
        filename,
        frontendDebugLogCount: payload.frontend_debug_logs.length,
        backendEventCount: payload.backend_events.length,
        agentHealthCount: payload.agent_health_snapshot.length,
      },
    });
  }

  async function refreshLiveSystemMetrics() {
    // Implementation Review Must Fix 3: captured once per call, checked
    // before either branch applies state, so an overlapping call (a newer
    // poll tick firing before this one resolves) or a call whose polling
    // lifecycle already ended (panel hidden -- see the effect's cleanup
    // below) cannot overwrite newer state with a stale success or a stale
    // error. Same discard-if-stale shape as openPromptEditor() above.
    const requestToken = ++liveSystemMetricsRequestTokenRef.current;
    try {
      const response = await fetch(`${apiBase}/api/live-system-metrics`);
      if (!response.ok) throw new Error(`Could not load Live System metrics (status ${response.status}).`);
      const data = (await response.json()) as LiveSystemMetrics;
      if (requestToken !== liveSystemMetricsRequestTokenRef.current) return;
      setLiveSystemMetrics(data);
      setLiveSystemMetricsError('');
    } catch (error) {
      if (requestToken !== liveSystemMetricsRequestTokenRef.current) return;
      setLiveSystemMetricsError('Live System metrics unavailable.');
      Diagnostics.log({
        category: 'NETWORK',
        component: 'LiveSystemPanel',
        action: 'LIVE_SYSTEM_METRICS_REFRESH_FAILED',
        reason: 'api_response',
        message: 'Could not refresh Live System metrics',
        details: formatUnknownDetails(error),
      });
    }
  }

  async function refreshTerminalSessionDiagnostics(sessionId: string) {
    try {
      const response = await fetch(
        `${apiBase}/api/events?subject_type=terminal_session&subject_id=${encodeURIComponent(sessionId)}`,
      );
      if (!response.ok) throw new Error(`Could not load terminal session events (status ${response.status}).`);
      const data = (await response.json()) as { events: BackendDiagnosticsEvent[] };
      setDiagnosticsTimelineEvents((current) => mergeDiagnosticsEvents(current, data.events));
      const dangerousEvent = [...data.events].reverse().find((event) => event.event_type === 'dangerous_command_detected');
      if (dangerousEvent) {
        const matchedRule = dangerousEvent.payload?.matched_rule;
        setTerminalSafetyWarning(
          typeof matchedRule === 'string' ? `Audit warning: ${matchedRule}` : 'Audit warning: dangerous input detected',
        );
      }
    } catch (error) {
      Diagnostics.log({
        category: 'NETWORK',
        component: 'RuntimeSession',
        action: 'TERMINAL_EVENTS_REFRESH_FAILED',
        reason: 'api_response',
        message: 'Could not refresh terminal session diagnostics',
        details: formatUnknownDetails(error),
      });
    }
  }

  // Returns the status it computed and applied (or null if the call
  // errored, or was superseded before it could apply anything), so
  // reconciliation-on-mount can act on the up-to-date result without
  // racing React's async state updates.
  async function refreshAgentInteractionDiagnostics(sessionId: string): Promise<AgentInteractionStatus | null> {
    try {
      const response = await fetch(
        `${apiBase}/api/events?subject_type=agent_interaction_session&subject_id=${encodeURIComponent(sessionId)}`,
      );
      if (!response.ok) throw new Error(`Could not load Agent Interaction events (status ${response.status}).`);
      const data = (await response.json()) as { events: BackendDiagnosticsEvent[] };
      setDiagnosticsTimelineEvents((current) => mergeDiagnosticsEvents(current, data.events));

      // Defaulting to 'running' here was a bug: an empty (or garbage/
      // unknown session_id) event history would then be reported as an
      // active session. 'idle' is the correct default -- only an actual
      // agent_interaction_session_started event below may claim 'running',
      // which is always present in the full history of any session that
      // genuinely exists (list_events replays from the beginning every
      // call, it is never incremental).
      let nextStatus: AgentInteractionStatus = 'idle';
      let nextPendingRequest: AgentInteractionPendingRequest | null = null;
      let nextErrorMessage = '';

      for (const event of data.events) {
        const payload = event.payload;
        if (!payload) continue;
        if (event.event_type === 'agent_interaction_session_started') {
          nextStatus = 'running';
          continue;
        }
        if (event.event_type === 'agent_interaction_requested') {
          const requestId = payload.request_id;
          if (typeof requestId !== 'string') continue;
          const options = Array.isArray(payload.options)
            ? payload.options
                .map((option) => {
                  if (!option || typeof option !== 'object' || !('option_id' in option)) return null;
                  const optionId = option.option_id;
                  return optionId === 'allow_once' || optionId === 'allow_always' || optionId === 'reject_once'
                    ? optionId
                    : null;
                })
                .filter((option): option is AgentInteractionDecision => option !== null)
            : [];
          nextPendingRequest = {
            requestId,
            command: typeof payload.command === 'string' ? payload.command : null,
            reason: typeof payload.reason === 'string' ? payload.reason : null,
            options,
          };
          continue;
        }
        if (event.event_type === 'agent_interaction_resolved') {
          if (nextPendingRequest?.requestId === payload.request_id) nextPendingRequest = null;
          continue;
        }
        if (event.event_type === 'agent_interaction_session_ended') {
          const endedStatus = payload.status;
          nextStatus =
            endedStatus === 'completed' || endedStatus === 'failed' || endedStatus === 'cancelled'
              ? endedStatus
              : 'failed';
          nextPendingRequest = null;
          nextErrorMessage = typeof payload.error === 'string' ? payload.error : '';
        }
      }

      if (sessionId !== agentInteractionSessionId) return null;
      setAgentInteractionStatus(nextStatus);
      setAgentInteractionPendingRequest(nextPendingRequest);
      setAgentInteractionErrorMessage(nextErrorMessage);
      return nextStatus;
    } catch (error) {
      if (sessionId !== agentInteractionSessionId) return null;
      setAgentInteractionErrorMessage(
        error instanceof Error ? error.message : 'Could not refresh Agent Interaction events.',
      );
      Diagnostics.log({
        category: 'NETWORK',
        component: 'AgentInteraction',
        action: 'AGENT_INTERACTION_EVENTS_REFRESH_FAILED',
        reason: 'api_response',
        message: 'Could not refresh Agent Interaction diagnostics',
        details: formatUnknownDetails(error),
      });
      return null;
    }
  }

  async function uploadWorkspaceMemoryFiles(
    fileList: FileList | File[],
    kind: 'temporary' | 'persistent' = 'persistent',
    expiresAt: string | null = null,
  ) {
    const files = Array.from(fileList).filter(isUploadableFile);
    if (files.length === 0) return;
    if (!selectedProject || !selectedWorkspace) {
      setWorkspaceMemoryError('Select a project and workspace first.');
      return;
    }

    setIsUploadingWorkspaceMemory(true);
    setWorkspaceMemoryError('');
    Diagnostics.log({
      category: 'UI',
      component: 'WorkspaceMemory',
      action: 'WORKSPACE_MEMORY_UPLOAD_STARTED',
      reason: 'user_select',
      message: 'WORKSPACE_MEMORY_UPLOAD_STARTED',
      details: {
        projectId: selectedProject.id,
        workspaceId: selectedWorkspace.id,
        filenames: files.map((file) => file.name),
        kind,
      },
    });

    try {
      const formData = new FormData();
      formData.append('project_id', selectedProject.id);
      formData.append('workspace_id', selectedWorkspace.id);
      // Workspace Memory Foundation Phase 2 (docs/decisions/
      // workspace-memory-foundation-phase2-adr.md SS4.3): kind is only sent
      // when Temporary, matching the backend contract exactly -- omitting
      // it preserves Phase 1 behavior (kind="persistent"). expires_at is
      // only ever sent alongside kind="temporary".
      if (kind === 'temporary') {
        formData.append('kind', kind);
        if (expiresAt) formData.append('expires_at', expiresAt);
      }
      files.forEach((file) => formData.append('files', file, file.name));

      const response = await fetch(`${apiBase}/api/workspace-memory/upload`, {
        method: 'POST',
        body: formData,
      });

      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Upload to Memory failed (${response.status}).`);
      }

      const data = (await response.json()) as { documents: WorkspaceMemoryDocument[] };
      Diagnostics.log({
        category: 'NETWORK',
        component: 'WorkspaceMemory',
        action: 'WORKSPACE_MEMORY_UPLOAD_COMPLETED',
        reason: 'api_response',
        message: 'WORKSPACE_MEMORY_UPLOAD_COMPLETED',
        details: { documentIds: data.documents.map((document) => document.id) },
      });
      await fetchWorkspaceMemoryDocuments();
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      setWorkspaceMemoryError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'WorkspaceMemory',
        action: 'WORKSPACE_MEMORY_UPLOAD_FAILED',
        reason: 'api_response',
        message: 'WORKSPACE_MEMORY_UPLOAD_FAILED',
        details: { error: message },
      });
    } finally {
      setIsUploadingWorkspaceMemory(false);
    }
  }

  async function deleteWorkspaceMemoryDocument(documentId: string) {
    if (!selectedProject || !selectedWorkspace) return;

    setDeletingMemoryDocumentId(documentId);
    setWorkspaceMemoryError('');
    Diagnostics.log({
      category: 'UI',
      component: 'WorkspaceMemory',
      action: 'WORKSPACE_MEMORY_DELETE_STARTED',
      reason: 'user_click',
      message: 'WORKSPACE_MEMORY_DELETE_STARTED',
      details: { projectId: selectedProject.id, workspaceId: selectedWorkspace.id, documentId },
    });

    try {
      const url = `${apiBase}/api/workspace-memory/${encodeURIComponent(documentId)}?project_id=${encodeURIComponent(selectedProject.id)}&workspace_id=${encodeURIComponent(selectedWorkspace.id)}`;
      const response = await fetch(url, { method: 'DELETE' });

      if (!response.ok) {
        const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(errorBody?.detail || `Delete failed (${response.status}).`);
      }

      const data = (await response.json()) as { documents: WorkspaceMemoryDocument[] };
      setWorkspaceMemoryDocuments(data.documents);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'WorkspaceMemory',
        action: 'WORKSPACE_MEMORY_DELETE_COMPLETED',
        reason: 'api_response',
        message: 'WORKSPACE_MEMORY_DELETE_COMPLETED',
        details: { documentId },
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      setWorkspaceMemoryError(message);
      Diagnostics.log({
        category: 'ERROR',
        component: 'WorkspaceMemory',
        action: 'WORKSPACE_MEMORY_DELETE_FAILED',
        reason: 'api_response',
        message: 'WORKSPACE_MEMORY_DELETE_FAILED',
        details: { documentId, error: message },
      });
    } finally {
      setDeletingMemoryDocumentId('');
    }
  }

  function artifactUrl(artifact: ArtifactReference, action: 'open' | 'download') {
    if (!selectedProject || !selectedWorkspace) return '';
    const query = `project_id=${encodeURIComponent(selectedProject.id)}&workspace_id=${encodeURIComponent(selectedWorkspace.id)}`;
    return `${apiBase}/api/artifacts/${encodeURIComponent(artifact.id)}/${action}?${query}`;
  }

  function openArtifact(artifact: ArtifactReference) {
    const url = artifactUrl(artifact, 'open');
    if (!url) return;
    window.open(url, '_blank', 'noopener,noreferrer');
    Diagnostics.log({
      category: 'UI',
      component: 'Artifacts',
      action: 'ARTIFACT_OPEN',
      reason: 'user_click',
      message: 'ARTIFACT_OPEN',
      details: { artifactId: artifact.id, filename: artifact.filename },
    });
  }

  function downloadArtifact(artifact: ArtifactReference) {
    const url = artifactUrl(artifact, 'download');
    if (!url) return;
    const link = document.createElement('a');
    link.href = url;
    link.download = artifact.filename;
    link.rel = 'noopener noreferrer';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    Diagnostics.log({
      category: 'UI',
      component: 'Artifacts',
      action: 'ARTIFACT_DOWNLOAD',
      reason: 'user_click',
      message: 'ARTIFACT_DOWNLOAD',
      details: { artifactId: artifact.id, filename: artifact.filename },
    });
  }

  async function attemptSaveArtifactToMemory(
    artifact: ArtifactReference,
    targetFilename?: string,
  ): Promise<{ ok: true } | { ok: false; status: number; message: string }> {
    if (!selectedProject || !selectedWorkspace) {
      return { ok: false, status: 0, message: 'No workspace selected.' };
    }
    const query =
      `project_id=${encodeURIComponent(selectedProject.id)}&workspace_id=${encodeURIComponent(selectedWorkspace.id)}` +
      (targetFilename ? `&target_filename=${encodeURIComponent(targetFilename)}` : '');
    const response = await fetch(`${apiBase}/api/artifacts/${encodeURIComponent(artifact.id)}/save-to-memory?${query}`, {
      method: 'POST',
    });

    if (!response.ok) {
      const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
      return { ok: false, status: response.status, message: errorBody?.detail || `Save to Memory failed (${response.status}).` };
    }
    return { ok: true };
  }

  async function markArtifactSavedToMemory(artifact: ArtifactReference) {
    setSavedArtifactIds((current) => new Set(current).add(artifact.id));
    // Always refresh, not just when the Memory panel happens to already
    // be open: workspaceMemoryDocuments is otherwise only fetched once,
    // by the useEffect keyed on selectedProject/selectedWorkspace
    // (mount / project switch) — opening the panel itself does not
    // refetch. Without this, a save made while the panel is closed left
    // the list stale until the next full page reload.
    await fetchWorkspaceMemoryDocuments();
  }

  async function saveArtifactToMemory(artifact: ArtifactReference) {
    if (!selectedProject || !selectedWorkspace) return;

    setSavingArtifactId(artifact.id);
    Diagnostics.log({
      category: 'UI',
      component: 'Artifacts',
      action: 'ARTIFACT_SAVE_TO_MEMORY_STARTED',
      reason: 'user_click',
      message: 'ARTIFACT_SAVE_TO_MEMORY_STARTED',
      details: { artifactId: artifact.id, filename: artifact.filename },
    });

    const result = await attemptSaveArtifactToMemory(artifact);
    setSavingArtifactId('');

    if (result.ok) {
      await markArtifactSavedToMemory(artifact);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Artifacts',
        action: 'ARTIFACT_SAVE_TO_MEMORY_COMPLETED',
        reason: 'api_response',
        message: 'ARTIFACT_SAVE_TO_MEMORY_COMPLETED',
        details: { artifactId: artifact.id },
      });
      return;
    }

    if (result.status === 409) {
      // A document with this filename already exists in Memory. Let the
      // user choose a different one instead of failing outright — never
      // automatically rename or silently overwrite.
      setFilenameConflict({ artifact, filename: artifact.filename, errorMessage: '' });
      Diagnostics.log({
        category: 'UI',
        component: 'Artifacts',
        action: 'ARTIFACT_SAVE_TO_MEMORY_CONFLICT',
        reason: 'api_response',
        message: 'ARTIFACT_SAVE_TO_MEMORY_CONFLICT',
        details: { artifactId: artifact.id, filename: artifact.filename },
      });
      return;
    }

    Diagnostics.log({
      category: 'ERROR',
      component: 'Artifacts',
      action: 'ARTIFACT_SAVE_TO_MEMORY_FAILED',
      reason: 'api_response',
      message: 'ARTIFACT_SAVE_TO_MEMORY_FAILED',
      details: { artifactId: artifact.id, error: result.message },
    });
  }

  function cancelFilenameConflict() {
    if (!filenameConflict) return;
    Diagnostics.log({
      category: 'UI',
      component: 'Artifacts',
      action: 'ARTIFACT_SAVE_TO_MEMORY_CONFLICT_CANCELLED',
      reason: 'user_click',
      message: 'ARTIFACT_SAVE_TO_MEMORY_CONFLICT_CANCELLED',
      details: { artifactId: filenameConflict.artifact.id },
    });
    setFilenameConflict(null);
  }

  async function retryFilenameConflictSave(filename: string) {
    if (!filenameConflict) return;
    const { artifact } = filenameConflict;

    setIsSavingFilenameConflict(true);
    Diagnostics.log({
      category: 'UI',
      component: 'Artifacts',
      action: 'ARTIFACT_SAVE_TO_MEMORY_RETRY_STARTED',
      reason: 'user_click',
      message: 'ARTIFACT_SAVE_TO_MEMORY_RETRY_STARTED',
      details: { artifactId: artifact.id, filename },
    });

    const result = await attemptSaveArtifactToMemory(artifact, filename);
    setIsSavingFilenameConflict(false);

    if (result.ok) {
      setFilenameConflict(null);
      await markArtifactSavedToMemory(artifact);
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Artifacts',
        action: 'ARTIFACT_SAVE_TO_MEMORY_RETRY_COMPLETED',
        reason: 'api_response',
        message: 'ARTIFACT_SAVE_TO_MEMORY_RETRY_COMPLETED',
        details: { artifactId: artifact.id, filename },
      });
      return;
    }

    // Never close the dialog on a failed retry -- show the backend's own
    // error and let the user edit the filename again.
    setFilenameConflict({ artifact, filename, errorMessage: result.message });
    Diagnostics.log({
      category: 'ERROR',
      component: 'Artifacts',
      action: 'ARTIFACT_SAVE_TO_MEMORY_RETRY_FAILED',
      reason: 'api_response',
      message: 'ARTIFACT_SAVE_TO_MEMORY_RETRY_FAILED',
      details: { artifactId: artifact.id, filename, error: result.message },
    });
  }

  async function waitForChatRun(
    runId: string,
    details: Record<string, unknown>,
    agentLabel: string,
    runChatScope: { chatId: string; projectId: string; workspaceId: string; generation: number },
  ) {
    // PEO Enforcement Foundation ADR Amendment 1 (SS5.26a requirement 1):
    // hydrate the transcript exactly once per approval boundary this run
    // enters -- not on every poll tick. Re-armed below whenever the run is
    // seen back in a non-paused active state, so a later boundary in the
    // same run (e.g. after revise_plan) hydrates again.
    let hydratedWaitingBoundary = false;
    // Implementation Review blocker 2: this loop outlives a Chat switch
    // (an approval wait can be minutes). Any write into globally-active UI
    // state (the paused banner, the transcript, the streaming placeholder)
    // must be applied ONLY while this run's Chat is still the selected one.
    // The generation check fails SYNCHRONOUSLY the moment the operator
    // starts navigating away: the genuine UI scope-transition paths bump
    // uiScopeGenerationRef before any selection setter -- selectChat /
    // startNewChat (via resetRunDeviceSelection), selectProject /
    // selectWorkspace / createProject, a loadProjects() reconciliation that
    // actually moves the scope (covering removeProject), and the
    // create/delete/clear paths. (Device-authority reset happens separately
    // in invalidateDeviceScopeAuthority(), which does NOT bump the
    // generation, so a normal same-scope reload keeps it stable.) This
    // closes the React tick where selectedChatScopeRef is briefly still
    // this run's Chat.
    const isRunChatStillActive = (): boolean =>
      runChatScope.generation === uiScopeGenerationRef.current &&
      selectedChatScopeRef.current.chatId === runChatScope.chatId &&
      selectedChatScopeRef.current.projectId === runChatScope.projectId &&
      selectedChatScopeRef.current.workspaceId === runChatScope.workspaceId;
    while (true) {
      await wait(chatRunPollIntervalMs);
      let response: Response;
      try {
        response = await fetch(`${apiBase}/api/chat/runs/${runId}`);
      } catch (error) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ChatService',
          action: 'CHAT_RUN_POLL_FAILED',
          reason: 'network_error',
          message: 'CHAT_RUN_POLL_FAILED',
          details: { ...details, runId, error: error instanceof Error ? error.message : 'network error' },
        });
        continue;
      }

      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ChatService',
          action: 'CHAT_RUN_POLL_FAILED',
          reason: 'api_response',
          message: 'CHAT_RUN_POLL_FAILED',
          details: { ...details, runId, status: response.status },
        });
        throw new ChatRequestError(`Chat run status failed with status ${response.status}. Retry is available.`);
      }

      const run = (await response.json()) as ChatRunStatus;
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'CHAT_RUN_STATUS_RECEIVED',
        reason: 'poll',
        message: 'CHAT_RUN_STATUS_RECEIVED',
        details: {
          ...details,
          runId,
          status: run.status,
          assistantMessageId: run.assistant_message_id,
          error: run.error,
          executorTimedOut: run.executor_timed_out ?? false,
        },
      });

      // First-Run Guidance Foundation Phase 1 (ADR SS7): waitForChatRun()
      // is the single owner of live status -- this is the only place
      // activeChatRun's status/anchor is updated from the authoritative
      // server record. Only queued/running ticks update it; the
      // completed/failed branches just below leave clearing entirely to
      // sendPrompt()'s finally block, so this state is never briefly set to
      // a 'completed'/'failed' value it cannot represent. The runId guard
      // prevents a late tick from an abandoned run from overwriting a
      // newer, still-active run's status.
      if (run.status === 'queued' || run.status === 'running' || run.status === 'waiting_for_human_approval') {
        const anchorSource = run.status === 'running' ? (run.started_at ?? run.created_at) : run.created_at;
        const anchorMs = anchorSource ? Date.parse(anchorSource) : NaN;
        setActiveChatRun((current) => {
          if (!current || current.runId !== runId) return current;
          return {
            ...current,
            status: run.status as 'queued' | 'running' | 'waiting_for_human_approval',
            anchorTimestampMs: Number.isFinite(anchorMs) ? anchorMs : current.anchorTimestampMs,
          };
        });
      }

      // PEO Enforcement Foundation ADR Amendment 1 (SS5.26a requirement 1,
      // 11): a run seen in (or resumed to) an active non-paused state drops
      // any paused-approval banner for it. The functional updater only
      // clears the entry for THIS run, so it is inherently scope-safe even
      // if another Chat is selected.
      if (run.status === 'queued' || run.status === 'running') {
        setPausedApprovalRun((current) =>
          current && current.runId === runId ? undefined : current,
        );
        if (hydratedWaitingBoundary) {
          // The boundary hydration replaced the transcript, dropping the
          // optimistic "…is working…" placeholder. The run has resumed
          // after the operator's decision -- restore a streaming
          // placeholder so the existing live status decoration returns for
          // the post-approval phase, and re-arm one-time hydration for any
          // later boundary in this same run. blocker 2: only touch the
          // transcript while this run's Chat is still the visible one.
          hydratedWaitingBoundary = false;
          if (isRunChatStillActive()) {
            setMessages((current) =>
              current.some((message) => message.status === 'streaming')
                ? current
                : [...current, { id: createId(), role: 'assistant', content: `${agentLabel} is working...`, status: 'streaming' }],
            );
          }
        }
      }

      // PEO Enforcement Foundation SS5.26: a run paused at a human-approval
      // boundary is neither done nor failed -- surface the waiting state
      // (handled by the setActiveChatRun above) and keep polling. The
      // server-side run continues regardless of this tab; after the
      // operator decides, the boundary resolves, the run returns to
      // 'running', and this same loop observes the eventual
      // 'completed'/'failed' with no extra user action.
      //
      // ADR Amendment 1 (SS5.26a requirements 1-3, 6): before continuing to
      // poll, make the already-durable pre-approval assistant turn(s) up to
      // the boundary visible in the active main Chat and raise the
      // persistent paused indication -- driven entirely by durable
      // messages + durable PEO state, with no dependence on any EventBus
      // event. Hydration runs once per boundary (hydratedWaitingBoundary),
      // not every 1.5s tick.
      if (run.status === 'waiting_for_human_approval') {
        // blocker 2: only raise the banner / hydrate the transcript while
        // this run's Chat is the visible one. If the operator is elsewhere,
        // skip silently -- the next tick re-checks (no network cost), and
        // re-selecting this Chat reconstructs the state from durable data
        // (resolveWaitingApprovalForChat + the ordinary transcript load).
        if (isRunChatStillActive()) {
          setPausedApprovalRun((current) =>
            current && current.runId === runId && current.chatId === run.chat_id
              ? current
              : { runId, chatId: run.chat_id },
          );
          if (!hydratedWaitingBoundary) {
            // blocker 1: latch the one-time flag ONLY on a genuinely
            // applied durable hydration. `ok:false` is a transient fetch
            // failure -- leave the flag false so the next waiting tick
            // retries at this same cadence. `superseded` still counts as
            // done: the operator left the Chat and re-selecting it performs
            // a full reload.
            const hydration = await loadChatMessages(run.chat_id, {
              showLoadingState: false,
              hydrateDurableDecisions: false,
              backgroundRefresh: true,
              expectedUiScopeGeneration: runChatScope.generation,
            });
            if (hydration.ok) hydratedWaitingBoundary = true;
          }
        }
        continue;
      }

      if (run.status === 'completed') return run;
      if (run.status === 'failed') {
        // Keyed by the server's run.chat_id, not the visible Chat (ADR SS8.1).
        // A user-cancelled Run is ignored inside recordRunFailure.
        noteTerminalRunFailure(run);
        throw new ChatRequestError(run.error || 'Chat run failed. Retry is available.', {
          isTimeout: Boolean(run.executor_timed_out),
          isCancelled: Boolean(run.executor_cancelled),
          isExecutorFailure: run.failure_reason === 'executor_error',
          changedAfterFailure: Boolean(run.changed_after_failure),
          isTerminalRunFailure: !run.executor_cancelled,
        });
      }
    }
  }

  async function sendPrompt() {
    const trimmed = prompt.trim();
    // activeAgentId is '' exactly when no chat is selected and no explicit
    // agent has been chosen yet (see nextChatAgentId). Refuse to send in
    // that state instead of letting createChat() invent a default agent -
    // this must hold even if Send/Enter is triggered while the button
    // itself is disabled (e.g. Ctrl/Cmd+Enter in the composer).
    if ((!trimmed && pendingAttachments.length === 0) || !selectedProject || !selectedWorkspace || isSending || !activeAgentId) return;
    if (activeAgent && !activeAgent.selectable) {
      reportTransientError(activeAgentChatGuardMessage);
      return;
    }
    const messageText = trimmed || 'Attached files.';
    const promptLength = messageText.length;
    const initialPendingAttachmentCount = pendingAttachments.length;
    const startedSelectedChatId = selectedChatId;
    const invalidPendingAttachments = pendingAttachments.filter(
      (attachment) => !isUploadableFile((attachment as PendingAttachment & { file?: unknown }).file),
    );
    if (invalidPendingAttachments.length > 0) {
      const message = 'Please re-attach this file.';
      Diagnostics.log({
        category: 'NETWORK',
        component: 'Attachments',
        action: 'ATTACHMENT_FILE_INVALID',
        reason: 'pre_send_validation',
        message: 'ATTACHMENT_FILE_INVALID',
        details: {
          selectedChatId: startedSelectedChatId,
          chatId: startedSelectedChatId,
          promptLength,
          pendingAttachmentCount: initialPendingAttachmentCount,
          invalidAttachments: invalidPendingAttachments.map(summarizePendingAttachment),
        },
      });
      setPendingAttachments((current) =>
        current.filter((attachment) => isUploadableFile((attachment as PendingAttachment & { file?: unknown }).file)),
      );
      if (attachmentInputRef.current) {
        attachmentInputRef.current.value = '';
      }
      reportTransientError(message);
      setLogs((current) => [...current, message]);
      return;
    }
    setIsSending(true);
    setLogs([]);
    clearTransientError();
    let optimisticMessageId = '';
    let uploadedAttachmentCount = 0;
    let targetChatId = selectedChatId;
    let chatRequestId = '';
    let chatRunId = '';
    let completedSuccessfully = false;

    const sendDetails = (extra: Record<string, unknown> = {}) => ({
      selectedChatId: startedSelectedChatId,
      chatId: targetChatId,
      targetChatId,
      isSending: true,
      promptLength,
      pendingAttachmentCount: initialPendingAttachmentCount,
      uploadedAttachmentCount,
      requestId: chatRequestId || undefined,
      ...extra,
    });

    Diagnostics.log({
      category: 'CHAT',
      component: 'ChatService',
      action: 'SEND_PROMPT_STARTED',
      reason: 'user_submit',
      message: 'SEND_PROMPT_STARTED',
      details: sendDetails(),
    });

    let resolvedAgentId = selectedChat?.selected_agent ?? activeAgentId;

    try {
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'ENSURE_CHAT_STARTED',
        reason: 'send_prompt',
        message: 'ENSURE_CHAT_STARTED',
        details: sendDetails(),
      });
      if (!selectedChatId) {
        // No chat exists yet: create one now, using whatever agent the
        // dropdown currently shows, so the chat actually persisted on the
        // backend always matches what the user saw selected. Without this,
        // sending with no chat_id fell back to the backend's oldest chat
        // (get_or_create_default_chat), silently ignoring the selected agent.
        const ensuredChat = await createChat();
        if (!ensuredChat) {
          throw new ChatRequestError('Could not start a new chat. Message was not sent; retry is available.');
        }
        targetChatId = ensuredChat.id;
        resolvedAgentId = ensuredChat.selected_agent;
      } else {
        targetChatId = selectedChatId;
      }
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'ENSURE_CHAT_COMPLETED',
        reason: 'send_prompt',
        message: 'ENSURE_CHAT_COMPLETED',
        details: sendDetails({ resolvedAgentId }),
      });

      const uploadedAttachments = await uploadPendingAttachments({ promptLength });
      uploadedAttachmentCount = uploadedAttachments.length;
      optimisticMessageId = createId();
      setMessages((current) => [
        ...current,
        { id: optimisticMessageId, role: 'user', content: messageText, attachments: uploadedAttachments },
      ]);

      const chatRequestController = new AbortController();
      const chatRequestTimeoutId = window.setTimeout(() => chatRequestController.abort(), chatRequestTimeoutMs);
      chatRequestId = createId();
      let response: Response;
      try {
        Diagnostics.log({
          category: 'CHAT',
          component: 'ChatService',
          action: 'CHAT_REQUEST_STARTED',
          reason: 'send_prompt',
          message: 'CHAT_REQUEST_STARTED',
          details: sendDetails({ optimisticMessageId }),
        });
        response = await fetch(`${apiBase}/api/chat`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-ADC-Request-ID': chatRequestId },
          body: JSON.stringify({
            message: messageText,
            project_id: selectedProject.id,
            workspace_id: selectedWorkspace.id,
            chat_id: targetChatId || undefined,
            // UI-only Execution Mode retirement (Discovery Option A,
            // docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
            // section 22): the interactive Auto/Best/Economy/Fast selector
            // is gone; this fixed compatibility value preserves today's
            // Provider Default behavior/ENV fallback chain unchanged on the
            // backend without deriving it from any user-editable state.
            execution_mode: 'Auto',
            attachments: uploadedAttachments,
            artifact_ids: pendingArtifactInputs.map((artifact) => artifact.id),
            // Role Execution Foundation (docs/decisions/
            // role-execution-foundation-adr.md SS3.3): always an explicit,
            // discriminated decision (state A or B) -- the composer Role
            // selector never omits this field, so a real request from
            // this UI never falls back to state C's legacy first-line
            // parsing.
            role_selection:
              roleSelectionState === 'role' && selectedRoleName
                ? { state: 'role', role: selectedRoleName }
                : { state: 'no_role' },
            ...destinationRequestFields,
          }),
          signal: chatRequestController.signal,
        });
      } catch (requestError) {
        const reason =
          requestError instanceof DOMException && requestError.name === 'AbortError'
            ? `timed out after ${Math.round(chatRequestTimeoutMs / 1000)} seconds`
            : requestError instanceof Error
              ? requestError.message
              : 'network error';
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ChatService',
          action: 'CHAT_REQUEST_FAILED',
          reason: 'network_error',
          message: 'CHAT_REQUEST_FAILED',
          details: sendDetails({ optimisticMessageId, error: reason }),
        });
        throw new ChatRequestError(`Chat request failed: ${reason}. Message was not completed; retry is available.`);
      } finally {
        window.clearTimeout(chatRequestTimeoutId);
      }

      if (!response.ok) {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ApiClient',
          action: 'CHAT_REQUEST_FAILED',
          reason: 'api_response',
          message: 'CHAT_REQUEST_FAILED',
          details: sendDetails({ optimisticMessageId, status: response.status, error: `status ${response.status}` }),
        });
        throw new ChatRequestError(`Chat request failed with status ${response.status}. Message was not completed; retry is available.`);
      }

      let data: ChatRunResponse;
      try {
        data = (await response.json()) as ChatRunResponse;
      } catch (parseError) {
        const reason = parseError instanceof Error ? parseError.message : 'invalid JSON response';
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ChatService',
          action: 'CHAT_REQUEST_FAILED',
          reason: 'parse_error',
          message: 'CHAT_REQUEST_FAILED',
          details: sendDetails({ optimisticMessageId, status: response.status, error: reason }),
        });
        throw new ChatRequestError(`Chat request returned an unusable response: ${reason}. Message was not completed; retry is available.`);
      }
      if (typeof data.run_id !== 'string' || data.run_id.trim() === '') {
        Diagnostics.log({
          category: 'NETWORK',
          component: 'ChatService',
          action: 'CHAT_REQUEST_FAILED',
          reason: 'empty_run',
          message: 'CHAT_REQUEST_FAILED',
          details: sendDetails({ optimisticMessageId, status: response.status, error: 'empty run id' }),
        });
        throw new ChatRequestError('Chat request returned no usable run id. Message was not completed; retry is available.');
      }
      chatRunId = data.run_id;
      // Non-persistent, immediate feedback only -- reflects whether the
      // selected Artifact Inputs actually reached Codex, decided
      // synchronously before this 202 response was returned (see
      // docs/decisions/artifact-inputs-foundation-phase1-codex-adr.md §6.1).
      setArtifactInputWarning(data.warnings && data.warnings.length > 0 ? data.warnings[0] : '');
      const placeholderMessageId = createId();
      const workingAgentLabel = agents.find((agent) => agent.id === resolvedAgentId)?.name ?? 'Agent';
      setMessages((current) => [
        ...current,
        { id: placeholderMessageId, role: 'assistant', content: `${workingAgentLabel} is working...`, status: 'streaming' },
      ]);
      // First-Run Guidance Foundation Phase 1 (ADR SS7): immediate,
      // optimistic feedback -- anchored to "now" since the 202 response
      // carries no created_at. waitForChatRun()'s first poll tick corrects
      // anchorTimestampMs/status from the authoritative server record
      // within one poll interval; this is never the value a completed run
      // is judged by.
      setActiveChatRun({
        runId: chatRunId,
        agentLabel: workingAgentLabel,
        status: data.status === 'running' ? 'running' : 'queued',
        anchorTimestampMs: Date.now(),
      });
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'CHAT_RUN_CREATED',
        reason: 'api_response',
        message: 'CHAT_RUN_CREATED',
        details: sendDetails({ optimisticMessageId, placeholderMessageId, status: response.status, runId: chatRunId }),
      });

      const completedRun = await waitForChatRun(
        chatRunId,
        sendDetails({ optimisticMessageId, placeholderMessageId }),
        workingAgentLabel,
        // Implementation Review blocker 2: the exact Chat/Project/Workspace
        // this run belongs to, plus the active-UI scope generation captured
        // NOW (after any createChat() this send performed, so a freshly
        // created Chat's first run is not self-invalidated). waitForChatRun()
        // refuses to write into a different Chat's UI if either the
        // generation is bumped (navigation started) or the settled scope no
        // longer matches.
        {
          chatId: targetChatId,
          projectId: selectedProject.id,
          workspaceId: selectedWorkspace.id,
          generation: uiScopeGenerationRef.current,
        },
      );
      composition?.managedMachine?.commitRunIndicator(completedRun, {
        projectId: selectedProject?.id ?? '', workspaceId: selectedWorkspace?.id ?? '', chatId: completedRun.chat_id,
      });
      await loadChatMessages(completedRun.chat_id, { showLoadingState: false, hydrateDurableDecisions: false });
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'CHAT_REQUEST_COMPLETED',
        reason: 'poll_completed',
        message: 'CHAT_REQUEST_COMPLETED',
        details: sendDetails({
          optimisticMessageId,
          placeholderMessageId,
          status: response.status,
          runId: completedRun.run_id,
          assistantMessageId: completedRun.assistant_message_id,
        }),
      });
      setPrompt('');
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'CHAT_RESPONSE_RECEIVED',
        reason: 'api_response',
        message: 'Chat response received',
        details: { selectedChatId },
      });
      if (uploadedAttachments.length > 0) {
        Diagnostics.log({
          category: 'CHAT',
          component: 'Attachments',
          action: 'MESSAGE_SENT_WITH_ATTACHMENTS',
          reason: 'api_response',
          message: 'MESSAGE_SENT_WITH_ATTACHMENTS',
          details: { count: uploadedAttachments.length, selectedChatId },
        });
      }
      completedSuccessfully = true;
      if (targetChatId) {
        setNewChatDraftIds((current) => {
          if (!current.has(targetChatId)) return current;
          const next = new Set(current);
          next.delete(targetChatId);
          return next;
        });
      }
      setPendingAttachments([]);
      setPendingArtifactInputs([]);
      if (attachmentInputRef.current) {
        attachmentInputRef.current.value = '';
      }
      void loadChats(selectedProject.id, selectedWorkspace.id);
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Request failed.';
      if (!chatRequestId && !(error instanceof AttachmentUploadError)) {
        Diagnostics.log({
          category: 'ERROR',
          component: 'ChatService',
          action: 'CHAT_REQUEST_FAILED',
          reason: 'pre_request_error',
          message: 'CHAT_REQUEST_FAILED',
          details: sendDetails({ optimisticMessageId, error: message }),
        });
      }
      if (chatRunId) {
        await loadChatMessages(targetChatId, { showLoadingState: false, hydrateDurableDecisions: false });
        setPrompt('');
      } else if (optimisticMessageId) {
        setMessages((current) => current.filter((item) => item.id !== optimisticMessageId));
      }
      if (error instanceof ChatRequestError && error.isCancelled) {
        // Chat Run Cancellation Foundation Phase 1: a user-initiated Stop
        // is not a failure -- must never look like one (status: 'error')
        // or like an ordinary AI reply. Distinct message-cancelled bubble
        // styling; see the transient error report below, still set for this case too.
        setMessages((current) => [...current, { id: createId(), role: 'assistant', content: message, status: 'cancelled' }]);
      } else if (error instanceof ChatRequestError && error.isTimeout) {
        // Chat Execution Timeout Policy: never show this as if it were a
        // normal assistant reply -- reuses the same status: 'error'
        // bubble styling as the ordinary-executor-failure branch just
        // below (see the transient error report below, still set for this case too).
        setMessages((current) => [...current, { id: createId(), role: 'assistant', content: message, status: 'error' }]);
      } else if (error instanceof ChatRequestError && error.isExecutorFailure) {
        // Chat Run Executor Failure Lifecycle Consistency Foundation
        // Phase 1 (independent-review correction): applies only to Path A
        // (result.error) and Path B (a directly-raised executor
        // exception), identified structurally through
        // ChatRunStatus.failure_reason === 'executor_error' -- never to
        // UnsupportedChatAgentError, other outer backend exceptions,
        // timeout, or cancellation, each already excluded by this
        // branch's own condition or handled by the branches above. This
        // failure class previously received no transcript entry at all
        // here, only the transient composer-area error banner
        // (the transient error report below), cleared on the user's very next
        // keystroke.
        //
        // `message` is the sole user-visible source, always: it is the
        // backend's already friendly, provider-aware presentation text
        // (run.error, curated by _format_executor_failure_reply() --
        // friendly-worded for rate-limit/quota, request-id included where
        // the backend already puts it there), or, when the backend sent
        // no error string at all, waitForChatRun()'s own existing safe
        // generic fallback ("Chat run failed. Retry is available."). A
        // later independent review found that also appending
        // run.executor_error (raw stderr/stdout/provider-internal text,
        // never guaranteed presentation-safe) as a "Detail:" line could
        // leak stack traces, filesystem paths, or CLI internals, and
        // could defeat the friendly rate-limit rewrite by putting the raw
        // text back next to it. executor_error is therefore never
        // transported to, or rendered by, the frontend in this phase (see
        // ChatRunStatus above) -- `message` alone is used, unmodified.
        //
        // This is a session-local synthesized message only: it is never
        // sent to the backend and never persisted as a chat message,
        // preserving the invariant that failed Chat Runs create no
        // assistant message server-side. It does not survive a full page
        // reload (ADR section 11) -- durable historical failure detail
        // remains out of scope for this phase.
        const warningLine = error.changedAfterFailure
          ? '\n\nThe workspace may have been changed before this run failed. Please review the working tree manually.'
          : '';
        const failureContent = `${message}${warningLine}`;
        setMessages((current) => [
          ...current,
          { id: createId(), role: 'assistant', content: failureContent, status: 'error' },
        ]);
      } else if (!(error instanceof AttachmentUploadError) && !(error instanceof ChatRequestError)) {
        setMessages((current) => [
          ...current,
          { id: createId(), role: 'assistant', content: `Backend request failed: ${message}`, status: 'error' },
        ]);
      }
      const transient = transientErrorForSendFailure(
        message,
        error instanceof ChatRequestError && error.isTerminalRunFailure,
        targetChatId,
      );
      if (transient) setTransientError(transient);
      setLogs((current) => [...current, message]);
    } finally {
      setIsSending(false);
      // First-Run Guidance Foundation Phase 1 (ADR SS7): the single,
      // unconditional clearing point for the transient live-status
      // decoration -- runs on every exit path (completed, failed, timeout,
      // cancelled, thrown error) so no stale queued/running UI can survive
      // this call. isCancellingChatRun is reset alongside it for the same
      // reason.
      setActiveChatRun(undefined);
      setIsCancellingChatRun(false);
      // PEO Enforcement Foundation ADR Amendment 1 (SS5.26a): this send's
      // live observer (waitForChatRun) is done and already did the final
      // durable hydration, so it no longer owns the paused-approval banner
      // or the reconstructed-Run observer. If a reconstructed approval
      // pause genuinely still applies it is re-derived from durable Pending
      // Operations + exact Chat Run state by resolveWaitingApprovalForChat()
      // (which the [selectedChatId, ..., isSending] effect re-runs on
      // isSending flipping to false); a stale banner/observer must never
      // outlive the send that set it.
      setPausedApprovalRun(undefined);
      setReloadRunObserver(undefined);
      setWaitingApprovalResolve({ phase: 'idle' });
      Diagnostics.log({
        category: 'CHAT',
        component: 'ChatService',
        action: 'SEND_PROMPT_FINISHED',
        reason: 'finally',
        message: 'SEND_PROMPT_FINISHED',
        details: {
          ...sendDetails({ isSending: false }),
          promptStillAvailable: !completedSuccessfully,
          pendingAttachmentsStillAvailable: !completedSuccessfully && initialPendingAttachmentCount > 0,
        },
      });
    }
  }

  // Workspace Overview and Work Result Projection Foundation (docs/decisions/
  // workspace-overview-work-result-projection-foundation-adr.md): the view
  // model this overlay renders, assembled only from state already fetched
  // above -- no additional request happens here. artifactCountByRunId is an
  // exact-match join against ArtifactMetadata.produced_by.run_id (never a
  // guess); attentionWorkResults is a plain client-side filter of the same
  // work results already built for "Recent Work Results", per the ADR's
  // "attention required is a synthesis, not a new source" decision.
  const workspaceOverviewArtifactCountByRunId = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const artifact of workspaceArtifacts?.artifacts ?? []) {
      const runId = artifact.produced_by.run_id;
      if (!runId) continue;
      counts[runId] = (counts[runId] ?? 0) + 1;
    }
    return counts;
  }, [workspaceArtifacts]);

  // Review fix (Workspace Overview Phase 1): seed every session_id that
  // actually had a decisions fetch attempted (workspaceOverviewDecisionsFetchedSessionIds)
  // with 0 before counting real decisions, so a session whose fetch
  // succeeded with an empty [] ends up with a known count of 0 -- never
  // indistinguishable from a session outside workspaceOverviewDecisionsSessionLimit
  // that was never fetched at all (buildAgentInteractionWorkResult's `in`
  // check below then correctly reads decisionCount=null only for the
  // latter).
  const workspaceOverviewDecisionCountBySession = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const sessionId of workspaceOverviewDecisionsFetchedSessionIds) {
      counts[sessionId] = 0;
    }
    for (const decisionRecord of workspaceOverviewDecisions) {
      counts[decisionRecord.session_id] = (counts[decisionRecord.session_id] ?? 0) + 1;
    }
    return counts;
  }, [workspaceOverviewDecisions, workspaceOverviewDecisionsFetchedSessionIds]);

  const workspaceOverviewWorkResults = useMemo(() => {
    const chatRunResults = workspaceOverviewChatRuns.map((record) =>
      buildChatRunWorkResult(record, workspaceOverviewArtifactCountByRunId[record.run_id] ?? 0),
    );
    const agentInteractionResults = workspaceOverviewAgentInteractionSessions.map((record) =>
      buildAgentInteractionWorkResult(
        record,
        record.session_id in workspaceOverviewDecisionCountBySession
          ? workspaceOverviewDecisionCountBySession[record.session_id]
          : null,
      ),
    );
    const terminalResults = (workspaceOverviewTimeline?.entries ?? [])
      .map((entry) => buildTerminalWorkResult(entry))
      .filter((result): result is WorkResultSummary => result !== null);
    return [...chatRunResults, ...agentInteractionResults, ...terminalResults]
      .sort((a, b) => b.occurredAt.localeCompare(a.occurredAt))
      .slice(0, workspaceOverviewRecentWorkResultsLimit);
  }, [
    workspaceOverviewChatRuns,
    workspaceOverviewAgentInteractionSessions,
    workspaceOverviewTimeline,
    workspaceOverviewArtifactCountByRunId,
    workspaceOverviewDecisionCountBySession,
  ]);

  // Project Intelligence Phase 2 -- Outcome Consumption SS6: strict
  // OR-extension of the Phase 1 predicate -- every record the original
  // `status !== 'ok'` check already selected is still selected; a Chat Run
  // with a structured clarification_required/confirmation_required/blocked
  // Outcome now also qualifies, independent of `status`. `outcome` is
  // undefined/null for every Agent Interaction and Terminal Work Result and
  // for every non-Codex/pre-Phase-1 Chat Run, so isOutcomeAttention() is a
  // no-op for all of those -- this predicate produces an identical result
  // to Phase 1's for every record without a non-null Outcome.
  const workspaceOverviewAttentionItems = useMemo(
    () => workspaceOverviewWorkResults.filter((result) => result.status !== 'ok' || isOutcomeAttention(result)),
    [workspaceOverviewWorkResults],
  );

  // Workspace Overview Temporal Views (Current tab): the same already-loaded
  // workspaceOverviewChatRuns records used to build "Recent Work Results" via
  // buildChatRunWorkResult, filtered client-side for the two live statuses --
  // no new fetch, no new endpoint, no change to the Work Result builders.
  const workspaceOverviewRunningChatRuns = useMemo(
    // PEO Enforcement Foundation SS7: a `waiting_for_human_approval` run is
    // an active, non-terminal execution and belongs in the live list.
    () =>
      workspaceOverviewChatRuns.filter(
        (run) =>
          run.status === 'running' || run.status === 'queued' || run.status === 'waiting_for_human_approval',
      ),
    [workspaceOverviewChatRuns],
  );

  const workspaceOverviewRecentArtifacts = (workspaceArtifacts?.artifacts ?? []).slice(
    0,
    snapshotRecentArtifactLimit,
  );

  return (
    <div className={appShellClassName}>
      <aside className="left-panel">
        <div className="brand">
          <div className="brand-mark">CC</div>
          <div>
            <h1>CraftCore</h1>
            <p>AI Project Workspace</p>
          </div>
        </div>

        <nav className="main-nav" aria-label="Main navigation">
          <button
            type="button"
            className={isAgentsOpen ? 'nav-item selected' : 'nav-item'}
            onClick={() => setIsAgentsOpen((current) => !current)}
          >
            Agents
          </button>
          <button
            type="button"
            className={isDebugMode ? 'nav-item selected' : 'nav-item'}
            onClick={() => setIsDebugMode((current) => !current)}
          >
            Diagnostics <span>Debug Mode {isDebugMode ? 'ON' : 'OFF'}</span>
          </button>
          <button
            type="button"
            className={isSettingsOpen ? 'nav-item selected' : 'nav-item'}
            onClick={openSettings}
          >
            Settings
          </button>
        </nav>

        <div className="sidebar-controls">
          <div className="sidebar-section agent-selector">
            <div className="sidebar-section-header">
              <div className="section-title">Agent</div>
              {isAgentSelectionLocked && <span>Fixed</span>}
            </div>
            {isAgentsLoading ? (
              // First-Run Guidance Foundation Phase 1 (ADR SS6): must never
              // show "No configured agents" during the initial fetch --
              // that claim is only true once loading has definitively
              // finished with zero ready agents (the branch below).
              <div className="agent-empty">
                <span>Loading agents…</span>
              </div>
            ) : readyAgents.length === 0 ? (
              <div className="agent-empty">
                <span>No configured agents</span>
                <button type="button" onClick={() => setIsAgentsOpen(true)}>
                  Open Agents
                </button>
              </div>
            ) : (
              <select
                value={activeAgentId}
                disabled={isAgentSelectionLocked}
                onChange={(event) => selectNextChatAgent(event.target.value)}
              >
                {activeAgentId === '' && <option value="">Select agent...</option>}
                {readyAgents.map((agent) => (
                  <option key={agent.id} value={agent.id}>
                    {formatAgentOptionLabel(agent)}
                  </option>
                ))}
                {selectedChat && activeAgent && !readyAgents.some((agent) => agent.id === activeAgent.id) && (
                  <option value={activeAgent.id}>{formatAgentOptionLabel(activeAgent)}</option>
                )}
              </select>
            )}
            {/* Managed Chat Agent Model + Reasoning Selection ADR section
                14, section 28: the real Model/Reasoning selectors, sourced
                from the backend-owned Model Catalog -- the legacy Execution
                Mode values (Auto/Best/Economy/Fast) are never presented as
                model identities. Only shown for the four providers this ADR
                implements explicit selection for. */}
            {MODEL_SELECTION_SUPPORTED_AGENT_IDS.has(activeAgentId) && (
              <>
                <div className="sidebar-section-header">
                  <div className="section-title">Model</div>
                  <button
                    type="button"
                    onClick={() => void refreshModelCatalog(activeAgentId)}
                    disabled={isRefreshingModelCatalog || isModelCatalogLoading}
                  >
                    {isRefreshingModelCatalog ? 'Refreshing…' : 'Refresh Models'}
                  </button>
                </div>
                <select
                  value={activeSelectedModel}
                  disabled={isChatModelMutationLocked || isModelCatalogLoading}
                  onChange={(event) => void handleModelSelectionChange(event.target.value)}
                >
                  <option value="">Provider Default</option>
                  {activeModelCatalog?.models.map((entry) => (
                    <option key={entry.model_id} value={entry.model_id} disabled={entry.availability_status === 'unavailable'}>
                      {entry.display_name}
                      {entry.availability_status === 'unavailable' ? ' (unavailable)' : ''}
                      {entry.availability_status === 'deprecated' ? ' (deprecated)' : ''}
                      {entry.availability_status === 'unknown' ? ' (unverified)' : ''}
                      {entry.last_known_good ? ' (last known good)' : ''}
                    </option>
                  ))}
                  {activeSelectedModel && !activeModelCatalog?.models.some((entry) => entry.model_id === activeSelectedModel) && (
                    <option value={activeSelectedModel}>{activeSelectedModel}</option>
                  )}
                </select>
                {activeModelCatalogEntry && activeModelCatalogEntry.supported_reasoning_effort_values.length > 0 && (
                  <select
                    value={activeSelectedReasoningEffort}
                    disabled={isChatModelMutationLocked}
                    onChange={(event) => void handleReasoningEffortChange(event.target.value)}
                  >
                    <option value="">
                      Model default{activeModelCatalogEntry.default_reasoning_effort ? ` (${activeModelCatalogEntry.default_reasoning_effort})` : ''}
                    </option>
                    {activeModelCatalogEntry.supported_reasoning_effort_values.map((effort) => (
                      <option key={effort} value={effort}>
                        {effort}
                      </option>
                    ))}
                  </select>
                )}
                {modelSelectionError && <div className="agent-note model-selection-error">{modelSelectionError}</div>}
                {activeModelCatalog?.last_refresh_error && !modelSelectionError && (
                  <div className="agent-note model-selection-error">{activeModelCatalog.last_refresh_error}</div>
                )}
                <div className="agent-note">
                  {isChatModelMutationLocked
                    ? 'Cannot change model/reasoning while a Run is active.'
                    : 'Model/Reasoning affect the next Run only.'}
                </div>
              </>
            )}
            <div className="agent-note">
              {isAgentSelectionLocked ? 'Agent stays fixed for this chat.' : 'Agent locks after the first message.'}
            </div>
            {selectedChat && !isSelectedChatDraft && (
              <>
                <button
                  type="button"
                  onClick={() => void resetChatContext()}
                  disabled={isChatModelMutationLocked || resettingContextChatId !== null}
                >
                  {resettingContextChatId === selectedChat.id ? 'Resetting…' : 'Reset Context'}
                </button>
                {contextResetError && <div className="agent-note model-selection-error">{contextResetError}</div>}
                <div className="agent-note">
                  {isChatModelMutationLocked
                    ? 'Cannot reset context while a Run is active.'
                    : 'Next Run starts a new native session; history stays.'}
                </div>
              </>
            )}
          </div>
          {isDebugMode && (
            <div className="debug-logs-nav-row">
              <button type="button" className="nav-item" onClick={() => setIsDebugPanelOpen(true)}>
                Debug Logs <span>{debugLogs.length}</span>
              </button>
              <button type="button" className="debug-clear-button" onClick={() => Diagnostics.clear()} disabled={debugLogs.length === 0}>
                Clear
              </button>
            </div>
          )}
          {isDebugMode && (
            <div className="debug-logs-nav-row">
              <button type="button" className="nav-item" onClick={() => setIsDiagnosticsTimelineOpen(true)}>
                Events Timeline <span>{diagnosticsTimelineEvents.length}</span>
              </button>
            </div>
          )}
        </div>

        <div className="chat-list">
          <div className="chat-list-header">
            <div className="section-title">Chats</div>
            <button type="button" onClick={startNewChat}>
              + New chat
            </button>
          </div>
          <input
            className="chat-search-input"
            value={chatSearchQuery}
            onChange={(event) => setChatSearchQuery(event.target.value)}
            placeholder="Search chats"
            type="search"
          />
          {chats.length === 0 ? (
            <div className="sidebar-empty">No saved chats.</div>
          ) : filteredChats.length === 0 ? (
            <div className="sidebar-empty">No matching chats.</div>
          ) : (
            filteredChats.map((chat) => (
              <div
                key={chat.id}
                className={chat.id === selectedChatId ? 'chat-item selected' : 'chat-item'}
              >
                {editingChatId === chat.id ? (
                  <input
                    autoFocus
                    className="chat-title-input"
                    value={editingChatTitle}
                    onBlur={() => void saveEditingChat()}
                    onChange={(event) => setEditingChatTitle(event.target.value)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter') {
                        event.currentTarget.blur();
                      }
                      if (event.key === 'Escape') {
                        event.preventDefault();
                        cancelEditingChat();
                      }
                    }}
                  />
                ) : (
                  <>
                    <button className="chat-select-button" onClick={() => void selectChat(chat)} type="button">
                      <span onDoubleClick={() => startEditingChat(chat)}>{chat.title}</span>
                      <small>{new Date(chat.updated_at).toLocaleString()}</small>
                    </button>
                    <div className="chat-menu-wrap">
                      <button
                        type="button"
                        className="chat-menu-button"
                        aria-label={`Chat actions for ${chat.title}`}
                        onClick={(event) => {
                          event.stopPropagation();
                          setOpenChatMenuId((current) => (current === chat.id ? '' : chat.id));
                        }}
                      >
                        ...
                      </button>
                      {openChatMenuId === chat.id && (
                        <div className="chat-menu">
                          <button type="button" onClick={() => startEditingChat(chat)}>
                            Rename
                          </button>
                          <button type="button" onClick={() => requestDeleteChat(chat)}>
                            Delete
                          </button>
                        </div>
                      )}
                    </div>
                  </>
                )}
              </div>
            ))
          )}
        </div>
        <footer className="sidebar-footer">
          <div className="user-avatar">U</div>
          <div>
            <strong>Console User</strong>
            <span>{selectedWorkspace ? selectedWorkspace.name : 'No workspace selected'}</span>
          </div>
        </footer>
      </aside>

      <main className="center-panel">
        <div className="chat-toolbar">
          <button
            type="button"
            className="workspace-overview-button"
            disabled={!selectedProject || !selectedWorkspace}
            title="Open Workspace Overview -- where this project stands right now."
            onClick={() => {
              setIsWorkspaceOverviewOpen(true);
              void loadWorkspaceOverview();
            }}
          >
            Workspace Overview
          </button>
          {activeWorkspaceView === 'runtime' && (
            <span className="workspace-toolbar-label">
              {consoleMode === 'independent' ? composition?.independentConsoleTitle : activeAgent ? `Console · ${activeAgent.name}` : 'Console'}
            </span>
          )}
          {activeWorkspaceView === 'runtime' && managedMachine?.renderConsoleModeSelector(() => xtermRef.current?.blur())}
          {activeWorkspaceView === 'chat' && selectedProject && selectedWorkspace && selectedChatId && !isSelectedChatDraft && (
            <button
              type="button"
              className="chat-console-button"
              aria-label="Open Chat Console"
              title="Open the native console of this Chat's agent (read-only; closing it does not affect the Run)."
              onClick={() => setIsChatConsoleOpen(true)}
            >
              Console
            </button>
          )}
          <button
            type="button"
            aria-label={
              activeWorkspaceView === 'runtime'
                ? isWorkspaceFullscreen
                  ? 'Collapse'
                  : 'Expand'
                : isWorkspaceFullscreen
                  ? 'Exit focus'
                  : 'Focus chat'
            }
            onClick={() => setWorkspaceFullscreen(!isWorkspaceFullscreen)}
          >
            {activeWorkspaceView === 'runtime'
              ? isWorkspaceFullscreen
                ? 'Collapse'
                : 'Expand'
              : isWorkspaceFullscreen
                ? 'Exit focus'
                : '⛶ Full screen'}
          </button>
        </div>

        <div className="workspace-content">
          <div
            className={activeWorkspaceView === 'chat' ? 'workspace-surface' : 'workspace-surface workspace-surface-hidden'}
          >
            <div className="conversation" ref={scrollRef} tabIndex={0}>
              {/* Durable Decision Hydration Phase 1 (ADR SS12, SS23): one
                  shared, per-Chat warning banner -- never duplicated per
                  card. Shown only once real durable decision state is
                  known to be unavailable for the currently visible
                  transcript; Retry re-attempts only the hydration fetch,
                  never a full chat reload, a decision POST, or a
                  mutation. */}
              {chatDecisionHydrationStatus.kind === 'failed' && messages.length > 0 && (
                <div className="proposal-card workspace-update-proposal-hydration-warning" role="alert">
                  <p>
                    Could not confirm previous decisions for this Chat.
                    {chatDecisionHydrationStatus.reason === 'overflow'
                      ? ' This Chat has an unusually large decision history.'
                      : ''}
                    {' '}Proposal actions stay disabled until this is retried.
                  </p>
                  <div className="action-buttons">
                    <button type="button" className="secondary-action" onClick={() => void retryChatDecisionHydration()}>
                      Retry
                    </button>
                  </div>
                </div>
              )}
              {isLoadingMessages ? (
                <div className="empty-chat-state">
                  <div className="hero-mark">✦</div>
                  <h2>How can I help?</h2>
                  <p>Loading this chat.</p>
                </div>
              ) : messages.length === 0 ? (
                <div className="empty-chat-state">
                  <div className="hero-mark">✦</div>
                  <h2>How can I help?</h2>
                  <p>Describe a task or ask a project question</p>
                  {/* First-Run Guidance Foundation Phase 1 (ADR SS6): the
                      same chatComposerGuidance already shown in
                      composer-guard, repeated here because this is the
                      single largest, most-attention-getting surface on a
                      brand-new chat's first load. Not a second guidance
                      mechanism -- one precedence decision, two render
                      locations. */}
                  {chatComposerGuidance && <p className="empty-chat-guidance">{chatComposerGuidance.message}</p>}
                </div>
              ) : (
                messages.map((message) => (
                  <article
                    key={message.id}
                    className={`message ${message.role}${message.status === 'error' ? ' message-error' : message.status === 'cancelled' ? ' message-cancelled' : ''}`}
                  >
                      <div className="avatar">{message.role === 'user' ? 'You' : message.role === 'assistant' ? 'AI' : 'Info'}</div>
                      <div className="bubble">
                        {(() => {
                          const plan = parsePlanDetails(message);
                          const proposal = parseWorkspaceUpdateProposal(message);
                          const isActionable = actionableMessage?.id === message.id;

                          if (plan) {
                            return (
                              <PlanSummaryCard
                                plan={plan}
                                message={message}
                                isActionable={isActionable}
                                onAction={handleActionPanelAction}
                              />
                            );
                          }

                          if (proposal?.proposalType === 'lifecycle_field_update') {
                            const visibleContent = removeWorkspaceUpdateProposalBlock(message.content);
                            return (
                              <>
                                {visibleContent && <pre>{visibleContent}</pre>}
                                <WorkspaceUpdateProposalCard
                                  proposal={proposal}
                                  message={message}
                                  isActionable={isActionable}
                                  currentArchitectureNotes={selectedProject?.lifecycle.architecture_notes ?? ''}
                                  status={lifecycleProposalStatus[message.id]}
                                  errorMessage={lifecycleProposalError[message.id]}
                                  conflictingDecision={lifecycleProposalConflict[message.id]}
                                  onAction={handleActionPanelAction}
                                  onRetryApply={() => retryApplyLifecycleProposal(message)}
                                  durableDecisionsReady={durableDecisionsReady}
                                  durableDecisionsBadge={durableDecisionsBadge}
                                />
                              </>
                            );
                          }

                          if (proposal?.proposalType === 'artifact_milestone_link') {
                            const visibleContent = removeWorkspaceUpdateProposalBlock(message.content);
                            return (
                              <>
                                {visibleContent && <pre>{visibleContent}</pre>}
                                <ArtifactMilestoneLinkProposalCard
                                  proposal={proposal}
                                  message={message}
                                  isActionable={isActionable}
                                  selectedProject={selectedProject}
                                  artifactMilestoneLinks={artifactMilestoneLinks}
                                  isArtifactMilestoneLinksLoading={isArtifactMilestoneLinksLoading}
                                  artifactMilestoneLinksError={artifactMilestoneLinksError}
                                  status={artifactMilestoneProposalStatus[message.id]}
                                  errorMessage={artifactMilestoneProposalError[message.id]}
                                  conflictingDecision={artifactMilestoneProposalConflict[message.id]}
                                  selectedArtifactId={artifactMilestoneLinkSelection[message.id]}
                                  onSelectArtifact={(artifactId) =>
                                    setArtifactMilestoneLinkSelection((current) => ({
                                      ...current,
                                      [message.id]: artifactId,
                                    }))
                                  }
                                  onApprove={() => handleActionPanelAction('approve', message)}
                                  onReject={() => handleActionPanelAction('cancel', message)}
                                  onRetryApply={() => retryApplyArtifactMilestoneLinkProposal(message)}
                                  durableDecisionsReady={durableDecisionsReady}
                                  durableDecisionsBadge={durableDecisionsBadge}
                                />
                              </>
                            );
                          }

                          if (proposal?.proposalType === 'milestone_status_update') {
                            const visibleContent = removeWorkspaceUpdateProposalBlock(message.content);
                            return (
                              <>
                                {visibleContent && <pre>{visibleContent}</pre>}
                                <MilestoneStatusUpdateProposalCard
                                  proposal={proposal}
                                  message={message}
                                  isActionable={isActionable}
                                  selectedProject={selectedProject}
                                  status={milestoneStatusUpdateProposalStatus[message.id]}
                                  errorMessage={milestoneStatusUpdateProposalError[message.id]}
                                  conflictingDecision={milestoneStatusUpdateProposalConflict[message.id]}
                                  onApprove={() => handleActionPanelAction('approve', message)}
                                  onReject={() => handleActionPanelAction('cancel', message)}
                                  onRetryApply={() => retryApplyMilestoneStatusUpdateProposal(message)}
                                  durableDecisionsReady={durableDecisionsReady}
                                  durableDecisionsBadge={durableDecisionsBadge}
                                />
                              </>
                            );
                          }

                          // First-Run Guidance Foundation Phase 1 (ADR SS7):
                          // only the one streaming placeholder message
                          // rendered while activeChatRun is set shows the
                          // live status decoration -- a render-only view of
                          // component state, never written into
                          // message.content. Any other streaming message
                          // (e.g. one left over after activeChatRun has
                          // already cleared) falls back to the existing
                          // static text unchanged.
                          const showLiveChatRunStatus = message.status === 'streaming' && Boolean(activeChatRun);

                          return (
                            <>
                              {showLiveChatRunStatus && activeChatRun ? (
                                <div className="chat-run-status" role="status">
                                  <span className="chat-run-status-agent">{activeChatRun.agentLabel}</span>
                                  <span
                                    className={`chat-run-status-state chat-run-status-state-${activeChatRun.status}`}
                                  >
                                    {activeChatRun.status === 'queued'
                                      ? 'Queued'
                                      : activeChatRun.status === 'waiting_for_human_approval'
                                        ? 'Waiting for approval'
                                        : 'Running'}
                                  </span>
                                  <span className="chat-run-status-elapsed">
                                    {formatElapsedDuration(elapsedClockMs - activeChatRun.anchorTimestampMs)}
                                  </span>
                                  <button
                                    type="button"
                                    className="chat-run-stop-button"
                                    onClick={stopChatRun}
                                    disabled={isCancellingChatRun}
                                    title="Stop this Chat Run."
                                  >
                                    {isCancellingChatRun ? 'Stopping…' : 'Stop'}
                                  </button>
                                </div>
                              ) : (
                                <pre>{message.content || (message.status === 'streaming' ? 'Waiting for Codex...' : '')}</pre>
                              )}
                              {message.attachments && message.attachments.length > 0 && (
                                <div className="message-attachments">
                                  {message.attachments.map((attachment) => (
                                    <span key={attachment.id}>
                                      {attachment.original_filename} · {formatFileSize(attachment.size)}
                                    </span>
                                  ))}
                                </div>
                              )}
                              {message.artifacts && message.artifacts.length > 0 && (
                                <div className="message-artifacts">
                                  {message.artifacts.map((artifact) => (
                                    <div key={artifact.id} className="artifact-card">
                                      {artifact.mime_type.startsWith('image/') && (
                                        <img
                                          className="artifact-card-thumbnail"
                                          src={artifactUrl(artifact, 'open')}
                                          alt={artifact.filename}
                                        />
                                      )}
                                      <div className="artifact-card-info">
                                        <span className="artifact-card-filename">{artifact.filename}</span>
                                        <span className="artifact-card-meta">
                                          {artifact.mime_type} · {formatFileSize(artifact.size)}
                                        </span>
                                      </div>
                                      <div className="artifact-card-actions">
                                        <button type="button" onClick={() => openArtifact(artifact)}>
                                          Open
                                        </button>
                                        <button type="button" onClick={() => downloadArtifact(artifact)}>
                                          Download
                                        </button>
                                        <button
                                          type="button"
                                          onClick={() => void saveArtifactToMemory(artifact)}
                                          disabled={
                                            savingArtifactId === artifact.id ||
                                            savedArtifactIds.has(artifact.id) ||
                                            filenameConflict?.artifact.id === artifact.id
                                          }
                                        >
                                          {savedArtifactIds.has(artifact.id)
                                            ? 'Saved'
                                            : savingArtifactId === artifact.id
                                              ? 'Saving…'
                                              : 'Save to Memory'}
                                        </button>
                                        {(activeAgentId === 'codex' ||
                                          activeAgentId === 'claude_code' ||
                                          activeAgentId === 'mimo-code' ||
                                          activeAgentId === 'gemini_cli' ||
                                          activeAgentId === 'qwen_code') && (
                                          <button
                                            type="button"
                                            onClick={() => addPendingArtifactInput(artifact)}
                                            disabled={
                                              pendingArtifactInputs.some((item) => item.id === artifact.id) ||
                                              pendingArtifactInputs.length >= MAX_PENDING_ARTIFACT_INPUTS
                                            }
                                          >
                                            {pendingArtifactInputs.some((item) => item.id === artifact.id)
                                              ? 'Added'
                                              : 'Use in next prompt'}
                                          </button>
                                        )}
                                      </div>
                                    </div>
                                  ))}
                                </div>
                              )}
                              {message.tool_invocations && message.tool_invocations.length > 0 && (
                                <div className="message-tool-invocations">
                                  {message.tool_invocations.map((invocation) => (
                                    <span
                                      key={invocation.index}
                                      className={
                                        invocation.status === 'executed' && invocation.result_not_fed_back
                                          ? 'tool-invocation-chip tool-invocation-chip-not-fed-back'
                                          : 'tool-invocation-chip'
                                      }
                                      title={
                                        invocation.status === 'executed' && invocation.result_not_fed_back
                                          ? (invocation.detail ??
                                            'Result shown but not fed back to the agent: this provider does not yet support in-run tool-result continuation.')
                                          : undefined
                                      }
                                    >
                                      {invocation.tool_id} / {invocation.action}
                                      {' · '}
                                      {invocation.status === 'executed' && invocation.result
                                        ? invocation.result.status
                                        : invocation.status === 'pending_approval'
                                          ? 'awaiting approval — see Pending Operations'
                                          : invocation.status === 'rejected'
                                            ? (invocation.detail ?? 'rejected')
                                            : 'not reached'}
                                      {/* Agent Tool Continuation Lifecycle ADR SS5.15.1 item 3b: an
                                          executed result-bearing tool whose result was NOT fed back to
                                          the agent (temporary asymmetry for providers the ADR permits it
                                          for) MUST be shown as distinct from a normal executed result. */}
                                      {invocation.status === 'executed' && invocation.result_not_fed_back && (
                                        <span className="tool-invocation-not-fed-back-note">
                                          {' · '}result shown, not fed back to the agent
                                        </span>
                                      )}
                                    </span>
                                  ))}
                                </div>
                              )}
                              {isActionable && <ActionPanel message={message} onAction={handleActionPanelAction} />}
                            </>
                          );
                        })()}
                      </div>
                    </article>
                ))
              )}
              {/* PEO Enforcement Foundation ADR Amendment 1 (docs/decisions/
                  peo-enforcement-foundation-adr.md SS5.26a requirements 3,
                  4): a persistent, non-ephemeral paused-for-decision
                  indication in the active main Chat -- distinct from the
                  transient streaming placeholder and from a completed /
                  failed run -- with an obvious path to the canonical
                  Pending Operations / PEO approval surface. Driven by
                  pausedApprovalRun, which is derived only from durable state
                  (live via waitForChatRun, or re-derived on reload from the
                  durable Pending Operations model correlated to the exact
                  Chat Run). The proposed-plan explanation itself is the
                  durable boundary assistant message rendered above; this
                  banner never duplicates it. */}
              {pausedApprovalRun && pausedApprovalRun.chatId === selectedChatId && !isLoadingMessages && (
                <div className="chat-approval-pause" role="status">
                  <div className="chat-approval-pause-text">
                    <strong>Execution paused — awaiting your decision</strong>
                    <span>
                      The agent proposed an operation that needs your approval before this Chat Run can
                      continue. Review the proposed plan above, then open Pending Operations to Approve or
                      Reject. Execution resumes in this same Chat once you decide.
                    </span>
                  </div>
                  <div className="chat-approval-pause-actions">
                    <button
                      type="button"
                      className="chat-approval-pause-open"
                      onClick={openPendingOperationsOverlay}
                    >
                      Open Pending Operations
                    </button>
                    {activeChatRun?.status === 'waiting_for_human_approval' && (
                      <button
                        type="button"
                        className="chat-run-stop-button"
                        onClick={stopChatRun}
                        disabled={isCancellingChatRun}
                        title="Stop this Chat Run."
                      >
                        {isCancellingChatRun ? 'Stopping…' : 'Stop'}
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>
          </div>

          <div
            className={activeWorkspaceView === 'runtime' ? 'workspace-surface' : 'workspace-surface workspace-surface-hidden'}
          >
            <div
              className={consoleMode === 'independent' ? 'terminal-preview console-mode-hidden' : 'terminal-preview'}
              aria-label={activeAgent ? `${activeAgent.name} Console` : 'Console'}
            >
              <div className="terminal-preview-toolbar">
                <div className="terminal-preview-status-group">
                  <span className={`terminal-status terminal-status-${terminalStatus}`}>
                    {terminalStatusLabel}
                  </span>
                  {terminalSafetyWarning && (
                    <span className="terminal-audit-warning" title={terminalSafetyWarning}>
                      Audit warning{dangerousTerminalEvents.length > 1 ? ` (${dangerousTerminalEvents.length})` : ''}
                    </span>
                  )}
                  {terminalClipboardNotice && (
                    <span className="terminal-clipboard-notice">{terminalClipboardNotice}</span>
                  )}
                </div>
                <div className="terminal-preview-actions">
                  <button
                    type="button"
                    onClick={() => {
                      const terminal = xtermRef.current;
                      if (terminal) void copyTerminalSelectionButtonAction(terminal);
                    }}
                    disabled={terminalStatus !== 'running' && terminalStatus !== 'interrupted'}
                    title="Copy selected Console text."
                  >
                    Copy
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      const terminal = xtermRef.current;
                      if (terminal) void pasteClipboardIntoTerminal(terminal);
                    }}
                    disabled={terminalStatus !== 'running'}
                    title="Paste clipboard text into the Console (same as Ctrl+V)."
                  >
                    Paste
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleStartRuntimeButtonClick()}
                    disabled={
                      terminalStatus === 'starting' ||
                      terminalStatus === 'running' ||
                      terminalStatus === 'stopping' ||
                      !selectedWorkspace
                    }
                  >
                    Start
                  </button>
                  <button
                    type="button"
                    onClick={() => void stopRuntimeSession()}
                    disabled={terminalStatus !== 'running' && terminalStatus !== 'starting'}
                  >
                    Stop
                  </button>
                </div>
              </div>
              <div className="terminal-output-wrapper">
                {terminalStatus === 'idle' && (
                  <p className="terminal-output-placeholder">Press Start to launch the Console.</p>
                )}
                <div className="terminal-output" ref={terminalContainerRef} />
              </div>
              {terminalErrorMessage && (
                <div className="terminal-error" role="alert">
                  {terminalErrorMessage}
                </div>
              )}
              {pendingOrphanSession && (
                <div className="terminal-error-actions">
                  <button
                    type="button"
                    onClick={() => void retryPendingOrphanRuntimeSessionCleanup()}
                    title={`Retry terminating Runtime session ${pendingOrphanSession.sessionId}`}
                  >
                    Retry Cleanup
                  </button>
                </div>
              )}
            </div>
            {activeWorkspaceView === 'runtime' && consoleMode === 'independent' && composition?.independentConsolePanel}
          </div>
        </div>

        <footer
          className={isDragActive ? 'prompt-bar drag-active' : 'prompt-bar'}
          onDragEnter={(event) => {
            event.preventDefault();
            setIsDragActive(true);
          }}
          onDragOver={(event) => {
            event.preventDefault();
            setIsDragActive(true);
          }}
          onDragLeave={(event) => {
            const relatedTarget = event.relatedTarget;
            if (relatedTarget instanceof Node && event.currentTarget.contains(relatedTarget)) return;
            setIsDragActive(false);
          }}
          onDrop={(event) => {
            event.preventDefault();
            setIsDragActive(false);
            addPendingAttachments(event.dataTransfer.files);
          }}
        >
          {/* First-Run Guidance Foundation Phase 1 (ADR SS8), regrouped by
              Project Workflow Entry Points -- MVP Integration Foundation
              (docs/decisions/project-workflow-entry-points-mvp-integration-
              foundation-adr.md SS4.8): four stable, visually distinct groups
              representing the accepted MVP user workflow instead of
              implementation history. Every button reused from before is the
              exact same element (same handler, same disabled condition,
              same title) as before, only its container changed; see SS4.2/
              SS4.3/SS4.5/SS4.7 below for the few controls this same ADR
              authorizes changing. */}
          <div className="attachment-row">
            <div className="composer-action-group" aria-label="Execution and input">
              <div className="composer-action-group-label">Execution and input</div>
              <div className="composer-action-group-buttons">
                <button
                  type="button"
                  className="workspace-view-toggle"
                  onClick={toggleWorkspaceView}
                  aria-label={activeWorkspaceView === 'chat' ? 'Switch to Console' : 'Switch to Chat'}
                >
                  {activeWorkspaceView === 'chat' ? 'Console' : 'Chat'}
                </button>
                <input
                  ref={attachmentInputRef}
                  className="attachment-input"
                  type="file"
                  multiple
                  onChange={(event) => {
                    if (event.target.files) addPendingAttachments(event.target.files);
                  }}
                />
                <button
                  type="button"
                  onClick={() => attachmentInputRef.current?.click()}
                  disabled={activeWorkspaceView !== 'chat' || isSending}
                  title={activeWorkspaceView === 'chat' ? 'Attach files to the next chat message.' : 'Switch to Chat to attach files.'}
                >
                  Attach files
                </button>
                {managedMachine?.renderBuildConnector({ projectId: selectedProject?.id ?? '', workspaceId: selectedWorkspace?.id ?? '' })}
                {/* Execution Control clarification (follow-up to ADR SS4.7):
                    this is a platform-level Stop Execution control, not an
                    Agent Task/Codex/ACP-specific concept and not a "start"
                    affordance -- it is shown only while an execution is
                    active or awaiting an interrupted-session decision, so
                    an already-active execution never becomes unstoppable
                    from the UI. It has no idle-state affordance: creating a
                    new Agent Task is not part of the primary MVP workflow
                    (ADR SS4.7) and is reached elsewhere, not from here. It
                    reuses the existing stop path (stopAgentInteractionSession)
                    unchanged; agent lifecycle/session mechanics and
                    AgentTaskModal/AgentApprovalOverlay are untouched. */}
                {(agentInteractionStatus === 'starting' ||
                  agentInteractionStatus === 'running' ||
                  agentInteractionStatus === 'interrupted') && (
                  <button
                    type="button"
                    className={
                      agentInteractionStatus === 'starting' || agentInteractionStatus === 'running'
                        ? 'execution-stop-button execution-stop-button-active'
                        : 'execution-stop-button'
                    }
                    disabled={
                      !selectedProject ||
                      !selectedWorkspace ||
                      isAgentInteractionActionPending ||
                      (agentInteractionStatus === 'starting' && !agentInteractionSessionId) ||
                      // Execution Safety State Foundation Phase 1A: a decision
                      // (Continue/Cancel) is pending on the interrupted overlay --
                      // stopping through this control while that decision is
                      // pending is not allowed; the overlay is the only path then.
                      agentInteractionStatus === 'interrupted'
                    }
                    title="Stop the active execution."
                    onClick={() => void stopAgentInteractionSession()}
                  >
                    {agentInteractionStatus === 'starting' ? 'Stop Execution · Starting…' : 'Stop Execution'}
                  </button>
                )}
              </div>
            </div>
            <div className="composer-action-group" aria-label="Workspace information">
              <div className="composer-action-group-label">Workspace information</div>
              <div className="composer-action-group-buttons">
                <button
                  type="button"
                  className="memory-button"
                  onClick={() => setIsMemoryPanelOpen(true)}
                  disabled={!selectedProject || !selectedWorkspace}
                >
                  Memory
                </button>
                {workspaceOverlayActions.map((action) => renderWorkspaceActionButton(action))}
                {composition?.workspaceActions?.map((action) =>
                  renderWorkspaceActionButton(action, () => composition?.onWorkspaceAction?.(action.action)),
                )}
              </div>
            </div>
            {/* ADR SS4.8 (Entry Points ADR), as revised by Project Workflow
                Product Model Clarification Revision 2 and Revision 3
                (docs/decisions/project-workflow-product-model-
                clarification-adr.md SS5.1/SS5.7/SS10): the primary action
                area's fourth group is now `Project | Prompt | Help` -- the
                former `Architecture Plan`/`Project Plan` pair collapsed into
                the single `Project` entry point (Revision 2), and
                `Prompt Craft`/`Orchestrator` were renamed to `Prompt`/`Help`
                (Revision 3, presentation-only for `Help`; `Prompt` also
                became a real, clickable action opening a separate editor,
                SS5.5). */}
            <div className="composer-action-group" aria-label="Project workflow">
              <div className="composer-action-group-label">Project workflow</div>
              <div className="composer-action-group-buttons">
                {/* Revision 2 SS5.7: the sole entry point into Project View --
                    the complete Project management surface (Project
                    Information & Management, Architecture Plan, Project
                    Plan). Never disabled, including with zero Projects: the
                    Create Project flow lives inside Project View itself, so
                    this is also the route to creating the first Project. */}
                <button
                  type="button"
                  title="Open Project View: manage this project (or create your first one) and edit Goal, Architecture Plan, and Project Plan."
                  onClick={() => openProjectView()}
                >
                  Project
                </button>
                {/* Revision 3 SS5.5: `Prompt Craft` supersedes its own
                    Revision 1/2 "inert label" contract -- this is now a real
                    button opening a separate, large text-preparation surface
                    (PromptEditorOverlay) with its own backend-persisted,
                    Workspace-scoped saved value. Disabled under the same
                    condition Help/Memory already use: a saved Prompt has no
                    valid scope without a selected Workspace. */}
                <button
                  type="button"
                  disabled={!selectedProject || !selectedWorkspace}
                  title="Open the Prompt editor: draft large prompt text separately from the Chat composer, with its own saved value for this Workspace."
                  onClick={() => void openPromptEditor()}
                >
                  Prompt
                </button>
                {/* ADR SS4.5/SS5.6: a first-class, one-action Orchestrator
                    entry point that combines the two previously separate
                    clicks (open Workspace Overview, then Ask ... what's
                    next) into one, reusing both existing mechanisms
                    unchanged. The recommendation itself continues to render
                    only inside WorkspaceOverviewOverlay/Project Intelligence
                    -- this does not move where it renders, only where it is
                    triggered from. Revision 3 SS5.6: renamed to `Help`,
                    presentation-only -- every internal identifier
                    (onRequestOrchestratorRecommendation, etc.) is unchanged. */}
                <button
                  type="button"
                  disabled={!selectedProject || !selectedWorkspace}
                  title="Open Help: ask the selected agent what to do next."
                  onClick={() => {
                    setIsWorkspaceOverviewOpen(true);
                    void loadWorkspaceOverview();
                    void requestOrchestratorRecommendation(activeAgentId || null);
                  }}
                >
                  Help
                </button>
              </div>
            </div>
          </div>
          {agentInteractionErrorMessage && !isAgentTaskModalOpen && !agentInteractionPendingRequest && (
            <div className="agent-interaction-status-message" role="alert">
              {agentInteractionErrorMessage}
            </div>
          )}
          {activeWorkspaceView === 'chat' && (
            <>
              <div className="composer" data-has-attachments={pendingAttachments.length > 0 ? 'true' : 'false'}>
                <textarea
                  value={prompt}
                  onChange={(event) => {
                    setPrompt(event.target.value);
                    clearTransientError();
                  }}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
                      void sendPrompt();
                    }
                  }}
                  placeholder={
                    activeAgent && !activeAgent.selectable
                      ? isConsoleOnlyAgent(activeAgent)
                        ? `${activeAgent.name} is Console-only`
                        : `${activeAgent.name} is not yet activated`
                      : activeAgent
                        ? `Message ${activeAgent.name}...`
                        : 'Select an agent to start...'
                  }
                  disabled={!selectedWorkspace || isSending || !activeAgentId}
                />
                <button
                  type="button"
                  onClick={sendPrompt}
                  disabled={
                    (!prompt.trim() && pendingAttachments.length === 0) ||
                    !selectedWorkspace ||
                    isSending ||
                    !activeAgentId ||
                    !isActiveAgentChatSelectable
                  }
                >
                  {isSending ? 'Sending' : 'Send'}
                </button>
              </div>
              {chatComposerGuidance && (
                <div className="composer-guard" role="status">
                  {chatComposerGuidance.message}
                </div>
              )}
              {isTransientErrorVisible(transientError, selectedChatId) && (
                <div className="send-error" role="alert">
                  {transientError.message}
                </div>
              )}
              {pendingAttachments.length > 0 && (
                <div className="pending-attachments" aria-label="Attached files">
                  {pendingAttachments.map((attachment) => (
                    <div key={attachment.id} className="pending-attachment">
                      <span>
                        {attachment.file.name} · {formatFileSize(attachment.file.size)}
                      </span>
                      <button type="button" onClick={() => removePendingAttachment(attachment.id)} disabled={isSending}>
                        Remove
                      </button>
                    </div>
                  ))}
                </div>
              )}
              {pendingArtifactInputs.length > 0 && (
                <div className="pending-artifact-inputs" aria-label="Artifact Inputs for next prompt">
                  {pendingArtifactInputs.map((artifact) => (
                    <div key={artifact.id} className="pending-artifact-input">
                      <span>{artifact.filename}</span>
                      <button type="button" onClick={() => removePendingArtifactInput(artifact.id)} disabled={isSending}>
                        Remove
                      </button>
                    </div>
                  ))}
                </div>
              )}
              {artifactInputWarning && (
                <div className="artifact-input-warning" role="status">
                  {artifactInputWarning}
                </div>
              )}
            </>
          )}
        </footer>
        {/* Role Execution Foundation (docs/decisions/
            role-execution-foundation-adr.md SS3.10): replaces the former
            Status/Version composer-footer display. Placed immediately
            below the composer's Send button (never in the left sidebar's
            agent-selector section, and never among the central composer
            action-button groups) because the selection governs the *next*
            Run submitted from this exact control. Compact at rest,
            expands into a listbox offering every canonical role plus an
            explicit "No role" option; the current selection is always
            visible before Send. */}
        <div className="execution-controls">
        <div className="execution-controls-row">
        <div className="role-selector" data-expanded={isRoleSelectorExpanded ? 'true' : 'false'} ref={roleSelectorRef}>
          <button
            type="button"
            className="role-selector-toggle"
            aria-expanded={isRoleSelectorExpanded}
            aria-haspopup="listbox"
            onClick={() => setIsRoleSelectorExpanded((current) => !current)}
          >
            Role: {roleSelectionState === 'role' && selectedRoleName ? selectedRoleName : 'No role'}
          </button>
          {isRoleSelectorExpanded && (
            <div className="role-selector-options" role="listbox" aria-label="Select a role for the next message">
              <button
                type="button"
                role="option"
                aria-selected={roleSelectionState === 'no_role'}
                className={roleSelectionState === 'no_role' ? 'role-option selected' : 'role-option'}
                onClick={() => {
                  setRoleSelectionState('no_role');
                  setSelectedRoleName('');
                  setIsRoleSelectorExpanded(false);
                }}
              >
                No role
              </button>
              {executionRoles.map((role) => (
                <button
                  key={role.name}
                  type="button"
                  role="option"
                  aria-selected={roleSelectionState === 'role' && selectedRoleName === role.name}
                  className={
                    roleSelectionState === 'role' && selectedRoleName === role.name ? 'role-option selected' : 'role-option'
                  }
                  onClick={() => {
                    setRoleSelectionState('role');
                    setSelectedRoleName(role.name);
                    setIsRoleSelectorExpanded(false);
                  }}
                >
                  {role.name}
                </button>
              ))}
            </div>
          )}
        </div>
        {managedMachine?.renderDestinationSelectors(activeAgentId)}
        </div>
        {visibleRunErrorNotice && (
          <RunErrorStrip
            notice={visibleRunErrorNotice}
            detailsButtonRef={runErrorDetailsButtonRef}
            onOpenDetails={() => setRunErrorOverlayOpen(true)}
            onDismiss={() => setRunErrorsByChatId((current) => dismissRunError(current, visibleRunErrorNotice.chatId, visibleRunErrorNotice.runId))}
          />
        )}
        {managedMachine?.renderRunPresentation(activeAgentId, selectedChatId)}
        </div>
        {runErrorOverlayOpen && visibleRunErrorNotice && (
          <RunErrorOverlay notice={visibleRunErrorNotice} onClose={closeRunErrorOverlay} />
        )}
      </main>

      {!isWorkspaceFullscreen && (
        <aside className="right-panel">
          <div className="project-panel-title">
            <h2>Project</h2>
            <span aria-hidden="true">⌃</span>
          </div>
          {/* Project Workflow Product Model Clarification Revision 2
              (docs/decisions/project-workflow-product-model-clarification-
              adr.md SS5.7): the right panel is a strictly read-only Quick
              Overview -- project name, Current Stage/Progress/Status, and a
              compact Milestone title/status list, nothing else. No field is
              directly editable here, and none of Project's own management
              actions (select/create/rename/remove) are reachable from here
              either. Every edit or Project-management action requires the
              explicit navigation step into Project View (the single
              `Project` entry point in the composer toolbar). */}
          <section className="lifecycle-panel project-card">
            <div className="lifecycle-header">
              <div>
                <div className="section-title">Quick Overview</div>
                <div className="project-rename-display">
                  <strong>{selectedProject?.name ?? 'No project selected'}</strong>
                </div>
              </div>
            </div>
            <div className="quick-overview-fields">
              <div className="quick-overview-scalar-row">
                <div className="quick-overview-field">
                  <span>Current Stage</span>
                  <p>{resolveCurrentStageTitle(selectedProject?.lifecycle) || 'Not recorded yet.'}</p>
                </div>
                <div className="quick-overview-field">
                  <span>Progress</span>
                  <p>{selectedProject?.lifecycle.progress.trim() || 'Not recorded yet.'}</p>
                </div>
                <div className="quick-overview-field">
                  <span>Status</span>
                  <p>{selectedProject?.lifecycle.status.trim() || 'Not recorded yet.'}</p>
                </div>
              </div>
              <p className="quick-overview-hint">
                Open Project View (Project, in the composer toolbar) to view or edit Goal, Architecture Plan,
                Project Plan, Milestones, or to select/create/rename/remove a Project.
              </p>
            </div>

            <div className="milestone-section-header">
              <div className="section-title">Milestones</div>
            </div>
            <div className="milestone-list milestone-list-readonly">
              {selectedProject && selectedProject.lifecycle.milestones.length === 0 ? (
                <div className="milestone-empty">No milestones yet.</div>
              ) : (
                selectedProject?.lifecycle.milestones.map((milestone) => (
                  <div key={milestone.id} className="milestone-item-readonly">
                    <span className="milestone-readonly-title">{milestone.title}</span>
                    <span className="milestone-readonly-status">{milestone.status}</span>
                  </div>
                ))
              )}
            </div>
          </section>
          <section className="workspace-panel project-card">
            <div className="workspace-header">
              <div>
                <div className="section-title">Workspace</div>
                <strong>{selectedWorkspace ? selectedWorkspace.name : 'No workspace selected'}</strong>
                <span>{selectedWorkspace ? selectedWorkspace.path : 'Select a project and workspace.'}</span>
                {/* First-Run Guidance Foundation Phase 1 (ADR SS9): a
                    Workspace is a Project's working folder, not the
                    Project itself -- a Project can contain more than one
                    Workspace. Truthful to selectedWorkspace.path already
                    shown above; no new capability implied. */}
                <p className="workspace-header-guidance">
                  This Workspace is the working folder your agent reads from and writes files to. A Project can
                  contain more than one Workspace.
                </p>
              </div>
            </div>
            {managedMachine?.renderServerPanel({ projectId: selectedProject?.id ?? '', workspaceId: selectedWorkspace?.id ?? '' })}
          </section>
          <section className="project-card auxiliary-panel">
            <div className="section-title">Live System</div>
            {/* Runtime Sessions Concurrency and Live System Panel
                Foundation Phase 1 (docs/decisions/runtime-sessions-
                concurrency-and-live-system-panel-foundation-phase1-
                adr.md SS11, SS16): replaces the former Logs block --
                current-value-only RAM/CPU/Disk, no charts, no history, no
                warning thresholds. Processes (Phase B, SS8) opens the
                Runtime Sessions overlay below. */}
            <div className="live-system-panel">
              {liveSystemMetricsError && !liveSystemMetrics ? (
                <span className="live-system-error">{liveSystemMetricsError}</span>
              ) : (
                <>
                  <div className="live-system-metric">
                    <span className="live-system-metric-label">RAM</span>
                    <span className="live-system-metric-value">
                      {liveSystemMetrics
                        ? `CraftCore ${formatLiveSystemBytes(liveSystemMetrics.ram.craftcore_used_bytes)} · Host ${formatLiveSystemBytes(liveSystemMetrics.ram.host_used_bytes)} / ${formatLiveSystemBytes(liveSystemMetrics.ram.host_total_bytes)}`
                        : 'Loading…'}
                    </span>
                  </div>
                  <div className="live-system-metric">
                    <span className="live-system-metric-label">CPU</span>
                    <span className="live-system-metric-value">
                      {liveSystemMetrics
                        ? `CraftCore ${liveSystemMetrics.cpu.craftcore_usage_percent.toFixed(1)}% · Host ${liveSystemMetrics.cpu.host_usage_percent.toFixed(1)}%`
                        : 'Loading…'}
                    </span>
                  </div>
                  <div className="live-system-metric">
                    <span className="live-system-metric-label">Disk</span>
                    <span className="live-system-metric-value">
                      {liveSystemMetrics
                        ? `Host ${formatLiveSystemBytes(liveSystemMetrics.disk.host_used_bytes)} / ${formatLiveSystemBytes(liveSystemMetrics.disk.host_total_bytes)}`
                        : 'Loading…'}
                    </span>
                  </div>
                  {/* Implementation Review Must Fix 2 (closure revision):
                      one neutral, panel-level note -- never attached to a
                      single RAM/CPU value, since backend semantics allow a
                      component's RAM to be fully counted while only its
                      CPU telemetry is what actually failed (see
                      formatCraftCoreTelemetryNote above). */}
                  {liveSystemMetrics && formatCraftCoreTelemetryNote(liveSystemMetrics) && (
                    <span className="live-system-telemetry-note">
                      {formatCraftCoreTelemetryNote(liveSystemMetrics)}
                    </span>
                  )}
                  {/* Implementation Review Must Fix 2: a fresh polling
                      error must stay visible even while last-known-good
                      values remain on screen -- otherwise a stale success
                      would silently look current. */}
                  {liveSystemMetrics && liveSystemMetricsError && (
                    <span className="live-system-stale-note">
                      {liveSystemMetricsError} Showing last known values.
                    </span>
                  )}
                </>
              )}
              <button
                type="button"
                className="live-system-processes-button"
                onClick={openRuntimeSessionsOverlay}
                title="Show non-terminated Terminal Runtime sessions across this CraftCore instance."
              >
                Processes
              </button>
            </div>
          </section>
        </aside>
      )}

      {isAgentsOpen && (
        <AgentsOverlay
          agents={agents}
          checkStates={agentCheckStates}
          events={diagnosticsTimelineEvents}
          eventsError={diagnosticsTimelineError}
          chatRunHistory={agentHealthChatRunHistory}
          chatRunHistoryError={agentHealthChatRunHistoryError}
          onCheck={(agentId) => void checkAgentRuntime(agentId)}
          onViewEvents={() => {
            setIsDebugMode(true);
            setIsAgentsOpen(false);
            setIsDiagnosticsTimelineOpen(true);
          }}
          onClose={() => setIsAgentsOpen(false)}
        />
      )}
      {isSettingsOpen && (
        <SettingsOverlay
          independentConsoleSettings={composition?.independentConsoleSettings}
          roles={settingsRoles}
          isRolesLoading={isSettingsRolesLoading}
          rolesError={settingsRolesError}
          selectedRoleId={settingsSelectedRoleId}
          selectedRoleDetail={settingsSelectedRoleDetail}
          isRoleDetailLoading={isSettingsRoleDetailLoading}
          roleDetailError={settingsRoleDetailError}
          isImporting={isImportingSettingsRole}
          importError={settingsImportError}
          onSelectRole={(roleId) => void selectSettingsRole(roleId)}
          onImport={(file, name) => void importSettingsRole(file, name)}
          onRequestDeleteRole={requestDeletePlatformRole}
          onClose={closeSettings}
        />
      )}
      {pendingDeletePlatformRole && (
        <DeletePlatformRoleConfirmModal
          role={pendingDeletePlatformRole}
          error={deletePlatformRoleError}
          isDeleting={isDeletingPlatformRole}
          onCancel={cancelDeletePlatformRole}
          onConfirm={() => void confirmDeletePlatformRole()}
        />
      )}
      {chatPendingDelete && (
        <DeleteChatModal
          chat={chatPendingDelete}
          onCancel={() => setChatPendingDelete(undefined)}
          onDelete={() => void confirmDeleteChat()}
        />
      )}
      {/* Rendered before RemoveProjectConfirmModal/AddMilestoneModal/
          DeleteMilestoneConfirmModal below (all now reachable from inside
          Project View -- Remove Project from Project Information &
          Management, milestones from Project Plan) so those nested
          confirmation modals paint on top of this overlay's own backdrop --
          same z-index, DOM order decides stacking. */}
      {isProjectViewOpen && (
        <ProjectViewOverlay
          project={selectedProject}
          projects={projects}
          selectedProjectId={selectedProjectId}
          onSelectProject={selectProject}
          isRenamingProject={isRenamingProject}
          renameProjectValue={renameProjectValue}
          renameProjectError={renameProjectError}
          onRenameProjectValueChange={updateRenameProjectValue}
          onStartRenameProject={startRenameProject}
          onCancelRenameProject={cancelRenameProject}
          onConfirmRenameProject={() => void renameProject()}
          isCreateProjectOpen={isCreateProjectOpen}
          onCreateProjectOpenChange={setIsCreateProjectOpen}
          newProjectName={newProjectName}
          onNewProjectNameChange={updateNewProjectName}
          newProjectPath={newProjectPath}
          onNewProjectPathChange={updateNewProjectPath}
          newProjectError={newProjectError}
          onCreateProject={createProject}
          onRequestRemoveProject={requestRemoveProject}
          lifecycleForm={lifecycleForm}
          onLifecycleFieldChange={updateLifecycleFormField}
          onSaveLifecycle={() => void saveProjectLifecycle()}
          milestoneForms={milestoneForms}
          onMilestoneFormChange={updateMilestoneFormState}
          onSaveMilestone={(milestoneId) => void saveMilestone(milestoneId)}
          onRequestDeleteMilestone={requestMilestoneDelete}
          onOpenCreateMilestoneModal={openCreateMilestoneModal}
          artifactMilestoneLinkCounts={artifactMilestoneLinkCounts}
          artifactMilestoneLinksError={artifactMilestoneLinksError}
          workspaceUpdateHighlight={workspaceUpdateHighlight}
          focusSection={projectViewFocusSection}
          onUseArchitecturePlanAsContext={useArchitecturePlanAsChatContext}
          onUseProjectPlanAsContext={useProjectPlanAsChatContext}
          onClose={closeProjectView}
        />
      )}
      {isPromptEditorOpen && (
        <PromptEditorOverlay
          text={promptEditorText}
          onTextChange={setPromptEditorText}
          onSave={() => void savePromptEditor()}
          onCancel={closePromptEditor}
          onClean={cleanPromptEditorBuffer}
          isSaving={isPromptEditorSaving}
          isLoading={isPromptEditorLoading}
          error={promptEditorError}
          availableRoles={promptGeneratorRoles}
          targetRole={promptGeneratorTargetRole}
          onTargetRoleChange={setPromptGeneratorTargetRole}
          intent={promptGeneratorIntent}
          onIntentChange={setPromptGeneratorIntent}
          isGenerating={isGeneratingPrompt}
          generatorError={promptGeneratorError}
          onGenerate={generateWorkspacePrompt}
        />
      )}
      {isPromptEditorOpen && pendingPromptGeneratorOverwrite && (
        <PromptGeneratorOverwriteConfirmModal
          onCancel={cancelPromptGeneratorOverwrite}
          onConfirm={confirmPromptGeneratorOverwrite}
        />
      )}
      {pendingProjectRemoval && (
        <RemoveProjectConfirmModal
          project={pendingProjectRemoval}
          workspacePath={pendingProjectRemoval.workspaces[0]?.path ?? ''}
          error={removeProjectError}
          isRemoving={isRemovingProject}
          onCancel={cancelRemoveProject}
          onConfirm={() => void removeProject()}
        />
      )}
      {/* Slice 3 (S-7): the Target Server modal is private; the node is
          provided by the private composition (null when closed). */}
      {composition?.managedMachine?.targetServerModal}
      {isMilestoneCreateModalOpen && (
        <AddMilestoneModal
          form={milestoneForm}
          isSubmitting={isCreatingMilestone}
          error={milestoneCreateError}
          onChange={setMilestoneForm}
          onCancel={closeCreateMilestoneModal}
          onSave={() => void createMilestone()}
        />
      )}
      {pendingMilestoneDelete && (
        <DeleteMilestoneConfirmModal
          milestone={pendingMilestoneDelete}
          error={milestoneDeleteError}
          isDeleting={isDeletingMilestone}
          onCancel={cancelMilestoneDelete}
          onConfirm={() => void deleteMilestone()}
        />
      )}
      {isMemoryPanelOpen && (
        <MemoryPanel
          documents={workspaceMemoryDocuments}
          isUploading={isUploadingWorkspaceMemory}
          deletingDocumentId={deletingMemoryDocumentId}
          error={workspaceMemoryError}
          onUpload={(files, kind, expiresAt) => void uploadWorkspaceMemoryFiles(files, kind, expiresAt)}
          onDelete={(documentId) => void deleteWorkspaceMemoryDocument(documentId)}
          onClose={() => setIsMemoryPanelOpen(false)}
        />
      )}
      {isSnapshotPanelOpen && (
        <SnapshotPanel
          snapshot={workspaceSnapshot}
          isLoading={isSnapshotLoading}
          error={workspaceSnapshotError}
          onRefresh={() => void fetchWorkspaceSnapshot()}
          onClose={() => setIsSnapshotPanelOpen(false)}
          projects={projects}
          selectedProjectId={selectedProjectId}
          selectedWorkspaceId={selectedWorkspaceId}
          onSelectProject={(project) => {
            selectProject(project);
            void fetchWorkspaceSnapshotFor(project.id, project.workspaces[0]?.id ?? '');
          }}
          onSelectWorkspace={(workspaceId) => {
            selectWorkspace(workspaceId);
            void fetchWorkspaceSnapshotFor(selectedProjectId, workspaceId);
          }}
        />
      )}
      {isActivityPanelOpen && (
        <WorkspaceActivityOverlay
          activity={workspaceActivity}
          isLoading={isActivityLoading}
          error={activityError}
          onRefresh={() => void loadWorkspaceActivityTimeline()}
          onClose={closeWorkspaceActivity}
          onOpenChat={openWorkspaceActivityChat}
          onOpenArtifact={openWorkspaceActivityArtifact}
          formatActivityMetadata={managedMachine?.formatActivityMetadata}
          formatActivityBadge={managedMachine?.formatActivityBadge}
          formatSourceError={composition?.managedMachine?.formatActivitySourceError}
        />
      )}
      {isWorkspaceOverviewOpen && (
        <WorkspaceOverviewOverlay
          isLoading={isWorkspaceOverviewLoading}
          error={workspaceOverviewError}
          snapshot={workspaceSnapshot}
          workResults={workspaceOverviewWorkResults}
          runningChatRuns={workspaceOverviewRunningChatRuns}
          decisions={combineWorkspaceOverviewDecisions(workspaceOverviewDecisions, workspaceOverviewProposalDecisions)}
          artifactCount={workspaceArtifacts?.artifacts.length ?? 0}
          recentArtifacts={workspaceOverviewRecentArtifacts}
          attentionItems={workspaceOverviewAttentionItems}
          activeAgentId={activeAgentId}
          isOrchestratorRecommendationLoading={isOrchestratorRecommendationLoading}
          orchestratorRecommendationError={orchestratorRecommendationError}
          orchestratorRecommendationText={orchestratorRecommendationText}
          orchestratorRecommendationAgentId={orchestratorRecommendationAgentId}
          onRefresh={() => void loadWorkspaceOverview()}
          onClose={closeWorkspaceOverview}
          onOpenArtifacts={() => {
            closeWorkspaceOverview();
            setWorkspaceArtifacts(null);
            setArtifactsError('');
            setIsArtifactsPanelOpen(true);
            void loadWorkspaceArtifacts();
          }}
          onRequestOrchestratorRecommendation={() => void requestOrchestratorRecommendation(activeAgentId || null)}
        />
      )}
      {isToolsOverlayOpen && (
        <ToolsOverlay
          tools={tools}
          isLoading={isToolsLoading}
          error={toolsError}
          gitResult={gitToolResult}
          gitRunError={gitToolRunError}
          runningGitAction={runningGitToolAction}
          canRunGitActions={Boolean(selectedProject && selectedWorkspace)}
          onGitAction={(action) => void runGitToolAction(action)}
          dockerResult={dockerToolResult}
          dockerRunError={dockerToolRunError}
          runningDockerAction={runningDockerToolAction}
          onDockerAction={(action) => void runDockerToolAction(action)}
          postgresResult={postgresToolResult}
          postgresRunError={postgresToolRunError}
          runningPostgresAction={runningPostgresToolAction}
          onPostgresAction={(action) => void runPostgresToolAction(action)}
          wordpressResult={wordpressToolResult}
          wordpressReadiness={wordpressReadiness}
          wordpressRunError={wordpressToolRunError}
          runningWordPressAction={runningWordPressToolAction}
          isCheckingWordPress={isCheckingWordPress}
          onWordPressCheck={() => void checkWordPressTool()}
          onWordPressAction={(action) => void runWordPressToolAction(action)}
          telegramBotResult={telegramBotResult}
          telegramBotReadiness={telegramBotReadiness}
          telegramBotRunError={telegramBotRunError}
          runningTelegramBotAction={runningTelegramBotAction}
          isCheckingTelegramBot={isCheckingTelegramBot}
          onTelegramBotCheck={() => void checkTelegramBotTool()}
          onTelegramBotAction={(action) => void runTelegramBotAction(action)}
          telegramMtprotoStatus={telegramMtprotoStatus}
          telegramMtprotoError={telegramMtprotoError}
          isTelegramMtprotoBusy={isTelegramMtprotoBusy}
          telegramMtprotoPhone={telegramMtprotoPhone}
          telegramMtprotoCode={telegramMtprotoCode}
          telegramMtprotoPassword={telegramMtprotoPassword}
          onTelegramMtprotoPhoneChange={setTelegramMtprotoPhone}
          onTelegramMtprotoCodeChange={setTelegramMtprotoCode}
          onTelegramMtprotoPasswordChange={setTelegramMtprotoPassword}
          onTelegramMtprotoCheck={() => void fetchTelegramMtprotoStatus()}
          onTelegramMtprotoSubmitPhone={() => void submitTelegramMtprotoPhone()}
          onTelegramMtprotoSubmitCode={() => void submitTelegramMtprotoCode()}
          onTelegramMtprotoSubmitPassword={() => void submitTelegramMtprotoPassword()}
          onTelegramMtprotoCancel={() => void cancelTelegramMtprotoLogin()}
          onRefresh={() => void fetchTools()}
          onClose={closeToolsOverlay}
        />
      )}
      {isChatConsoleOpen && selectedProject && selectedWorkspace && selectedChatId && (
        <ChatConsoleOverlay
          key={`chat-console-${selectedProject.id}:${selectedWorkspace.id}:${selectedChatId}`}
          projectId={selectedProject.id}
          workspaceId={selectedWorkspace.id}
          chatId={selectedChatId}
          onClose={() => setIsChatConsoleOpen(false)}
        />
      )}
      {isPendingOperationsOverlayOpen && (
        <PendingExternalOperationsOverlay
          presentOperation={composition?.presentPendingOperation}
          operations={pendingOperations}
          isLoading={isPendingOperationsLoading}
          error={pendingOperationsError}
          decidingOperationId={decidingPendingOperationId}
          projectId={selectedProject?.id ?? ''}
          workspaceId={selectedWorkspace?.id ?? ''}
          onRefresh={() => void fetchPendingOperations()}
          onClose={() => setIsPendingOperationsOverlayOpen(false)}
          onApprove={(operation) => void handleDecidePendingOperation(operation, 'approve')}
          onReject={(operation) => void handleDecidePendingOperation(operation, 'reject')}
        />
      )}
      {/* Slice 3 (S-7): the Devices overlay is private; the composition
          renders it (null when closed) with the same scope key remount
          semantics as before. */}
      {composition?.managedMachine?.renderDevicesOverlay({
        projectId: selectedProject?.id ?? '',
        workspaceId: selectedWorkspace?.id ?? '',
        serverOrigin: apiBase || window.location.origin,
        onOpenChat: (chatId) => {
          composition?.managedMachine?.closeDevicesOverlay();
          openWorkspaceActivityChat(chatId);
        },
      })}
      {isRuntimeSessionsOverlayOpen && (
        <RuntimeSessionsOverlay
          sessions={runtimeSessionsOverlayList}
          isLoading={isRuntimeSessionsOverlayLoading}
          error={runtimeSessionsOverlayError}
          terminatingSessionId={terminatingRuntimeSessionId}
          attachedSessionId={terminalSessionId}
          onRefresh={() => void refreshRuntimeSessionsOverlay()}
          onClose={closeRuntimeSessionsOverlay}
          onTerminate={(session) => void terminateRuntimeSessionFromOverlay(session)}
        />
      )}
      {/* Slice 3 (S-7): the operator Builds overlay is private. */}
      {selectedProject &&
        selectedWorkspace &&
        composition?.managedMachine?.renderBuildsOverlay({
          projectId: selectedProject.id,
          workspaceId: selectedWorkspace.id,
          onDownloadArtifact: downloadArtifact,
        })}
      {isProjectFilesOverlayOpen && selectedProject && selectedWorkspace && (
        <ProjectFilesOverlay
          key={`${selectedProject.id}:${selectedWorkspace.id}`}
          projectId={selectedProject.id}
          workspaceId={selectedWorkspace.id}
          onClose={() => setIsProjectFilesOverlayOpen(false)}
        />
      )}
      {isArtifactsPanelOpen && (
        <ArtifactsOverlay
          response={workspaceArtifacts}
          isLoading={isArtifactsLoading}
          error={artifactsError}
          deletingArtifactId={deletingArtifactId}
          thumbnailUrl={(artifact) => artifactUrl(artifact, 'open')}
          links={artifactMilestoneLinks}
          milestones={selectedProject?.lifecycle.milestones ?? []}
          linksError={artifactMilestoneLinksError}
          // Only shown when the selector is closed -- a PUT failure while
          // the selector is open already surfaces this same
          // linkMutationError right there (MilestoneLinkSelectorModal's
          // own error prop); this avoids showing the identical message
          // twice. A DELETE (unlink) failure has no selector to show it
          // in at all, so this is its only bounded surface.
          mutationError={milestoneLinkSelector ? '' : linkMutationError}
          mutatingLinkArtifactId={mutatingLinkArtifactId}
          onRefresh={() => void loadWorkspaceArtifacts()}
          onClose={closeWorkspaceArtifacts}
          onOpen={openArtifact}
          onDownload={downloadArtifact}
          onRequestDelete={requestArtifactDelete}
          onRequestLink={openMilestoneLinkSelector}
          onRequestUnlink={(artifact) => void removeArtifactMilestoneLink(artifact)}
        />
      )}
      {pendingArtifactDelete && (
        <ArtifactDeleteConfirmModal
          artifact={pendingArtifactDelete}
          isDeleting={deletingArtifactId === pendingArtifactDelete.id}
          onCancel={cancelArtifactDelete}
          onConfirm={() => void deleteWorkspaceArtifact(pendingArtifactDelete.id)}
        />
      )}
      {milestoneLinkSelector && (
        <MilestoneLinkSelectorModal
          artifactFilename={milestoneLinkSelector.artifactFilename}
          milestones={selectedProject?.lifecycle.milestones ?? []}
          selectedMilestoneId={milestoneLinkSelector.milestoneId}
          isSubmitting={mutatingLinkArtifactId === milestoneLinkSelector.artifactId}
          error={linkMutationError}
          onSelect={selectMilestoneLinkChoice}
          onCancel={closeMilestoneLinkSelector}
          onConfirm={() => void confirmMilestoneLink()}
        />
      )}
      {isDebugMode && isDebugPanelOpen && (
        <DebugLogsOverlay
          entries={debugLogs}
          onClear={() => {
            Diagnostics.clear();
          }}
          onClose={() => setIsDebugPanelOpen(false)}
        />
      )}
      {isDebugMode && isDiagnosticsTimelineOpen && (
        <DiagnosticsTimelineOverlay
          events={diagnosticsTimelineEvents}
          isLoading={isDiagnosticsTimelineLoading}
          error={diagnosticsTimelineError}
          filter={diagnosticsTimelineFilter}
          onFilterChange={setDiagnosticsTimelineFilter}
          onRefresh={() => void fetchDiagnosticsTimelineEvents()}
          onExportDiagnostics={exportUnifiedDiagnostics}
          onClose={() => setIsDiagnosticsTimelineOpen(false)}
        />
      )}
      {isRuntimeSafetyNoticeOpen && (
        <RuntimeSafetyNoticeModal
          onCancel={() => setIsRuntimeSafetyNoticeOpen(false)}
          onStart={() => {
            setIsRuntimeSafetyNoticeOpen(false);
            void startRuntimeSession();
          }}
        />
      )}
      {terminalStatus === 'interrupted' && (
        <RuntimeInterruptedOverlay
          error={terminalErrorMessage}
          onResume={() => void resumeRuntimeSession()}
          onCancel={() => void stopRuntimeSession()}
        />
      )}
      {isAgentTaskModalOpen && (
        <AgentTaskModal
          prompt={agentTaskPrompt}
          error={agentInteractionErrorMessage}
          isStarting={agentInteractionStatus === 'starting'}
          onPromptChange={(nextPrompt) => {
            setAgentTaskPrompt(nextPrompt);
            setAgentInteractionErrorMessage('');
          }}
          onCancel={() => {
            setIsAgentTaskModalOpen(false);
            setAgentInteractionErrorMessage('');
          }}
          onStart={() => void startAgentInteractionSession()}
        />
      )}
      {agentInteractionStatus === 'interrupted' && (
        <AgentInteractionInterruptedOverlay
          isActionPending={isAgentInteractionActionPending}
          error={agentInteractionErrorMessage}
          onResume={() => setAgentInteractionStatus('running')}
          onCancel={() => void stopAgentInteractionSession()}
        />
      )}
      {agentInteractionPendingRequest && (
        <AgentApprovalOverlay
          request={agentInteractionPendingRequest}
          error={agentInteractionErrorMessage}
          isActionPending={isAgentInteractionActionPending}
          onDecision={(decision) => void submitAgentInteractionDecision(decision)}
          onStop={() => void stopAgentInteractionSession()}
        />
      )}
      {filenameConflict && (
        <FilenameConflictDialog
          state={filenameConflict}
          isSaving={isSavingFilenameConflict}
          onFilenameChange={(filename) => setFilenameConflict({ ...filenameConflict, filename })}
          onCancel={cancelFilenameConflict}
          onSave={(filename) => void retryFilenameConflictSave(filename)}
        />
      )}
    </div>
  );
}

function mergeDiagnosticsEvents(
  current: BackendDiagnosticsEvent[],
  incoming: BackendDiagnosticsEvent[],
): BackendDiagnosticsEvent[] {
  const byId = new Map(current.map((event) => [event.event_id, event]));
  incoming.forEach((event) => byId.set(event.event_id, event));
  return Array.from(byId.values()).sort((left, right) => left.occurred_at.localeCompare(right.occurred_at));
}
