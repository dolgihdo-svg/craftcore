// Settings -> Platform Control: client-side flow for the operator's Stop and
// Restart of the CraftCore backend (POST /api/system/lifecycle). Pure and
// framework-free so it can be unit-tested with `node --test`
// (apps/web/tests/platform-control.test.mjs): no React, no DOM globals. Only
// erasable TypeScript syntax.
//
// There is deliberately no Start: a stopped backend cannot serve one, so the
// platform is started over SSH (START_COMMAND). "The API is unreachable" is
// never read as "the platform was stopped on purpose": the stopped state is
// entered only after THIS client's own Stop request was accepted and the
// health endpoint was then actually observed failing.

export const START_COMMAND = 'systemctl start ai-platform-backend.service ai-platform-mcp-remote.service';
export const HEALTH_PATH = '/api/health';
export const LIFECYCLE_PATH = '/api/system/lifecycle';

export type LifecycleAction = 'stop' | 'restart';

export type PlatformControlState =
  | { phase: 'idle'; notice: string }
  | { phase: 'submitting'; action: LifecycleAction }
  // `unconfirmed`: the POST got no answer in time, so the backend may or may not have accepted
  // it; the client is only watching whether the backend actually goes down.
  | { phase: 'restarting'; unconfirmed: boolean }
  | { phase: 'stopping'; unconfirmed: boolean }
  | { phase: 'stopped' }
  | { phase: 'failed'; message: string };

export type PlatformControlTiming = {
  restartPollMs: number;
  stoppedPollMs: number;
  // The POST gets no answer within this window -> outcome unknown. Server-side the request runs at
  // most three bounded commands (two is-active checks and systemd-run, 10 s each).
  postTimeoutMs: number;
  // The backend must be seen going away within this window after an accepted request: the
  // systemd timer delay (2 s) + its accuracy (0.1 s) + a graceful stop (TimeoutStopSec=15 s) + slack.
  mustGoDownWithinMs: number;
  // A restart must be seen coming back within this window.
  restartRecoveryMs: number;
  healthRequestTimeoutMs: number;
};

export const DEFAULT_TIMING: PlatformControlTiming = {
  restartPollMs: 1000,
  stoppedPollMs: 5000,
  postTimeoutMs: 35000,
  mustGoDownWithinMs: 45000,
  restartRecoveryMs: 120000,
  healthRequestTimeoutMs: 3000,
};

export const MESSAGES = {
  conflict: 'A platform Stop or Restart is already in progress.',
  scheduleFailed: 'The platform operation could not be scheduled. Nothing was stopped or restarted.',
  stopUnconfirmed:
    'The Stop request got no answer, so it is not known whether it was accepted. The backend was not seen stopping. It may still stop shortly; check the service on the server: systemctl status ai-platform-backend.service',
  restartUnconfirmed:
    'The Restart request got no answer, so it is not known whether it was accepted. The backend was not seen restarting. It may still restart shortly; check the service on the server: systemctl status ai-platform-backend.service',
  stopNotObserved:
    'Stop was accepted, but the backend is still responding. Check the service on the server: systemctl status ai-platform-backend.service',
  restartNotObserved:
    'Restart was accepted, but the backend was not seen restarting. Check the service on the server: systemctl status ai-platform-backend.service',
  restartTimeout:
    'The backend did not come back within 2 minutes. Check the server: journalctl -u ai-platform-backend.service -n 100 --no-pager',
  restarted: 'The platform restarted and the backend is available again.',
  started: 'The backend is available again.',
} as const;

type Deps = {
  fetchImpl: typeof fetch;
  sleep: (ms: number) => Promise<void>;
  now: () => number;
  timing: PlatformControlTiming;
};

export function defaultDeps(): Deps {
  return {
    fetchImpl: (input, init) => globalThis.fetch(input, init),
    sleep: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
    now: () => Date.now(),
    timing: DEFAULT_TIMING,
  };
}

export async function checkHealth(deps: Deps): Promise<boolean> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), deps.timing.healthRequestTimeoutMs);
  try {
    const response = await deps.fetchImpl(HEALTH_PATH, { cache: 'no-store', signal: controller.signal });
    return response.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

export type LifecyclePostResult =
  | { kind: 'accepted' }
  | { kind: 'rejected'; message: string }
  // No response (timeout, abort or network error): the server may still have accepted it.
  | { kind: 'unknown' };

export async function postLifecycle(
  action: LifecycleAction,
  fetchImpl: typeof fetch,
  timeoutMs: number = DEFAULT_TIMING.postTimeoutMs,
): Promise<LifecyclePostResult> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let response: Response;
  try {
    response = await fetchImpl(LIFECYCLE_PATH, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action }),
      credentials: 'same-origin',
      signal: controller.signal,
    });
  } catch {
    return { kind: 'unknown' };
  } finally {
    clearTimeout(timer);
  }
  if (response.status === 202) return { kind: 'accepted' };
  if (response.status === 409) return { kind: 'rejected', message: MESSAGES.conflict };
  return { kind: 'rejected', message: MESSAGES.scheduleFailed };
}

export class PlatformControlController {
  private state: PlatformControlState = { phase: 'idle', notice: '' };
  private readonly listeners = new Set<() => void>();
  private readonly deps: Deps;

  constructor(deps: Deps = defaultDeps()) {
    this.deps = deps;
  }

  getState = (): PlatformControlState => this.state;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  private set(next: PlatformControlState): void {
    this.state = next;
    for (const listener of [...this.listeners]) listener();
  }

  // A new request is possible only from `idle` or after a failure; every other phase
  // is an operation in flight (or the stopped platform), so a double click is a no-op.
  canRequest(): boolean {
    return this.state.phase === 'idle' || this.state.phase === 'failed';
  }

  dismissFailure(): void {
    if (this.state.phase === 'failed') this.set({ phase: 'idle', notice: '' });
  }

  async request(action: LifecycleAction): Promise<void> {
    if (!this.canRequest()) return;
    this.set({ phase: 'submitting', action });
    const result = await postLifecycle(action, this.deps.fetchImpl, this.deps.timing.postTimeoutMs);
    if (result.kind === 'rejected') {
      this.set({ phase: 'failed', message: result.message });
      return;
    }
    const unconfirmed = result.kind === 'unknown';
    if (action === 'restart') {
      this.set({ phase: 'restarting', unconfirmed });
      await this.waitForRestart(unconfirmed);
    } else {
      this.set({ phase: 'stopping', unconfirmed });
      await this.waitForStop(unconfirmed);
    }
  }

  private async waitForRestart(unconfirmed: boolean): Promise<void> {
    const { deps } = this;
    const startedAt = deps.now();
    let sawDown = false;
    for (;;) {
      await deps.sleep(deps.timing.restartPollMs);
      const healthy = await checkHealth(deps);
      const elapsed = deps.now() - startedAt;
      if (!healthy) {
        sawDown = true;
      } else if (sawDown) {
        this.set({ phase: 'idle', notice: MESSAGES.restarted });
        return;
      }
      if (!sawDown && elapsed > deps.timing.mustGoDownWithinMs) {
        this.set({
          phase: 'failed',
          message: unconfirmed ? MESSAGES.restartUnconfirmed : MESSAGES.restartNotObserved,
        });
        return;
      }
      if (elapsed > deps.timing.restartRecoveryMs) {
        this.set({ phase: 'failed', message: MESSAGES.restartTimeout });
        return;
      }
    }
  }

  private async waitForStop(unconfirmed: boolean): Promise<void> {
    const { deps } = this;
    const startedAt = deps.now();
    for (;;) {
      await deps.sleep(deps.timing.restartPollMs);
      if (!(await checkHealth(deps))) break;
      if (deps.now() - startedAt > deps.timing.mustGoDownWithinMs) {
        this.set({ phase: 'failed', message: unconfirmed ? MESSAGES.stopUnconfirmed : MESSAGES.stopNotObserved });
        return;
      }
    }
    this.set({ phase: 'stopped' });
    // The platform is started over SSH; notice it coming back instead of staying "stopped".
    for (;;) {
      await deps.sleep(deps.timing.stoppedPollMs);
      if (await checkHealth(deps)) {
        this.set({ phase: 'idle', notice: MESSAGES.started });
        return;
      }
    }
  }
}

export const platformControl = new PlatformControlController();
