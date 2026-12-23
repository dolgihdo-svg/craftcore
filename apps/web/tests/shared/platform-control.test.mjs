// Settings -> Platform Control client flow (apps/web/src/platformControl.ts). Run with:
//   node --experimental-strip-types --test apps/web/tests/shared/platform-control.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  HEALTH_PATH,
  LIFECYCLE_PATH,
  MESSAGES,
  START_COMMAND,
  PlatformControlController,
  postLifecycle,
} from '../../src/platformControl.ts';

const TIMING = {
  restartPollMs: 1000,
  stoppedPollMs: 5000,
  postTimeoutMs: 20,
  mustGoDownWithinMs: 45000,
  restartRecoveryMs: 120000,
  healthRequestTimeoutMs: 3000,
};

// A scripted backend: `health(t)` says whether /api/health answers at virtual time t (ms);
// `lifecycleStatus` is the POST answer. Time only advances through sleep().
function harness({ lifecycleStatus = 202, health = () => true, lifecycleThrows = false, lifecycleHangs = false } = {}) {
  let t = 0;
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    calls.push({ url, method: init.method ?? 'GET', body: init.body });
    if (url === LIFECYCLE_PATH) {
      if (lifecycleThrows) throw new TypeError('network');
      if (lifecycleHangs) {
        // never answers on its own; only the abort signal ends it (like a real fetch)
        return new Promise((_, reject) => {
          init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
        });
      }
      return { ok: lifecycleStatus < 300, status: lifecycleStatus };
    }
    if (url === HEALTH_PATH) {
      if (!health(t)) throw new TypeError('down');
      return { ok: true, status: 200 };
    }
    throw new Error(`unexpected ${url}`);
  };
  const controller = new PlatformControlController({
    fetchImpl,
    sleep: async (ms) => {
      t += ms;
    },
    now: () => t,
    timing: TIMING,
  });
  return { controller, calls, time: () => t };
}

test('starts idle and allows a request', () => {
  const { controller } = harness();
  assert.deepEqual(controller.getState(), { phase: 'idle', notice: '' });
  assert.equal(controller.canRequest(), true);
});

test('postLifecycle sends only the action, as JSON POST', async () => {
  const { calls, controller } = harness({ health: (t) => t >= 3000 && t < 8000 ? false : t >= 8000 });
  await controller.request('restart');
  const post = calls.find((c) => c.url === LIFECYCLE_PATH);
  assert.equal(post.method, 'POST');
  assert.equal(post.body, JSON.stringify({ action: 'restart' }));
});

test('restart: success only after the backend was seen down and then up', async () => {
  // health answers until 3s, is down 3s..9s, up afterwards
  const { controller } = harness({ health: (t) => t < 3000 || t >= 9000 });
  const phases = [];
  controller.subscribe(() => phases.push(controller.getState().phase));
  await controller.request('restart');
  assert.deepEqual(phases, ['submitting', 'restarting', 'idle']);
  assert.deepEqual(controller.getState(), { phase: 'idle', notice: MESSAGES.restarted });
});

test('restart: a backend that never went down is not reported as restarted', async () => {
  const { controller } = harness({ health: () => true });
  await controller.request('restart');
  assert.deepEqual(controller.getState(), { phase: 'failed', message: MESSAGES.restartNotObserved });
});

test('restart: a backend that never comes back ends in a timeout error', async () => {
  const { controller } = harness({ health: (t) => t < 3000 });
  await controller.request('restart');
  assert.deepEqual(controller.getState(), { phase: 'failed', message: MESSAGES.restartTimeout });
});

test('stop: shows the stopped state only after health was observed failing, then notices the restart', async () => {
  // answers until 3s, down 3s..60s (stopped, SSH start pending), up again afterwards
  const { controller } = harness({ health: (t) => t < 3000 || t >= 60000 });
  const seen = [];
  controller.subscribe(() => seen.push(controller.getState().phase));
  await controller.request('stop');
  assert.deepEqual(seen, ['submitting', 'stopping', 'stopped', 'idle']);
  assert.deepEqual(controller.getState(), { phase: 'idle', notice: MESSAGES.started });
  assert.match(START_COMMAND, /^systemctl start ai-platform-backend\.service ai-platform-mcp-remote\.service$/);
});

test('stop: a backend that keeps answering is an error, not "stopped"', async () => {
  const { controller } = harness({ health: () => true });
  await controller.request('stop');
  assert.deepEqual(controller.getState(), { phase: 'failed', message: MESSAGES.stopNotObserved });
});

test('a rejected request is never shown as successful and does not poll', async () => {
  for (const [status, message] of [[409, MESSAGES.conflict], [503, MESSAGES.scheduleFailed], [422, MESSAGES.scheduleFailed]]) {
    const { controller, calls } = harness({ lifecycleStatus: status });
    await controller.request('stop');
    assert.deepEqual(controller.getState(), { phase: 'failed', message });
    assert.equal(calls.filter((c) => c.url === HEALTH_PATH).length, 0);
  }
});

test('a request with no answer is an unknown outcome, never "definitely failed" or "stopped"', async () => {
  const { controller } = harness({ lifecycleThrows: true });
  const seen = [];
  controller.subscribe(() => seen.push(controller.getState()));
  await controller.request('stop');
  assert.deepEqual(seen[1], { phase: 'stopping', unconfirmed: true });
  assert.deepEqual(controller.getState(), { phase: 'failed', message: MESSAGES.stopUnconfirmed });
  assert.doesNotMatch(MESSAGES.stopUnconfirmed, /nothing was stopped/i);
  assert.match(MESSAGES.stopUnconfirmed, /not known whether it was accepted/);
});

test('a hanging POST is aborted, controls are released, and the server side effect is still watched', async () => {
  // POST hangs (aborted after postTimeoutMs) but the server DID accept it: backend goes down at 3s
  const { controller, calls } = harness({ lifecycleHangs: true, health: (t) => t < 3000 || t >= 60000 });
  const seen = [];
  controller.subscribe(() => seen.push(controller.getState().phase));
  await controller.request('stop');
  // the late-accepted stop is observed and reported as stopped, then as started again
  assert.deepEqual(seen, ['submitting', 'stopping', 'stopped', 'idle']);
  assert.equal(calls.filter((c) => c.url === LIFECYCLE_PATH).length, 1);
  assert.equal(controller.canRequest(), true);
});

test('a hanging POST that never took effect ends in a non-definitive error and re-enables the controls', async () => {
  const { controller } = harness({ lifecycleHangs: true, health: () => true });
  await controller.request('restart');
  assert.deepEqual(controller.getState(), { phase: 'failed', message: MESSAGES.restartUnconfirmed });
  assert.equal(controller.canRequest(), true);
  assert.doesNotMatch(MESSAGES.restartUnconfirmed, /nothing was (stopped|restarted)/i);
});

test('restart with an unknown POST outcome still succeeds once down-then-up is observed', async () => {
  const { controller } = harness({ lifecycleHangs: true, health: (t) => t < 3000 || t >= 9000 });
  await controller.request('restart');
  assert.deepEqual(controller.getState(), { phase: 'idle', notice: MESSAGES.restarted });
});

test('double submission is ignored while an operation is in flight', async () => {
  const { controller, calls } = harness({ health: (t) => t < 3000 || t >= 9000 });
  const first = controller.request('restart');
  await controller.request('restart');
  await controller.request('stop');
  await first;
  assert.equal(calls.filter((c) => c.url === LIFECYCLE_PATH).length, 1);
});

test('after a failure a new request is allowed again, and dismiss returns to idle', async () => {
  const { controller } = harness({ lifecycleStatus: 503 });
  await controller.request('stop');
  assert.equal(controller.canRequest(), true);
  controller.dismissFailure();
  assert.deepEqual(controller.getState(), { phase: 'idle', notice: '' });
});

test('postLifecycle maps statuses', async () => {
  const mk = (status) => async () => ({ status });
  assert.deepEqual(await postLifecycle('stop', mk(202)), { kind: 'accepted' });
  assert.deepEqual(await postLifecycle('stop', mk(409)), { kind: 'rejected', message: MESSAGES.conflict });
  assert.deepEqual(await postLifecycle('stop', mk(500)), { kind: 'rejected', message: MESSAGES.scheduleFailed });
});
