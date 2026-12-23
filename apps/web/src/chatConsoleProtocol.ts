// Chat Console client protocol logic (docs/decisions/chat-console-unified-
// governed-execution-adr.md SS10, SS21). Pure and framework-free so it can be
// unit-tested with `node --test` (apps/web/tests/chat-console-protocol.test.mjs):
// no React, no xterm, no DOM globals. Only erasable TypeScript syntax.
//
// The Console is a READ-ONLY VIEW of a Chat Run's provider execution. Nothing
// in here (or in the overlay) ever sends a frame to the server: there is no
// input path, no resize forwarding, no lifecycle control.

export type ConsoleServerState = 'idle' | 'live' | 'paused' | 'closed' | 'retained';

export type ConsoleFrame =
  | { type: 'state'; state: ConsoleServerState; reason: string | null; invocation: number; turnKind: string | null }
  | { type: 'snapshot'; seq: number; data: string; truncated: boolean }
  | { type: 'output'; seq: number; data: string }
  | { type: 'end'; reason: string | null }
  | { type: 'overflow' }
  | { type: 'unavailable'; reason: string | null };

export type ConsolePhase =
  | 'connecting'
  | 'live'
  | 'paused'
  | 'retained'
  | 'unavailable'
  | 'ended'
  | 'reconnecting';

export type ConsoleViewState = {
  phase: ConsolePhase;
  reason: string | null;
  invocation: number;
  turnKind: string | null;
  // True once any provider bytes were shown for this overlay session.
  hasOutput: boolean;
};

export const initialConsoleViewState: ConsoleViewState = {
  phase: 'connecting',
  reason: null,
  invocation: 0,
  turnKind: null,
  hasOutput: false,
};

// What a Run's `console.state` (GET /api/chat/runs/{id}) means for the button.
export type RunConsoleInfo = { state: 'unavailable' | 'live' | 'paused' | 'retained'; reason?: string | null };

export type RunCandidate = {
  run_id: string;
  execution_path?: string;
  console?: RunConsoleInfo | null;
};

export function parseConsoleFrame(raw: string): ConsoleFrame | null {
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof value !== 'object' || value === null) return null;
  const frame = value as Record<string, unknown>;
  const reason = typeof frame.reason === 'string' ? frame.reason : null;
  switch (frame.type) {
    case 'state': {
      const state = frame.state;
      if (state !== 'idle' && state !== 'live' && state !== 'paused' && state !== 'closed' && state !== 'retained') {
        return null;
      }
      return {
        type: 'state',
        state,
        reason,
        invocation: typeof frame.invocation === 'number' ? frame.invocation : 0,
        turnKind: typeof frame.turn_kind === 'string' ? frame.turn_kind : null,
      };
    }
    case 'snapshot':
      if (typeof frame.data !== 'string') return null;
      return {
        type: 'snapshot',
        seq: typeof frame.seq === 'number' ? frame.seq : 0,
        data: frame.data,
        truncated: frame.truncated === true,
      };
    case 'output':
      if (typeof frame.data !== 'string') return null;
      return { type: 'output', seq: typeof frame.seq === 'number' ? frame.seq : 0, data: frame.data };
    case 'end':
      return { type: 'end', reason };
    case 'overflow':
      return { type: 'overflow' };
    case 'unavailable':
      return { type: 'unavailable', reason };
    default:
      return null;
  }
}

export function decodeBase64Bytes(data: string): Uint8Array {
  const binary = atob(data);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return bytes;
}

// The view model only reflects what the server reports; it never decides or
// causes anything on the Run.
export function reduceConsoleView(state: ConsoleViewState, frame: ConsoleFrame): ConsoleViewState {
  switch (frame.type) {
    case 'state': {
      const phase: ConsolePhase =
        frame.state === 'live'
          ? 'live'
          : frame.state === 'retained' || frame.state === 'closed'
            ? 'retained'
            : 'paused';
      return { ...state, phase, reason: frame.reason, invocation: frame.invocation, turnKind: frame.turnKind };
    }
    case 'snapshot':
    case 'output':
      return state.hasOutput ? state : { ...state, hasOutput: true };
    case 'end':
      return { ...state, phase: state.phase === 'retained' ? 'retained' : 'ended', reason: frame.reason };
    case 'overflow':
      return { ...state, phase: 'reconnecting', reason: 'observer_too_slow' };
    case 'unavailable':
      return { ...state, phase: 'unavailable', reason: frame.reason };
    default:
      return state;
  }
}

// A snapshot REPLACES the viewport content (reconnect replay); output appends.
export function frameWritesBytes(frame: ConsoleFrame): frame is Extract<ConsoleFrame, { type: 'snapshot' | 'output' }> {
  return frame.type === 'snapshot' || frame.type === 'output';
}

// Reconnect policy: a dropped socket during a live/paused Run is retried with a
// bounded back-off; a terminal answer from the server is never retried.
export function shouldReconnect(phase: ConsolePhase, closedByServerEnd: boolean, attempt: number): boolean {
  if (closedByServerEnd) return false;
  if (phase === 'unavailable' || phase === 'ended' || phase === 'retained') return false;
  return attempt < 8;
}

export function reconnectDelayMs(attempt: number): number {
  return Math.min(500 * 2 ** attempt, 8000);
}

export function consoleSocketUrl(
  location: { protocol: string; host: string },
  runId: string,
  projectId: string,
  workspaceId: string,
): string {
  const wsProtocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const query = new URLSearchParams({ project_id: projectId, workspace_id: workspaceId });
  return `${wsProtocol}//${location.host}/ws/chat-runs/${encodeURIComponent(runId)}/console?${query.toString()}`;
}

// ADR SS21 (frontend): the Run presented is the active one, otherwise the most
// recent Run of the Chat that has a Console (live/paused/retained). Candidates
// are given newest first.
export function pickConsoleRun(candidates: RunCandidate[]): RunCandidate | null {
  for (const candidate of candidates) {
    const state = candidate.console?.state;
    if (state === 'live' || state === 'paused' || state === 'retained') return candidate;
  }
  return null;
}

export function describePhase(view: ConsoleViewState): string {
  switch (view.phase) {
    case 'connecting':
      return 'Connecting…';
    case 'live':
      return view.invocation > 1 ? `Live · invocation ${view.invocation}` : 'Live';
    case 'paused':
      return view.reason === 'waiting_for_provider'
        ? 'Waiting for the agent to start'
        : 'Between provider invocations (e.g. waiting for your approval)';
    case 'retained':
      return 'Run finished · retained output';
    case 'ended':
      return 'Run finished';
    case 'reconnecting':
      return 'Reconnecting…';
    case 'unavailable':
      return describeUnavailable(view.reason);
    default:
      return '';
  }
}

export function describeUnavailable(reason: string | null): string {
  switch (reason) {
    case 'headless_run':
      return 'This Run used the standard (headless) execution path, so it has no native Console.';
    case 'no_console_data':
      return 'No Console output was retained for this Run.';
    case 'run_failed_before_console':
      return 'The Run failed before the agent produced any Console output.';
    case 'observer_limit_reached':
      return 'Too many observers are attached to this Run. Close another Console view and retry.';
    case 'not_found':
      return 'This Run is not available in the current Workspace.';
    default:
      return 'The Console is not available for this Run.';
  }
}

// The provider PTY is launched at a FIXED size (backend
// claude_native_console_runner / codex_native_console_runner PTY_ROWS/PTY_COLS)
// and the viewer never resizes
// it (ADR SS10.3), so the viewport renders at exactly that geometry and
// scrolls instead of refitting. Keep in sync with the backend constants.
export const CONSOLE_PTY_COLS = 140;
export const CONSOLE_PTY_ROWS = 36;

export type ChatRunListEntry = { run_id: string; created_at?: string };

// Newest first, as the Console presents the most recent Run that has output.
export function sortRunsNewestFirst(runs: ChatRunListEntry[]): ChatRunListEntry[] {
  return [...runs].sort((left, right) => (right.created_at ?? '').localeCompare(left.created_at ?? ''));
}
