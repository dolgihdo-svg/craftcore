// Chat-scoped Run failure notifications and the transient composer error
// (docs/decisions/chat-scoped-run-error-notifications-and-compact-execution-
// controls-adr.md SS7, SS8.3, SS10.3). Pure and framework-free so it can be
// unit-tested with `node --test` (apps/web/tests/run-error-notice.test.mjs):
// no React, no DOM globals. Only erasable TypeScript syntax.
//
// In-memory only: nothing here reads or writes localStorage, sessionStorage
// or the backend. F5 discards all of it.

export const RUN_FAILED_FALLBACK_MESSAGE = 'Chat run failed. Retry is available.';

// The subset of ChatRunStatus the notification logic reads.
export type RunFailureInput = {
  run_id: string;
  chat_id: string;
  status: string;
  error?: string | null;
  completed_at?: string | null;
  executor_cancelled?: boolean | null;
};

export type RunErrorNotice = {
  runId: string;
  chatId: string;
  message: string;
  completedAtMs: number | null;
  dismissed: boolean;
};

export type RunErrorsByChatId = Record<string, RunErrorNotice>;

// SS7.2: a finite Date.parse of a string is milliseconds; everything else is
// unknown (null).
export function normalizeCompletedAt(value: unknown): number | null {
  if (typeof value !== 'string') return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

// SS7.2: >0 when `a` ranks above `b`. Known time beats unknown; a later known
// time beats an earlier one; otherwise the larger lowercase run_id wins. The
// run_id tie-break is only for determinism (UUIDv4 is not chronological).
export function compareFailures(
  a: { runId: string; completedAtMs: number | null },
  b: { runId: string; completedAtMs: number | null },
): number {
  if (a.completedAtMs !== null && b.completedAtMs === null) return 1;
  if (a.completedAtMs === null && b.completedAtMs !== null) return -1;
  if (a.completedAtMs !== null && b.completedAtMs !== null && a.completedAtMs !== b.completedAtMs) {
    return a.completedAtMs > b.completedAtMs ? 1 : -1;
  }
  if (a.runId === b.runId) return 0;
  return a.runId > b.runId ? 1 : -1;
}

// SS7.1: a notice for a terminal, non-cancelled failed Run; otherwise null.
export function buildRunErrorNotice(run: RunFailureInput): RunErrorNotice | null {
  if (run.status !== 'failed') return null;
  if (run.executor_cancelled === true) return null;
  if (typeof run.run_id !== 'string' || typeof run.chat_id !== 'string' || !run.run_id || !run.chat_id) return null;
  return {
    runId: run.run_id.toLowerCase(),
    chatId: run.chat_id,
    message: typeof run.error === 'string' && run.error.trim() ? run.error : RUN_FAILED_FALLBACK_MESSAGE,
    completedAtMs: normalizeCompletedAt(run.completed_at),
    dismissed: false,
  };
}

// SS7.2 write rule. Returns the same object when nothing changes so a
// functional setState bails out of re-rendering.
export function recordRunFailure(state: RunErrorsByChatId, run: RunFailureInput): RunErrorsByChatId {
  const incoming = buildRunErrorNotice(run);
  if (!incoming) return state;
  const current = state[incoming.chatId];
  if (current) {
    if (current.runId === incoming.runId) return state;
    if (compareFailures(incoming, current) <= 0) return state;
  }
  return { ...state, [incoming.chatId]: incoming };
}

// SS7.3: X marks the notice the operator actually saw dismissed. The expected
// runId makes a stale click (a newer Run replaced the notice meanwhile) a no-op.
export function dismissRunError(state: RunErrorsByChatId, chatId: string, runId: string): RunErrorsByChatId {
  const current = state[chatId];
  if (!current || current.runId !== runId.toLowerCase() || current.dismissed) return state;
  return { ...state, [chatId]: { ...current, dismissed: true } };
}

export function removeRunError(state: RunErrorsByChatId, chatId: string): RunErrorsByChatId {
  if (!(chatId in state)) return state;
  const { [chatId]: _removed, ...rest } = state;
  return rest;
}

// The notice shown for the selected chat: present and not dismissed.
export function visibleRunError(state: RunErrorsByChatId, chatId: string | null | undefined): RunErrorNotice | null {
  if (!chatId) return null;
  const notice = state[chatId];
  return notice && !notice.dismissed ? notice : null;
}

// SS10.3 summary of the compact row.
export function summarizeRunError(message: string): string {
  const firstLine = (message || '').split(/\r?\n/).find((line) => line.trim() !== '');
  if (firstLine === undefined) return 'Run failed';
  const collapsed = firstLine.replace(/\s+/g, ' ').trim();
  if (collapsed.startsWith('{') || collapsed.startsWith('[')) return 'Run failed — open details';
  return collapsed.slice(0, 200);
}

// SS8.3: one atomic transient error; chatId null = global.
export type TransientError = { message: string; chatId: string | null };

export const EMPTY_TRANSIENT_ERROR: TransientError = { message: '', chatId: null };

export function makeTransientError(message: string, chatId?: string | null): TransientError {
  if (!message) return EMPTY_TRANSIENT_ERROR;
  return { message, chatId: chatId ?? null };
}

export function isTransientErrorVisible(state: TransientError, selectedChatId: string | null | undefined): boolean {
  return state.message !== '' && (state.chatId === null || state.chatId === (selectedChatId ?? null));
}

// SS8.2: what the sendPrompt catch reports. A terminal failed Run is shown by
// the Run notification, not the transient banner.
export function transientErrorForSendFailure(
  message: string,
  isTerminalRunFailure: boolean,
  targetChatId: string | null | undefined,
): TransientError | null {
  if (isTerminalRunFailure) return null;
  return makeTransientError(message, targetChatId || null);
}

// Copy-to-clipboard with textarea fallback (ADR SS11). The Clipboard API may be
// absent or reject (permissions, insecure context); only when every available
// mechanism fails is the copy reported as failed. Dependencies are injected so
// the orchestration is testable without a DOM.
export type TextareaLike = {
  value: string;
  style: Record<string, string>;
  setAttribute(name: string, value: string): void;
  select(): void;
};

export type CopyDocumentLike = {
  body: { appendChild(node: any): unknown; removeChild(node: any): unknown };
  activeElement: object | null;
  createElement(tag: 'textarea'): TextareaLike;
  execCommand(command: 'copy'): boolean;
};

export function copyTextViaTextarea(text: string, doc: CopyDocumentLike): boolean {
  const previouslyFocused = doc.activeElement;
  const area = doc.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.position = 'fixed';
  area.style.opacity = '0';
  let appended = false;
  try {
    doc.body.appendChild(area);
    appended = true;
    area.select();
    return doc.execCommand('copy') === true;
  } catch {
    return false;
  } finally {
    if (appended) {
      try {
        doc.body.removeChild(area);
      } catch {
        // already detached
      }
    }
    try {
      (previouslyFocused as { focus?: () => void } | null)?.focus?.();
    } catch {
      // focus restoration is best effort
    }
  }
}

export async function copyTextWithFallback(
  text: string,
  clipboard: { writeText(text: string): Promise<void> } | null | undefined,
  doc: CopyDocumentLike,
): Promise<boolean> {
  if (clipboard && typeof clipboard.writeText === 'function') {
    try {
      await clipboard.writeText(text);
      return true;
    } catch {
      // fall through to the textarea fallback
    }
  }
  return copyTextViaTextarea(text, doc);
}
