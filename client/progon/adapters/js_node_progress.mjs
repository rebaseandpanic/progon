// progon's reporter for the Node test runner (--test-reporter). It writes two things.
//
// The records, JSON lines appended to $PROGON_NODE_RECORDS, from which progon builds the run's tests:
//   {"kind": "test", "entry", "id", "reason", "parent", "file", "name", "type": "test"|"suite", "outcome", "failureType",
//    "message", "note" (the runner's words around it), "stack", "line"}      a test or describe of a file's process, when it completes (`entry` is the file
//                                     Node runs it in, `file` the one that defines it: a helper may register it)
//   {"kind": "entry", "file", "passed"}    the entry Node's own process makes for each file it runs
//   {"kind": "own", "entry", "file", "failureType", "message", "stack", "line"}
//                                     a file's own failure (its top-level `after` threw): it belongs to no test
//   {"kind": "file-summary", "entry", "counts"}   a file's process ended and said what it ran
//   {"kind": "summary", "counts", "success", "records": how many of each kind came before it, "node": its version}
//                                     the run ended
// Node tells its own entries apart: only theirs have no `entryFile`. Recording never changes the run: once a record
// cannot be written, no more are, and the run has no "summary" record.
//
// On stdout, for the live progress, one line per finished test:
//   PROGON-NODE <pass|fail|skip|todo> <file>\t<describe and parent test names> > <name>
// a describe or a parent test failing by itself (a hook of it threw):
//   PROGON-NODE fail <file>\t<its path>\t<hook>\t<line>
// and a file none of whose tests ran (nothing matched, or it did not load):
//   PROGON-NODE file-<pass|fail> <file>
// The first lines of a failure's error follow it (`  > `), then the tests' own output.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = process.cwd();
const RECORDS = process.env.PROGON_NODE_RECORDS || "";
let broken = !RECORDS;
const known = new Map(); // entry + testId -> { name, parentId, children }
const ran = new Set(); // the entries a test of which finished

const written = { test: 0, entry: 0, own: 0, "file-summary": 0 }; // the records of each kind written so far

function record(value) {
  if (broken) return;
  try {
    fs.appendFileSync(RECORDS, JSON.stringify(value) + "\n");
    if (value.kind in written) written[value.kind] += 1;
  } catch {
    broken = true;
  }
}

function local(file) {
  if (!file) return "";
  return file.startsWith("file://") ? fileURLToPath(file) : file;
}

function relative(file) {
  const absolute = local(file);
  return absolute ? path.relative(ROOT, absolute) || absolute : "(unknown)";
}

function key(data, id) {
  return `${local(data.entryFile)}\0${id}`;
}

function pathOf(data) {
  const names = [data.name];
  let parent = data.parentId;
  while (parent !== undefined && parent !== 0) {
    const entry = known.get(key(data, parent));
    if (!entry) break;
    names.unshift(entry.name);
    parent = entry.parentId;
  }
  return names.join(" > ");
}

function errorOf(details) {
  const error = details && details.error;
  return error && error.cause !== undefined ? error.cause : error;
}

function messageOf(details) {
  const cause = errorOf(details);
  if (cause === undefined || cause === null) return "";
  return cause instanceof Error ? `${cause.name && !String(cause.message).startsWith(cause.name) ? cause.name + ": " : ""}${cause.message}` : String(cause);
}

function noteOf(details) {
  // the runner's own words around a cause: "failed running beforeEach hook"
  const error = details && details.error;
  return error && error.cause !== undefined && typeof error.message === "string" ? error.message : "";
}

function stackOf(details) {
  const cause = errorOf(details);
  return cause instanceof Error && typeof cause.stack === "string" ? cause.stack : "";
}

function errorLines(details) {
  return messageOf(details).split("\n").filter((line) => line.trim() !== "").slice(0, 3)
    .map((line) => `  > ${line}\n`).join("");
}

// a frame's place: `at f (/path/to/file.js:8:4)` or `at /path/to/file.js:8:4`; the path may hold spaces and
// parentheses, its line and column end it
const FRAME_RE = /^at (?:.*? \()?((?:file:\/\/)?\/.+?):(\d+):(\d+)\)?$/;

function lineIn(stack, files) {
  const wanted = files.map(local);
  for (const raw of stack.split("\n")) {
    const frame = FRAME_RE.exec(raw.trim());
    if (frame && wanted.includes(local(frame[1]))) return Number(frame[2]);
  }
  return null;
}

export default async function* progonReporter(source) {
  for await (const event of source) {
    const data = event.data || {};
    const entry = local(data.entryFile);
    switch (event.type) {
      case "test:dequeue": {
        if (!entry) break; // Node's own entry for a file
        known.set(key(data, data.testId), { name: data.name, parentId: data.parentId, children: 0 });
        const parent = known.get(key(data, data.parentId));
        if (parent) parent.children += 1;
        break;
      }
      case "test:complete": {
        const failed = !data.details || data.details.passed === false;
        const failureType = (data.details && data.details.error && data.details.error.failureType) || "";
        if (!entry) {
          // Node's own entry for a file: its outcome is its process's
          record({ kind: "entry", file: local(data.file), passed: !failed });
          if (!ran.has(local(data.file))) {
            yield `PROGON-NODE file-${failed ? "fail" : "pass"} ${relative(data.file)}\n`;
            if (failed) yield errorLines(data.details);
          }
          break;
        }
        ran.add(entry);
        const own = known.get(key(data, data.testId)) || { children: 0 };
        const type = data.details && data.details.type === "suite" ? "suite" : "test";
        const outcome = data.todo !== undefined ? "todo" : data.skip !== undefined ? "skip" : failed ? "fail" : "pass";
        const stack = failed ? stackOf(data.details) : "";
        const line = failed ? lineIn(stack, [data.file, entry]) : null;
        // a skip's or todo's reason: Node gives the string, or true without one
        const reason = typeof data.skip === "string" ? data.skip : typeof data.todo === "string" ? data.todo : "";
        record({ kind: "test", entry, id: data.testId, reason, parent: data.parentId || null, file: local(data.file),
                 name: data.name, type, children: own.children, outcome, failureType: failed ? failureType : "",
                 message: failed ? messageOf(data.details) : "", note: failed ? noteOf(data.details) : "", stack, line: line ?? data.line ?? null });
        if (own.children > 0 || type === "suite") {
          // its subtests count; it counts by itself only for a failure of its own (a hook of it that threw)
          if (failed && failureType !== "subtestsFailed") {
            yield `PROGON-NODE fail ${relative(entry)}\t${pathOf(data)}\t${failureType || "-"}\t${line ?? "-"}\n`;
            yield errorLines(data.details);
          }
          break;
        }
        yield `PROGON-NODE ${outcome} ${relative(entry)}\t${pathOf(data)}\n`;
        if (outcome === "fail") yield errorLines(data.details);
        break;
      }
      case "test:fail": {
        // a file's own failure (its top-level `after` threw) comes only as this event, without a test id
        if (entry && data.testId === undefined) {
          const stack = stackOf(data.details);
          const failureType = (data.details && data.details.error && data.details.error.failureType) || "";
          const line = lineIn(stack, [data.file, entry]);
          record({ kind: "own", entry, file: local(data.file), failureType, message: messageOf(data.details),
                   note: noteOf(data.details), stack, line });
          yield `PROGON-NODE fail ${relative(entry)}\t(file)\t${failureType || "-"}\t${line ?? "-"}\n`;
          yield errorLines(data.details);
        }
        break;
      }
      case "test:summary":
        if (data.file !== undefined) record({ kind: "file-summary", entry: local(data.entryFile || data.file),
                                              counts: data.counts });
        else record({ kind: "summary", counts: data.counts, success: data.success, records: { ...written },
                      node: process.version });
        break;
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
