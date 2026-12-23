// Agent Health projection (docs/decisions/agent-health-durable-history-
// foundation-phase1-adr.md section 4.2/4.4), moved out of main.tsx UNCHANGED so
// it can be unit-tested with `node --test` (apps/web/tests/agent-health.test.mjs;
// Plan Reject Terminalization ADR SS8.5 / T17). Pure and framework-free: no
// React, no DOM globals. Only erasable TypeScript syntax; the input types are the
// structural subsets of main.tsx's own types that the projection reads.

export type AgentHealthState = 'Needs setup' | 'Ready' | 'Warning' | 'Degraded' | 'Not enough data';

export type AgentHealthSummary = {
  state: AgentHealthState;
  failures: number;
  timeouts: number;
  runtimeSessions: number;
  auditWarnings: number;
};

type AgentInfo = { id: string; selectable?: boolean };
type AgentReadiness = { installed: boolean; authenticated: boolean };
type BackendDiagnosticsEvent = {
  subject_type: string;
  event_type: string;
  payload?: Record<string, unknown> | null;
};
type ChatRunHistoryRecord = {
  agent_id: string;
  status: string;
  executor_cancelled?: boolean | null;
  executor_interrupted_by_restart?: boolean | null;
  executor_timed_out?: boolean | null;
};

function readEventAgentId(event: BackendDiagnosticsEvent): string {
  const value = event.payload?.agent_id;
  return typeof value === 'string' ? value : '';
}

// Agent Health Durable History Foundation Phase 1 (docs/decisions/
// agent-health-durable-history-foundation-phase1-adr.md section 4.2/4.4):
// chatRunHistory is the Workspace-scoped, durable GET /api/chat-runs/history
// result for the currently selected Workspace -- null when no durable
// source is currently available (no Workspace selected, still loading, or
// the fetch failed), never treated as a confirmed zero. failures/timeouts
// exclude a cancelled run (executor_cancelled) and a run interrupted by a
// backend restart (executor_interrupted_by_restart), mirroring exactly the
// two exclusions the prior EventBus-based computation already applied via
// distinct event_type values (never counting toward "failed").
export function buildAgentHealth(
  agent: AgentInfo,
  readiness: AgentReadiness,
  events: BackendDiagnosticsEvent[],
  chatRunHistory: ChatRunHistoryRecord[] | null,
): AgentHealthSummary {
  const agentEvents = events.filter((event) => readEventAgentId(event) === agent.id);

  const agentChatRunFailures =
    chatRunHistory === null
      ? []
      : chatRunHistory.filter(
          (record) =>
            record.agent_id === agent.id &&
            record.status === 'failed' &&
            !record.executor_cancelled &&
            !record.executor_interrupted_by_restart,
        );
  const failures = agentChatRunFailures.length;
  const timeouts = agentChatRunFailures.filter((record) => record.executor_timed_out).length;

  const runtimeSessions = agentEvents.filter(
    (event) => event.subject_type === 'terminal_session' && event.event_type === 'session_started',
  ).length;
  const auditWarnings = agentEvents.filter(
    (event) => event.subject_type === 'terminal_session' && event.event_type === 'dangerous_command_detected',
  ).length;

  // Non-Goals: "Not enough data" is now a function of both the durable,
  // Workspace-scoped source and the live, platform-wide source being
  // empty -- neither alone may be treated as a confirmed absence of signal.
  const hasDurableChatRunSignal = chatRunHistory !== null;
  const hasAnySignal = hasDurableChatRunSignal || agentEvents.length > 0;

  let state: AgentHealthState;
  if (!readiness.installed || !readiness.authenticated || !agent.selectable) {
    state = 'Needs setup';
  } else if (!hasAnySignal) {
    state = 'Not enough data';
  } else if (failures >= 2 || timeouts >= 2) {
    state = 'Degraded';
  } else if (failures > 0 || timeouts > 0 || auditWarnings > 0) {
    state = 'Warning';
  } else {
    state = 'Ready';
  }

  return {
    state,
    failures,
    timeouts,
    runtimeSessions,
    auditWarnings,
  };
}

// Agent Health Durable History Foundation Phase 1 (docs/decisions/
// agent-health-durable-history-foundation-phase1-adr.md section 4.8):
// Unified Diagnostics Export is a platform-wide, point-in-time snapshot,
// outside this ADR's Workspace-scoping boundary, which is defined for
// AgentsOverlay specifically -- this ADR does not authorize changing it.
// buildAgentHealth() now derives failures/timeouts exclusively from the
// durable, Workspace-scoped chatRunHistory it is given (null there means
// "no durable source available," not "confirmed zero"), so it can no
// longer serve this export's own, independent need for an EventBus-only
// snapshot. This function is the exact pre-Phase-1 buildAgentHealth() body,
// kept alive under its own name for this one caller only, so the export's
// failures/timeouts/health_state keep reflecting the same fresh
// GET /api/events read it already performs, exactly as before.
export function buildAgentHealthFromEventsOnly(
  agent: AgentInfo,
  readiness: AgentReadiness,
  events: BackendDiagnosticsEvent[],
): AgentHealthSummary {
  const agentEvents = events.filter((event) => readEventAgentId(event) === agent.id);
  const failures = agentEvents.filter((event) => event.subject_type === 'chat_run' && event.event_type === 'failed').length;
  const timeouts = agentEvents.filter(
    (event) => event.subject_type === 'chat_run' && event.event_type === 'failed' && event.payload?.reason === 'timeout',
  ).length;
  const runtimeSessions = agentEvents.filter(
    (event) => event.subject_type === 'terminal_session' && event.event_type === 'session_started',
  ).length;
  const auditWarnings = agentEvents.filter(
    (event) => event.subject_type === 'terminal_session' && event.event_type === 'dangerous_command_detected',
  ).length;

  let state: AgentHealthState;
  if (!readiness.installed || !readiness.authenticated || !agent.selectable) {
    state = 'Needs setup';
  } else if (agentEvents.length === 0) {
    state = 'Not enough data';
  } else if (failures >= 2 || timeouts >= 2) {
    state = 'Degraded';
  } else if (failures > 0 || timeouts > 0 || auditWarnings > 0) {
    state = 'Warning';
  } else {
    state = 'Ready';
  }

  return {
    state,
    failures,
    timeouts,
    runtimeSessions,
    auditWarnings,
  };
}
