// Run by progon before StrykerJS with the kept incremental file: drop the mutants that survived or had no
// coverage, so Stryker tests them again. Stryker reuses a verdict when only the tests changed, which leaves a
// survivor "Survived" after the test that kills it was added (observed with StrykerJS 10.0.0, static mutants).
// Killed and other results stay: a killing test that disappeared is still noticed by Stryker.
const fs = require("fs");
const file = process.argv[2];
let report;
try {
  report = JSON.parse(fs.readFileSync(file, "utf8"));
} catch (error) {
  process.exit(0);
}
let dropped = 0;
for (const entry of Object.values(report.files || {})) {
  const mutants = entry.mutants || [];
  const kept = mutants.filter((m) => m.status !== "Survived" && m.status !== "NoCoverage");
  dropped += mutants.length - kept.length;
  entry.mutants = kept;
}
if (dropped > 0) {
  fs.writeFileSync(file, JSON.stringify(report));
  console.log("progon: " + dropped + " surviving mutant(s) of the kept state are tested again (StrykerJS reuses a "
    + "survivor's verdict when only the tests changed)");
}
