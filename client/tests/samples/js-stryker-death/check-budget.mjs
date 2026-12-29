import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { strykerPlugins } from './budget-adapter/stryker_js_budget.mjs';

const BudgetReporter = strykerPlugins.find(({ name }) => name === 'progon-budget').injectableClass;

function runBudget(t, durations, overrides = {}, coveredBy = ['test']) {
  const output = join(mkdtempSync(join(tmpdir(), 'progon-budget-')), 'report.json');
  const options = { checkers: [], disableBail: true, testRunner: 'vitest', concurrency: 1, ...overrides };
  t.mock.method(Date, 'now', () => 1_100_000);
  t.mock.method(process, 'uptime', () => 1);
  const exit = t.mock.method(process, 'exit', () => {});
  process.env.PROGON_STRYKER_TIMEOUT = '200';
  process.env.PROGON_STRYKER_RUN_STARTED = '1000';
  process.env.PROGON_STRYKER_TARGET_FILL = '0.8';
  process.env.PROGON_STRYKER_BUDGET = output;
  // The optional timing write must not interfere with the budget decision when it fails.
  process.env.PROGON_STRYKER_TIMING = join(output, 'timing.json');
  const mutantPlans = durations.map((netTime, id) => ({
    plan: 'Run', netTime, mutant: { id: String(id), coveredBy }, runOptions: { testFilter: coveredBy },
  }));
  new BudgetReporter(options).onMutationTestingPlanReady({ mutantPlans });
  return {
    exit: exit.mock.calls.map(({ arguments: args }) => args),
    report: existsSync(output) ? JSON.parse(readFileSync(output, 'utf8')) : null,
  };
}

test('two workers can complete a 99-second projection with 100 seconds left', (t) => {
  assert.deepEqual(runBudget(t, [99_000, 99_000], { concurrency: 2 }), { exit: [], report: null });
});

test('bail with multiple covering tests cannot justify refusing the plan', (t) => {
  assert.deepEqual(runBudget(t, [130_000], { disableBail: false }, ['first', 'second']), { exit: [], report: null });
});

test('a configured checker can reduce the plan before testing', (t) => {
  assert.deepEqual(runBudget(t, [130_000], { checkers: ['typescript'] }), { exit: [], report: null });
});

test('zero-duration entries do not hide an oversized plan with single-test coverage and bail', (t) => {
  const { exit, report } = runBudget(t, [65_000, 0, 65_000], { disableBail: false });
  assert.deepEqual(exit, [[0]]);
  assert.equal(report.remaining, 100);
  assert.equal(report.projected, 130);
  assert.equal(report.count, 3);
  assert.equal(report.parts, 2);
  assert.deepEqual(report.mutants.map(({ status }) => status), ['Pending', 'Pending', 'Pending']);
});

test('one mutant over the remaining budget cannot be made to fit by splitting', (t) => {
  const { exit, report } = runBudget(t, [110_000, 0], { concurrency: 2 });
  assert.deepEqual(exit, [[0]]);
  assert.equal(report.projected, 110);
  assert.equal(report.parts, 0);
});

test('the mutation plan records its start and the completed report records its duration', (t) => {
  const timing = join(mkdtempSync(join(tmpdir(), 'progon-timing-')), 'timing.json');
  process.env.PROGON_STRYKER_RUN_STARTED = '1000';
  process.env.PROGON_STRYKER_TIMING = timing;
  t.mock.method(Date, 'now', () => 1_800_000);
  t.mock.method(process, 'uptime', () => 7);
  let now = 1234;
  t.mock.method(performance, 'now', () => now);
  const reporter = new BudgetReporter({});
  reporter.onMutationTestingPlanReady({ mutantPlans: [] });
  assert.deepEqual(JSON.parse(readFileSync(timing, 'utf8')), { setup: 800, started: 1800 });

  now += 525_000;
  reporter.onMutationTestReportReady();

  assert.deepEqual(JSON.parse(readFileSync(timing, 'utf8')), { setup: 800, execution: 525 });
});
