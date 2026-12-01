export function clamp(v, lo, hi) {
  if (v < lo) {
    return lo;
  }
  if (v > hi) {
    return hi;
  }
  return v;
}

export function sign(v) {
  if (v > 0) {
    return 1;
  }
  if (v < 0) {
    return -1;
  }
  return 0;
}

// The fault of this sample: probe's mutants make the "probe" test kill its own test process with SIGKILL.
export function probe(n) {
  return n + 1;
}
