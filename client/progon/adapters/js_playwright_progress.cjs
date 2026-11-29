// progon's reporter for Playwright Test, next to its `list` and `json` reporters: one line per finished attempt, for
// the live progress,
//   PROGON-PW <pass|fail|skip>\t<test id>\t<file> [<project>]\t<describe > test>
// <pass|fail> is the attempt's outcome against what the test expects (test.fail(): a failure is a pass), <test id>
// tells each test of each project and each repeatEach copy apart, and a later attempt of the same id replaces an
// earlier one.
const path = require("node:path");

class ProgonLines {
  printsToStdio() {
    return false;
  }

  onTestEnd(test, result) {
    try {
      const kind = result.status === "skipped" ? "skip" : result.status === test.expectedStatus ? "pass" : "fail";
      const titles = [];
      let suite = test.parent;
      let project = "";
      let file = test.location && test.location.file ? path.relative(process.cwd(), test.location.file) : "";
      while (suite) {
        const type = typeof suite.type === "string" ? suite.type : "";
        if (type === "describe") titles.unshift(suite.title);
        if (type === "project") project = suite.title;
        suite = suite.parent;
      }
      titles.push(test.title);
      const name = titles.join(" > ").replace(/[\t\n]/g, " ");
      process.stdout.write(`PROGON-PW ${kind}\t${test.id}\t${file}${project ? ` [${project}]` : ""}\t${name}\n`);
    } catch {
      // a line that cannot be made is left out: the live progress only
    }
  }
}

module.exports = ProgonLines;
