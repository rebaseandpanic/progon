// progon's reporter for the Node test runner (--test-reporter), on stdout next to the JUnit report: one line per
// finished test for the live progress,
//   PROGON-NODE <pass|fail|skip|todo> <file>\t<describe or parent test> > <name>
// (a describe is no test of its own; a file whose tests did not run is named for the file, as Node reports it), the
// first lines of a failure's error under it (`  > `), the tests' own output, and Node's closing counts.
import path from "node:path";

const ROOT = process.cwd();
const names = new Map();

function relative(file) {
  if (!file) return "(unknown)";
  const local = file.startsWith("file://") ? new URL(file).pathname : file;
  return path.relative(ROOT, local) || local;
}

function errorLines(error) {
  const cause = error && error.cause !== undefined ? error.cause : error;
  const text = cause instanceof Error ? `${cause.message}` : String(cause ?? "");
  return text.split("\n").filter((line) => line.trim() !== "").slice(0, 3).map((line) => `  > ${line}\n`).join("");
}

export default async function* progonReporter(source) {
  for await (const event of source) {
    const data = event.data || {};
    switch (event.type) {
      case "test:start":
        names.set(`${data.file}\0${data.testId}`, data.name);
        break;
      case "test:pass":
      case "test:fail": {
        if (data.details && data.details.type === "suite") break;
        const parent = data.parentId === undefined ? undefined : names.get(`${data.file}\0${data.parentId}`);
        const name = parent === undefined ? data.name : `${parent} > ${data.name}`;
        const outcome = data.todo !== undefined ? "todo" : data.skip !== undefined ? "skip"
          : event.type === "test:pass" ? "pass" : "fail";
        yield `PROGON-NODE ${outcome} ${relative(data.file)}\t${name}\n`;
        if (outcome === "fail") yield errorLines(data.details && data.details.error);
        break;
      }
      case "test:stdout":
      case "test:stderr":
        yield data.message.endsWith("\n") ? data.message : `${data.message}\n`;
        break;
      case "test:diagnostic":
        if (data.nesting === 0) yield `# ${data.message}\n`;
        break;
      default:
        break;
    }
  }
}
