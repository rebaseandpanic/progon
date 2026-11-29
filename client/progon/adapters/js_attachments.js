// progon: copies the attachments of failed attempts a Playwright JSON report names (traces, screenshots) into the
// run's results, and lists them: <path in the run>\t<path under the results' attachments directory>.
// node js_attachments.js <report.json> <attachments directory> <table>
const fs = require("node:fs");
const path = require("node:path");

const [report, target, table] = process.argv.slice(2);
const rows = [];
const seen = new Set();

function walk(suite) {
  for (const spec of suite.specs || []) {
    for (const test of spec.tests || []) {
      for (const result of test.results || []) {
        if (result.status === "passed" || result.status === "skipped") continue;
        for (const attachment of result.attachments || []) {
          const source = attachment.path;
          if (!source || seen.has(source) || !fs.existsSync(source)) continue;
          seen.add(source);
          const relative = path.relative(process.cwd(), source);
          const copied = relative.startsWith("..") ? path.join("outside", path.basename(source) + "-" + rows.length)
            : relative;
          try {
            fs.mkdirSync(path.dirname(path.join(target, copied)), { recursive: true });
            fs.copyFileSync(source, path.join(target, copied));
            rows.push(source + "\t" + copied);
          } catch (error) {
            process.stderr.write("progon: attachment " + source + " not copied: " + error.message + "\n");
          }
        }
      }
    }
  }
  for (const child of suite.suites || []) walk(child);
}

for (const suite of JSON.parse(fs.readFileSync(report, "utf8")).suites || []) walk(suite);
fs.writeFileSync(table, rows.map((row) => row + "\n").join(""));
