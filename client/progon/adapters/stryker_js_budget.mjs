import { realpathSync, renameSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const coreManifest = realpathSync(resolve('node_modules/@stryker-mutator/core/package.json'));
const require = createRequire(coreManifest);
const { commonTokens, declareClassPlugin, PluginKind } =
  await import(pathToFileURL(require.resolve('@stryker-mutator/api/plugin')));

class BudgetReporter {
  static inject = [commonTokens.options];

  constructor(options) {
    this.options = options;
  }

  onMutationTestingPlanReady({ mutantPlans }) {
    this.mutationStarted = performance.now();
    const mutationStartedAt = Date.now() / 1000;
    const started = Number(process.env.PROGON_STRYKER_RUN_STARTED);
    this.setup = started > 0 ? Math.max(mutationStartedAt - started, process.uptime()) : process.uptime();
    this.recordTiming({ started: mutationStartedAt });

    const pending = mutantPlans.filter(({ plan, runOptions }) =>
      plan === 'Run' && runOptions.testFilter?.length !== 0);
    if (!pending.length || pending.some(({ netTime }) => !Number.isFinite(netTime) || netTime < 0)) {
      return;
    }
    // A configured checker can discard work. With bail enabled, a multi-test runner can
    // also stop early on its first failed test. Neither gives a reliable pre-test refusal.
    if (this.options.checkers.length ||
        (!this.options.disableBail && this.options.testRunner !== 'command' &&
         pending.some(({ mutant, runOptions }) => mutant.coveredBy?.length !== 1 ||
           runOptions.testFilter?.length !== 1 || runOptions.testFilter[0] !== mutant.coveredBy[0]))) {
      return;
    }

    const total = pending.reduce((sum, { netTime }) => sum + netTime, 0) / 1000;
    const workers = Math.max(1, this.options.concurrency);
    const longest = pending.reduce((maximum, { netTime }) => Math.max(maximum, netTime), 0) / 1000;
    const projected = Math.max(total / workers, longest);
    const timeout = Number(process.env.PROGON_STRYKER_TIMEOUT);
    const remaining = Math.max(0, timeout - this.setup);
    if (!(projected > remaining)) {
      return;
    }

    // The reporter callback runs synchronously before Stryker schedules any mutant.
    // Its broadcaster catches exceptions, so exit after publishing the reason and the plan.
    const mutants = mutantPlans.map(({ plan, mutant }) => ({
      ...mutant,
      status: plan === 'Run' ? 'Pending' : mutant.status,
    }));
    writeFileSync(process.env.PROGON_STRYKER_BUDGET, JSON.stringify({
      count: pending.length,
      seconds: projected / pending.length,
      projected,
      rate: projected / pending.length,
      remaining,
      parts: longest > remaining ? 0 : Math.min(pending.length,
        Math.ceil(projected / (remaining * Number(process.env.PROGON_STRYKER_TARGET_FILL)))),
      mutants,
    }));
    process.exit(0);
  }

  onMutationTestReportReady() {
    if (this.mutationStarted === undefined) {
      return;
    }
    this.recordTiming({ execution: (performance.now() - this.mutationStarted) / 1000 });
  }

  recordTiming(timing) {
    const path = process.env.PROGON_STRYKER_TIMING;
    if (!path) {
      return;
    }
    try {
      writeFileSync(`${path}.tmp`, JSON.stringify({ setup: this.setup, ...timing }));
      renameSync(`${path}.tmp`, path);
    } catch {
      // Timing is optional; a write failure must not interfere with the test report.
    }
  }
}

export const strykerPlugins = [
  declareClassPlugin(PluginKind.Reporter, 'progon-budget', BudgetReporter),
];
