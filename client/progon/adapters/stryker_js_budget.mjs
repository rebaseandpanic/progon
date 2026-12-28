import { realpathSync, writeFileSync } from 'node:fs';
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
    if (!(projected > timeout)) {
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
      parts: Math.ceil(projected / (timeout * Number(process.env.PROGON_STRYKER_TARGET_FILL))),
      mutants,
    }));
    process.exit(0);
  }
}

export const strykerPlugins = [
  declareClassPlugin(PluginKind.Reporter, 'progon-budget', BudgetReporter),
];
