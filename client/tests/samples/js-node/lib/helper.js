// A helper of the tests: its rejection comes from a timer, so the test's own file is in no frame of its stack.
export function later() {
  return new Promise((resolve, reject) => {
    setImmediate(() => reject(new Error("e2e-helper")));
  });
}
