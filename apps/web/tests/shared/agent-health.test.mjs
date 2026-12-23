// Plan Reject Terminalization ADR SS8.5 / T17: an operator-rejected Plan is
// neither a failure nor a timeout in Agent Health, whichever source feeds it.
// Run with:  node --experimental-strip-types --test apps/web/tests/shared/agent-health.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';

import { buildAgentHealth, buildAgentHealthFromEventsOnly } from '../../src/agentHealth.ts';

const agent = { id: 'codex', selectable: true };
const readiness = { installed: true, authenticated: true };

const run = (extra) => ({
  agent_id: 'codex',
  status: 'completed',
  executor_cancelled: false,
  executor_interrupted_by_restart: false,
  executor_timed_out: false,
  ...extra,
});

// What the backend publishes for a rejected Plan (main.py CHAT_RUN_PLAN_REJECTED_EVENT_TYPE).
const planRejectedEvent = {
  subject_type: 'chat_run',
  event_type: 'plan_rejected',
  payload: { agent_id: 'codex', terminal_reason: 'plan_rejected', run_result: 'plan_rejected', reason: 'timeout' },
};

test('durable history: a plan_rejected Run (status completed) counts as no failure and no timeout', () => {
  const health = buildAgentHealth(agent, readiness, [], [run({ terminal_reason: 'plan_rejected', run_result: 'plan_rejected' })]);
  assert.equal(health.failures, 0);
  assert.equal(health.timeouts, 0);
  assert.equal(health.state, 'Ready');
});

test('durable history: many rejected Plans never degrade the agent', () => {
  const history = Array.from({ length: 5 }, () => run({ run_result: 'plan_rejected' }));
  const health = buildAgentHealth(agent, readiness, [], history);
  assert.deepEqual([health.failures, health.timeouts, health.state], [0, 0, 'Ready']);
});

test('durable history: a real failure next to rejected Plans is still counted exactly once', () => {
  const history = [run({ run_result: 'plan_rejected' }), run({ status: 'failed', run_result: 'failed' })];
  const health = buildAgentHealth(agent, readiness, [], history);
  assert.deepEqual([health.failures, health.state], [1, 'Warning']);
});

test('the plan_rejected event is neither a "failed" nor a "completed" event for the live projection', () => {
  const events = [planRejectedEvent];
  const live = buildAgentHealthFromEventsOnly(agent, readiness, events);
  assert.equal(live.failures, 0);
  assert.equal(live.timeouts, 0);  // even though its payload carries reason "timeout"
  assert.equal(live.state, 'Ready');
  const durable = buildAgentHealth(agent, readiness, events, null);
  assert.equal(durable.failures, 0);
  assert.equal(durable.timeouts, 0);
});

test('the same event stream with a genuine failed event is still counted (the filter is not blanket)', () => {
  const failed = { subject_type: 'chat_run', event_type: 'failed', payload: { agent_id: 'codex', reason: 'timeout' } };
  const live = buildAgentHealthFromEventsOnly(agent, readiness, [planRejectedEvent, failed]);
  assert.deepEqual([live.failures, live.timeouts], [1, 1]);
});
