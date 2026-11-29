// progon's reporter for the Node test runner (--test-reporter), on stdout next to the JUnit report. From the events
// of execution (test:dequeue, test:complete: in the order tests run, files in parallel), one line per finished test:
//   PROGON-NODE <pass|fail|skip|todo> <file>\t<describe and parent test names> > <name>
// a describe or a test with subtests is no test of its own (its subtests are), unless it failed by itself (a hook of
// it threw: `after`, `before`), which is
//   PROGON-NODE fail <file>\t<its path>\t<hook>\t<line>
// where <line> is the line of that file in the error's stack ("-" when there is none). A file's own entry (Node
// reports each file it ran as a test named for the file) is
//   PROGON-NODE file-<pass|fail> <file>
// for a file none of whose tests ran (nothing matched the selection, or it did not load: a file whose tests ran gets
// no such line). The first lines of a failure's error follow it (`  > `), then the tests' own output, and Node's closing
// counts.
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = process.cwd();
const known = new Map(); // file + testId -> { name, parentId, children }
const ran = new Set(); // the files a test of which finished (in the file's own process)

function local(file) {
  if (!file) return "";
  return file.startsWith("file://") ? fileURLToPath(file) : file;
}

function relative(file) {
  const absolute = local(file);
  return absolute ? path.relative(ROOT, absolute) || absolute : "(unknown)";
}

function key(data, id) {
  return `${data.file}\0${id}`;
}

function pathOf(data) {
  const names = [data.name];
  let parent = data.parentId;
  while (parent !== undefined) {
    const entry = known.get(key(data, parent));
    if (!entry || entry.file) break; // a file's own entry is no name of the path
    names.unshift(entry.name);
    parent = entry.parentId;
  }
  return names.join(" > ");
}

function errorOf(details) {
  const error = details && details.error;
  return error && error.cause !== undefined ? error.cause : error;
}

function errorLines(details) {
  const cause = errorOf(details);
  const text = cause instanceof Error ? `${cause.message}` : String(cause ?? "");
  return text.split("\n").filter((line) => line.trim() !== "").slice(0, 3).map((line) => `  > ${line}\n`).join("");
}

function lineIn(details, file) {
  const cause = errorOf(details);
  const stack = cause instanceof Error && typeof cause.stack === "string" ? cause.stack : "";
  const wanted = local(file);
  for (const raw of stack.split("\n")) {
    const frame = /\(?((?:file:\/\/)?\/[^()]*?):(\d+):\d+\)?\s*$/.exec(raw.trim());
    if (frame && raw.trim().startsWith("at ") && local(frame[1].startsWith("file://") ? frame[1] : frame[1]) === wanted) {
      return frame[2];
    }
  }
  return "-";
}

function isFileEntry(data) {
  // Node runs each file as a test named for its path (relative to the current directory), at the top
  return data.nesting === 0 && data.file && data.name === path.relative(ROOT, local(data.file));
}

export default async function* progonReporter(source) {
  for await (const event of source) {
    const data = event.data || {};
    switch (event.type) {
      case "test:dequeue": {
        known.set(key(data, data.testId), { name: data.name, parentId: data.parentId, children: 0,
                                            file: isFileEntry(data) });
        const parent = known.get(key(data, data.parentId));
        if (parent) parent.children += 1;
        break;
      }
      case "test:complete": {
        const entry = known.get(key(data, data.testId)) || { children: 0, file: isFileEntry(data) };
        const failed = !data.details || data.details.passed === false;
        const failureType = (errorOf(data.details) && data.details.error.failureType) || "";
        if (entry.file || isFileEntry(data)) {
          if (ran.has(local(data.file))) break; // its tests count; it failed for them
          yield `PROGON-NODE file-${failed ? "fail" : "pass"} ${relative(data.file)}\n`;
          if (failed) yield errorLines(data.details);
          break;
        }
        ran.add(local(data.file));
        const container = entry.children > 0 || (data.details && data.details.type === "suite");
        if (container) {
          // its subtests count; it counts by itself only for a failure of its own (a hook of it that threw)
          if (failed && data.details && data.details.error && data.details.error.failureType !== "subtestsFailed") {
            yield `PROGON-NODE fail ${relative(data.file)}\t${pathOf(data)}\t${failureType || "-"}\t${lineIn(data.details, data.file)}\n`;
            yield errorLines(data.details);
          }
          break;
        }
        const outcome = data.todo !== undefined ? "todo" : data.skip !== undefined ? "skip" : failed ? "fail" : "pass";
        yield `PROGON-NODE ${outcome} ${relative(data.file)}\t${pathOf(data)}\n`;
        if (outcome === "fail") yield errorLines(data.details);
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
