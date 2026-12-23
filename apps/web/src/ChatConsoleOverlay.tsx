import { Terminal } from '@xterm/xterm';
import { useEffect, useRef, useState } from 'react';

import {
  CONSOLE_PTY_COLS,
  CONSOLE_PTY_ROWS,
  consoleSocketUrl,
  decodeBase64Bytes,
  describePhase,
  frameWritesBytes,
  initialConsoleViewState,
  parseConsoleFrame,
  pickConsoleRun,
  reconnectDelayMs,
  reduceConsoleView,
  shouldReconnect,
  sortRunsNewestFirst,
  type ChatRunListEntry,
  type ConsoleViewState,
  type RunCandidate,
} from './chatConsoleProtocol';

// Chat Console overlay (docs/decisions/chat-console-unified-governed-
// execution-adr.md SS4, SS10, SS21). A large, READ-ONLY view of the native
// console of the same governed execution a Chat Run is performing. It owns no
// execution: opening it creates nothing, closing it (or a dropped connection,
// a page reload, a second tab) never touches the Run. There is no input box,
// no command submission, no filter, no synthetic activity cards -- and the
// socket is never written to, so nothing typed here could reach the agent.

type ChatConsoleOverlayProps = {
  projectId: string;
  workspaceId: string;
  chatId: string;
  onClose: () => void;
};

type ResolveState =
  | { phase: 'resolving' }
  | { phase: 'none' }
  | { phase: 'error'; message: string }
  | { phase: 'ready'; runId: string };

async function resolveConsoleRun(projectId: string, workspaceId: string, chatId: string): Promise<ResolveState> {
  const query = new URLSearchParams({ project_id: projectId, workspace_id: workspaceId, terminal_limit: '5' });
  const listResponse = await fetch(`/api/chats/${encodeURIComponent(chatId)}/runs?${query.toString()}`);
  if (!listResponse.ok) return { phase: 'error', message: `Could not load the Chat's Runs (HTTP ${listResponse.status}).` };
  const listBody = (await listResponse.json()) as { executions?: ChatRunListEntry[] };
  const candidates: RunCandidate[] = [];
  for (const entry of sortRunsNewestFirst(listBody.executions ?? [])) {
    const runResponse = await fetch(`/api/chat/runs/${encodeURIComponent(entry.run_id)}`);
    if (!runResponse.ok) continue;
    const run = (await runResponse.json()) as RunCandidate;
    candidates.push({ run_id: entry.run_id, execution_path: run.execution_path, console: run.console });
    // Newest first: stop at the first Run that has a Console.
    if (pickConsoleRun(candidates)) break;
  }
  const picked = pickConsoleRun(candidates);
  return picked ? { phase: 'ready', runId: picked.run_id } : { phase: 'none' };
}

export function ChatConsoleOverlay({ projectId, workspaceId, chatId, onClose }: ChatConsoleOverlayProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [resolved, setResolved] = useState<ResolveState>({ phase: 'resolving' });
  const [view, setView] = useState<ConsoleViewState>(initialConsoleViewState);

  useEffect(() => {
    let cancelled = false;
    setResolved({ phase: 'resolving' });
    resolveConsoleRun(projectId, workspaceId, chatId)
      .then((next) => {
        if (!cancelled) setResolved(next);
      })
      .catch((error: unknown) => {
        if (!cancelled) setResolved({ phase: 'error', message: error instanceof Error ? error.message : String(error) });
      });
    return () => {
      cancelled = true;
    };
  }, [projectId, workspaceId, chatId]);

  const runId = resolved.phase === 'ready' ? resolved.runId : undefined;

  useEffect(() => {
    const container = containerRef.current;
    if (!runId || !container) return undefined;

    setView(initialConsoleViewState);
    // Fixed geometry = the provider PTY's (see chatConsoleProtocol). No
    // FitAddon, no resize forwarding, and no onData handler: read-only.
    const terminal = new Terminal({
      cols: CONSOLE_PTY_COLS,
      rows: CONSOLE_PTY_ROWS,
      disableStdin: true,
      cursorBlink: false,
      cursorStyle: 'underline',
      scrollback: 5000,
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
      fontSize: 13,
      mouseEventsRequireAlt: true,
      theme: { background: '#111814', foreground: '#dfe9e2', cursor: '#111814' },
    });
    terminal.open(container);

    let socket: WebSocket | undefined;
    let reconnectTimer: number | undefined;
    let attempt = 0;
    let disposed = false;
    let serverEnded = false;
    let latestView = initialConsoleViewState;

    const connect = () => {
      if (disposed) return;
      const ws = new WebSocket(consoleSocketUrl(window.location, runId, projectId, workspaceId));
      socket = ws;
      ws.onmessage = (event) => {
        if (typeof event.data !== 'string') return;
        const frame = parseConsoleFrame(event.data);
        if (!frame) return;
        attempt = 0;
        if (frame.type === 'snapshot') terminal.reset();
        if (frameWritesBytes(frame)) terminal.write(decodeBase64Bytes(frame.data));
        if (frame.type === 'end' || frame.type === 'unavailable') serverEnded = true;
        latestView = reduceConsoleView(latestView, frame);
        setView(latestView);
      };
      ws.onclose = () => {
        if (disposed || socket !== ws) return;
        if (shouldReconnect(latestView.phase, serverEnded, attempt)) {
          latestView = { ...latestView, phase: 'reconnecting' };
          setView(latestView);
          reconnectTimer = window.setTimeout(connect, reconnectDelayMs(attempt));
          attempt += 1;
        }
      };
      // Errors surface through onclose; there is deliberately no ws.send().
      ws.onerror = () => undefined;
    };
    connect();

    return () => {
      disposed = true;
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      socket?.close();
      terminal.dispose();
    };
  }, [runId, projectId, workspaceId]);

  const statusText =
    resolved.phase === 'resolving'
      ? 'Looking for this Chat’s Console…'
      : resolved.phase === 'none'
        ? 'No Console is available for this Chat yet. A Console appears for Runs that use a native provider path.'
        : resolved.phase === 'error'
          ? resolved.message
          : describePhase(view);

  return (
    <div className="overlay-backdrop" role="presentation">
      <section className="chat-console-modal" role="dialog" aria-modal="true" aria-label="Chat Console">
        <header className="chat-console-header">
          <div>
            <h2>Console</h2>
            <p className="chat-console-note">
              Read-only view of the agent’s native console for this Chat’s Run. Closing it does not affect the Run.
            </p>
          </div>
          <span className="chat-console-status" data-testid="chat-console-status" data-phase={view.phase}>
            {statusText}
          </span>
          <button type="button" className="chat-console-close" aria-label="Close Console" onClick={onClose}>
            Close
          </button>
        </header>
        <div className="chat-console-viewport" ref={containerRef} data-testid="chat-console-viewport" />
      </section>
    </div>
  );
}
