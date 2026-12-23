// Frontend state logic for the Chat Console (ADR SS10/SS21). Run with:
//   node --experimental-strip-types --test apps/web/tests/shared/chat-console-protocol.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';

import {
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
} from '../../src/chatConsoleProtocol.ts';

const parse = (value) => parseConsoleFrame(JSON.stringify(value));

test('frames are validated; unknown or malformed frames are ignored, never trusted', () => {
  assert.equal(parseConsoleFrame('not json'), null);
  assert.equal(parseConsoleFrame('[]'), null);
  assert.equal(parse({ type: 'mystery' }), null);
  assert.equal(parse({ type: 'output', data: 5 }), null);
  assert.equal(parse({ type: 'state', state: 'bogus' }), null);
  assert.deepEqual(parse({ type: 'state', state: 'live', reason: null, invocation: 2, turn_kind: 'peo_resume' }), {
    type: 'state',
    state: 'live',
    reason: null,
    invocation: 2,
    turnKind: 'peo_resume',
  });
  assert.deepEqual(parse({ type: 'snapshot', seq: 4, data: 'YQ==', truncated: true }), {
    type: 'snapshot',
    seq: 4,
    data: 'YQ==',
    truncated: true,
  });
  assert.deepEqual(parse({ type: 'overflow' }), { type: 'overflow' });
});

test('bytes are decoded incrementally-safe (raw bytes, not text) so multibyte characters survive chunking', () => {
  const euro = new TextEncoder().encode('€'); // 3 bytes
  const first = decodeBase64Bytes(btoa(String.fromCharCode(euro[0], euro[1])));
  const second = decodeBase64Bytes(btoa(String.fromCharCode(euro[2])));
  const joined = new Uint8Array([...first, ...second]);
  assert.equal(new TextDecoder().decode(joined), '€');
});

test('view model follows the server: live -> paused -> live (next invocation) -> retained', () => {
  let view = initialConsoleViewState;
  assert.equal(view.phase, 'connecting');
  view = reduceConsoleView(view, parse({ type: 'state', state: 'live', reason: null, invocation: 1, turn_kind: 'initial' }));
  assert.equal(view.phase, 'live');
  view = reduceConsoleView(view, parse({ type: 'output', seq: 1, data: 'YQ==' }));
  assert.equal(view.hasOutput, true);
  view = reduceConsoleView(view, parse({ type: 'state', state: 'paused', reason: 'invocation_ended', invocation: 1 }));
  assert.equal(view.phase, 'paused');
  assert.match(describePhase(view), /approval/);
  view = reduceConsoleView(view, parse({ type: 'state', state: 'live', reason: null, invocation: 2, turn_kind: 'peo_resume' }));
  assert.equal(view.phase, 'live');
  assert.equal(describePhase(view), 'Live · invocation 2');
  view = reduceConsoleView(view, parse({ type: 'state', state: 'closed', reason: 'run_terminal', invocation: 2 }));
  view = reduceConsoleView(view, parse({ type: 'end', reason: 'run_terminal' }));
  assert.equal(view.phase, 'retained');
  assert.equal(view.hasOutput, true);
});

test('unavailable and overflow are reported simply and accurately', () => {
  const unavailable = reduceConsoleView(initialConsoleViewState, parse({ type: 'unavailable', reason: 'headless_run' }));
  assert.equal(unavailable.phase, 'unavailable');
  assert.match(describePhase(unavailable), /headless/);
  const overflow = reduceConsoleView(initialConsoleViewState, parse({ type: 'overflow' }));
  assert.equal(overflow.phase, 'reconnecting');
});

test('only snapshot and output frames write terminal bytes; nothing the client does produces a frame', () => {
  assert.equal(frameWritesBytes(parse({ type: 'output', data: 'YQ==' })), true);
  assert.equal(frameWritesBytes(parse({ type: 'snapshot', data: 'YQ==' })), true);
  assert.equal(frameWritesBytes(parse({ type: 'state', state: 'live' })), false);
  assert.equal(frameWritesBytes(parse({ type: 'end' })), false);
});

test('reconnect policy: retried with bounded back-off, never after a terminal answer', () => {
  assert.equal(shouldReconnect('live', false, 0), true);
  assert.equal(shouldReconnect('paused', false, 7), true);
  assert.equal(shouldReconnect('live', false, 8), false);
  assert.equal(shouldReconnect('live', true, 0), false);
  assert.equal(shouldReconnect('unavailable', false, 0), false);
  assert.equal(shouldReconnect('retained', false, 0), false);
  assert.equal(shouldReconnect('ended', false, 0), false);
  assert.equal(shouldReconnect('reconnecting', false, 0), true);
  assert.deepEqual([0, 1, 2, 5, 9].map(reconnectDelayMs), [500, 1000, 2000, 8000, 8000]);
});

test('socket URL is the Run-bound read-only route scoped to the Workspace', () => {
  assert.equal(
    consoleSocketUrl({ protocol: 'https:', host: 'example.test' }, 'run/1', 'p 1', 'w-1'),
    'wss://example.test/ws/chat-runs/run%2F1/console?project_id=p+1&workspace_id=w-1',
  );
  assert.match(consoleSocketUrl({ protocol: 'http:', host: 'localhost' }, 'r', 'p', 'w'), /^ws:\/\/localhost\//);
});

test('the presented Run is the active one, else the newest Run that has a Console', () => {
  const runs = [
    { run_id: 'newest-headless', console: { state: 'unavailable', reason: 'headless_run' } },
    { run_id: 'native-retained', console: { state: 'retained' } },
    { run_id: 'older-native', console: { state: 'retained' } },
  ];
  assert.equal(pickConsoleRun(runs).run_id, 'native-retained');
  assert.equal(pickConsoleRun([{ run_id: 'x', console: { state: 'unavailable' } }, { run_id: 'y' }]), null);
  assert.equal(pickConsoleRun([]), null);
});

test('runs are presented newest first and the geometry matches the fixed provider PTY', async () => {
  const { CONSOLE_PTY_COLS, CONSOLE_PTY_ROWS, sortRunsNewestFirst } = await import('../../src/chatConsoleProtocol.ts');
  assert.deepEqual(
    sortRunsNewestFirst([
      { run_id: 'a', created_at: '2026-01-01T00:00:00+00:00' },
      { run_id: 'c', created_at: '2026-03-01T00:00:00+00:00' },
      { run_id: 'b', created_at: '2026-02-01T00:00:00+00:00' },
    ]).map((run) => run.run_id),
    ['c', 'b', 'a'],
  );
  assert.deepEqual([CONSOLE_PTY_COLS, CONSOLE_PTY_ROWS], [140, 36]);
});
