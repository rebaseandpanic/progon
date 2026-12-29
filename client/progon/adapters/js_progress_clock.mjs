import { once } from 'node:events';

// Prefix console lines to distinguish them from ticks, without decoding the
// console or buffering an entire line. A tick cannot split a line in progress.
let atLineStart = true;
const timer = setInterval(() => {
  if (atLineStart && !process.stdout.writableNeedDrain) {
    process.stdout.write('T\n');
  }
}, 1000);

try {
  for await (const chunk of process.stdin) {
    const framed = Buffer.allocUnsafe(chunk.length * 2);
    let start = 0;
    let written = 0;
    while (start < chunk.length) {
      if (atLineStart) {
        framed[written++] = 76; // L
      }
      const newline = chunk.indexOf(10, start);
      const end = newline < 0 ? chunk.length : newline + 1;
      written += chunk.copy(framed, written, start, end);
      atLineStart = newline >= 0;
      start = end;
    }
    if (!process.stdout.write(framed.subarray(0, written))) {
      await once(process.stdout, 'drain');
    }
  }
  if (!atLineStart) {
    process.stdout.write('\n');
  }
} finally {
  clearInterval(timer);
}
