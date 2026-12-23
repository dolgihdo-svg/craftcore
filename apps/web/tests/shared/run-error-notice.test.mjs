// Run failure notification + transient error logic (docs/decisions/
// chat-scoped-run-error-notifications-and-compact-execution-controls-adr.md
// SS7, SS8.3, SS10.3). Run with:
//   node --experimental-strip-types --test apps/web/tests/shared/run-error-notice.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  EMPTY_TRANSIENT_ERROR,
  RUN_FAILED_FALLBACK_MESSAGE,
  compareFailures,
  copyTextViaTextarea,
  copyTextWithFallback,
  dismissRunError,
  isTransientErrorVisible,
  makeTransientError,
  normalizeCompletedAt,
  recordRunFailure,
  removeRunError,
  summarizeRunError,
  transientErrorForSendFailure,
  visibleRunError,
} from '../../src/runErrorNotice.ts';

const run = (runId, chatId, completedAt, extra = {}) => ({
  run_id: runId,
  chat_id: chatId,
  status: 'failed',
  error: `err ${runId}`,
  completed_at: completedAt,
  executor_cancelled: false,
  ...extra,
});

const T1 = '2026-10-18T10:00:00.000000+00:00';
const T2 = '2026-10-18T10:00:05.000000+00:00';

test('first failure creates a visible notice keyed by the response chat_id', () => {
  const state = recordRunFailure({}, run('a1', 'chatA', T1));
  assert.equal(state.chatA.runId, 'a1');
  assert.equal(state.chatA.message, 'err a1');
  assert.equal(state.chatA.dismissed, false);
  assert.equal(state.chatA.completedAtMs, Date.parse(T1));
  assert.equal(visibleRunError(state, 'chatA')?.runId, 'a1');
});

test('non-failed and user-cancelled Runs create nothing', () => {
  const empty = {};
  assert.equal(recordRunFailure(empty, run('a1', 'chatA', T1, { status: 'completed' })), empty);
  assert.equal(recordRunFailure(empty, run('a1', 'chatA', T1, { status: 'running' })), empty);
  assert.equal(recordRunFailure(empty, run('a1', 'chatA', T1, { executor_cancelled: true })), empty);
  assert.deepEqual(recordRunFailure(empty, run('a1', 'chatA', T1, { executor_cancelled: null })).chatA.runId, 'a1');
});

test('empty or missing error text falls back; text is never trimmed', () => {
  assert.equal(recordRunFailure({}, run('a1', 'c', T1, { error: '' })).c.message, RUN_FAILED_FALLBACK_MESSAGE);
  assert.equal(recordRunFailure({}, run('a1', 'c', T1, { error: null })).c.message, RUN_FAILED_FALLBACK_MESSAGE);
  assert.equal(recordRunFailure({}, run('a1', 'c', T1, { error: '  x\n y ' })).c.message, '  x\n y ');
});

test('later completion wins; older completion is ignored', () => {
  let state = recordRunFailure({}, run('a1', 'c', T1));
  state = recordRunFailure(state, run('a2', 'c', T2));
  assert.equal(state.c.runId, 'a2');
  const same = recordRunFailure(state, run('a0', 'c', T1));
  assert.equal(same, state);
});

test('equal known timestamps: larger run_id wins', () => {
  const state = recordRunFailure(recordRunFailure({}, run('aa', 'c', T1)), run('bb', 'c', T1));
  assert.equal(state.c.runId, 'bb');
  assert.equal(recordRunFailure(state, run('aa', 'c', T1)), state);
});

test('both timestamps unknown: larger run_id wins', () => {
  const state = recordRunFailure(recordRunFailure({}, run('aa', 'c', null)), run('bb', 'c', undefined));
  assert.equal(state.c.runId, 'bb');
});

test('invalid timestamps normalize to unknown', () => {
  for (const bad of ['abc', '', null, undefined, 12345, {}, NaN]) {
    assert.equal(normalizeCompletedAt(bad), null);
  }
  assert.equal(normalizeCompletedAt(T1), Date.parse(T1));
});

test('known timestamp beats unknown in both arrival orders', () => {
  const known = run('aa', 'c', T1);
  const unknown = run('zz', 'c', 'garbage');
  assert.equal(recordRunFailure(recordRunFailure({}, known), unknown).c.runId, 'aa');
  assert.equal(recordRunFailure(recordRunFailure({}, unknown), known).c.runId, 'aa');
});

test('result for distinct run_ids does not depend on arrival order', () => {
  const runs = [run('r1', 'c', T1), run('r2', 'c', T2), run('r3', 'c', T2), run('r4', 'c', null)];
  const permutations = (items) =>
    items.length <= 1
      ? [items]
      : items.flatMap((item, index) =>
          permutations([...items.slice(0, index), ...items.slice(index + 1)]).map((rest) => [item, ...rest]),
        );
  const winners = new Set(
    permutations(runs).map((order) => order.reduce(recordRunFailure, {}).c.runId),
  );
  assert.deepEqual([...winners], ['r3']);
});

test('compareFailures is a strict total order on distinct run_ids', () => {
  const a = { runId: 'a', completedAtMs: 5 };
  const b = { runId: 'b', completedAtMs: 5 };
  assert.ok(compareFailures(b, a) > 0);
  assert.ok(compareFailures(a, b) < 0);
  assert.equal(compareFailures(a, a), 0);
});

test('duplicate observation of the same run_id changes nothing, even with another completed_at', () => {
  const state = recordRunFailure({}, run('a1', 'c', T1));
  assert.equal(recordRunFailure(state, run('a1', 'c', T1)), state);
  assert.equal(recordRunFailure(state, run('a1', 'c', T2)), state);
  assert.equal(recordRunFailure(state, run('A1', 'c', T2)), state);
});

test('duplicate observation does not resurrect a dismissed notice', () => {
  let state = dismissRunError(recordRunFailure({}, run('a1', 'c', T1)), 'c', 'a1');
  assert.equal(visibleRunError(state, 'c'), null);
  state = recordRunFailure(state, run('a1', 'c', T2));
  assert.equal(visibleRunError(state, 'c'), null);
  assert.equal(state.c.dismissed, true);
});

test('new higher-ranked failure after dismissal is visible; older one stays ignored', () => {
  let state = dismissRunError(recordRunFailure({}, run('a2', 'c', T2)), 'c', 'a2');
  state = recordRunFailure(state, run('a1', 'c', T1));
  assert.equal(state.c.runId, 'a2');
  assert.equal(visibleRunError(state, 'c'), null);
  state = recordRunFailure(state, run('a3', 'c', '2026-10-18T10:01:00.000000+00:00'));
  assert.equal(state.c.runId, 'a3');
  assert.equal(visibleRunError(state, 'c')?.runId, 'a3');
});

test('identical error text from a different run_id is a new visible notice', () => {
  let state = recordRunFailure({}, run('a1', 'c', T1, { error: 'same' }));
  state = dismissRunError(state, 'c', 'a1');
  state = recordRunFailure(state, run('a2', 'c', T2, { error: 'same' }));
  assert.equal(visibleRunError(state, 'c')?.runId, 'a2');
});

test('chats are isolated; dismissing one leaves the other', () => {
  let state = recordRunFailure({}, run('a1', 'A', T1));
  state = recordRunFailure(state, run('b1', 'B', T1));
  state = dismissRunError(state, 'A', 'a1');
  assert.equal(visibleRunError(state, 'A'), null);
  assert.equal(visibleRunError(state, 'B')?.runId, 'b1');
  assert.equal(visibleRunError(state, 'C'), null);
  assert.equal(visibleRunError(state, ''), null);
  assert.equal(visibleRunError(state, null), null);
  assert.equal(Object.keys(removeRunError(state, 'A')).join(), 'B');
  assert.equal(removeRunError(state, 'Z'), state);
});

test('summary: first non-empty line, collapsed, capped; JSON and empty handled', () => {
  assert.equal(summarizeRunError('\n\n  hello   world \nsecond'), 'hello world');
  assert.equal(summarizeRunError('{"a":1}\n...'), 'Run failed — open details');
  assert.equal(summarizeRunError('[1,2]'), 'Run failed — open details');
  assert.equal(summarizeRunError(''), 'Run failed');
  assert.equal(summarizeRunError('   \n  '), 'Run failed');
  assert.equal(summarizeRunError('x'.repeat(5000)).length, 200);
});

const visible = (state, chat) => isTransientErrorVisible(state, chat);

test('chat-scoped transient error is visible only in its chat', () => {
  const state = makeTransientError('boom', 'A');
  assert.equal(visible(state, 'A'), true);
  assert.equal(visible(state, 'B'), false);
});

test('global transient error is visible in every chat', () => {
  const state = makeTransientError('invalid');
  assert.equal(state.chatId, null);
  assert.equal(visible(state, 'A'), true);
  assert.equal(visible(state, 'B'), true);
  assert.equal(visible(state, ''), true);
});

test('chat A scoped error followed by a global error: second visible in B, no stale scope', () => {
  let state = makeTransientError('m1', 'A');
  assert.equal(visible(state, 'B'), false);
  state = makeTransientError('m2');
  assert.deepEqual(state, { message: 'm2', chatId: null });
  assert.equal(visible(state, 'B'), true);
});

test('clearing resets message and scope; empty message keeps no scope', () => {
  assert.deepEqual(EMPTY_TRANSIENT_ERROR, { message: '', chatId: null });
  assert.deepEqual(makeTransientError('', 'A'), EMPTY_TRANSIENT_ERROR);
  assert.equal(visible(EMPTY_TRANSIENT_ERROR, 'A'), false);
  assert.equal(visible(EMPTY_TRANSIENT_ERROR, null), false);
});

test('send-failure decision: terminal failed Run is not a transient error', () => {
  assert.equal(transientErrorForSendFailure('run failed', true, 'A'), null);
});

test('send-failure decision: cancelled, POST, upload, network errors stay transient, scoped to targetChatId', () => {
  assert.deepEqual(transientErrorForSendFailure('cancelled', false, 'A'), { message: 'cancelled', chatId: 'A' });
  assert.deepEqual(transientErrorForSendFailure('net', false, ''), { message: 'net', chatId: null });
  assert.deepEqual(transientErrorForSendFailure('net', false, null), { message: 'net', chatId: null });
});

test('async error from chat A after switching to B is not visible in B', () => {
  const late = transientErrorForSendFailure('late', false, 'A');
  assert.equal(visible(late, 'B'), false);
  assert.equal(visible(late, 'A'), true);
});

test('dismissing the displayed Run succeeds and is idempotent', () => {
  const state = recordRunFailure({}, run('a1', 'c', T1));
  const once = dismissRunError(state, 'c', 'a1');
  assert.equal(once.c.dismissed, true);
  assert.equal(dismissRunError(once, 'c', 'a1'), once);
});

test('stale X for R1 does not dismiss a newer R2, nor alter it', () => {
  const r1 = recordRunFailure({}, run('r1', 'c', T1));
  const r2 = recordRunFailure(r1, run('r2', 'c', T2));
  const after = dismissRunError(r2, 'c', 'r1');
  assert.equal(after, r2);
  assert.deepEqual(after.c, {
    runId: 'r2',
    chatId: 'c',
    message: 'err r2',
    completedAtMs: Date.parse(T2),
    dismissed: false,
  });
  assert.equal(visibleRunError(after, 'c')?.runId, 'r2');
});

test('stale X after R1 was already dismissed and R2 arrived leaves R2 visible', () => {
  let state = dismissRunError(recordRunFailure({}, run('r1', 'c', T1)), 'c', 'r1');
  state = recordRunFailure(state, run('r2', 'c', T2));
  state = dismissRunError(state, 'c', 'r1');
  assert.equal(visibleRunError(state, 'c')?.runId, 'r2');
});

test('dismissal in chat A cannot affect chat B, even with the same run_id string', () => {
  let state = recordRunFailure(recordRunFailure({}, run('x1', 'A', T1)), run('x1', 'B', T1));
  state = dismissRunError(state, 'A', 'x1');
  assert.equal(state.A.dismissed, true);
  assert.equal(state.B.dismissed, false);
  assert.equal(dismissRunError(state, 'Z', 'x1'), state);
});

function fakeDoc({ execResult = true, execThrows = false } = {}) {
  const log = { appended: [], removed: [], focused: 0, copied: [] };
  const area = { value: '', style: {}, setAttribute() {}, select() {} };
  const doc = {
    activeElement: { focus: () => (log.focused += 1) },
    body: {
      appendChild: (node) => log.appended.push(node),
      removeChild: (node) => log.removed.push(node),
    },
    createElement: () => area,
    execCommand: () => {
      if (execThrows) throw new Error('exec failed');
      log.copied.push(area.value);
      return execResult;
    },
  };
  return { doc, log, area };
}

const MULTILINE = 'line1\n  {"a": "' + 'x'.repeat(3000) + '"}\nline3';

test('copy: Clipboard API success uses no fallback and copies full text', async () => {
  const { doc, log } = fakeDoc();
  const written = [];
  const ok = await copyTextWithFallback(MULTILINE, { writeText: async (t) => written.push(t) }, doc);
  assert.equal(ok, true);
  assert.deepEqual(written, [MULTILINE]);
  assert.equal(log.appended.length, 0);
});

test('copy: Clipboard API unavailable falls back to textarea', async () => {
  for (const missing of [undefined, null, {}]) {
    const { doc, log } = fakeDoc();
    assert.equal(await copyTextWithFallback(MULTILINE, missing, doc), true);
    assert.deepEqual(log.copied, [MULTILINE]);
    assert.equal(log.removed.length, 1);
  }
});

test('copy: Clipboard API rejection (or sync throw) falls back to textarea', async () => {
  for (const writeText of [() => Promise.reject(new Error('denied')), () => { throw new Error('sync'); }]) {
    const { doc, log } = fakeDoc();
    assert.equal(await copyTextWithFallback(MULTILINE, { writeText }, doc), true);
    assert.deepEqual(log.copied, [MULTILINE]);
  }
});

test('copy: failure only when both mechanisms fail; textarea always removed, focus restored', async () => {
  for (const opts of [{ execResult: false }, { execThrows: true }]) {
    const { doc, log } = fakeDoc(opts);
    const ok = await copyTextWithFallback('t', { writeText: () => Promise.reject(new Error('no')) }, doc);
    assert.equal(ok, false);
    assert.equal(log.appended.length, 1);
    assert.equal(log.removed.length, 1);
    assert.equal(log.removed[0], log.appended[0]);
    assert.equal(log.focused, 1);
  }
});

test('copy: textarea cleanup also when appendChild throws', () => {
  const { doc, log } = fakeDoc();
  doc.body.appendChild = () => {
    throw new Error('no body');
  };
  assert.equal(copyTextViaTextarea('t', doc), false);
  assert.equal(log.removed.length, 0);
});
