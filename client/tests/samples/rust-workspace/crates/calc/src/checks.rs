//! A helper the tests call: its panic is in this file, not in the test.

/// Panics unless `v` is positive.
pub fn must_be_positive(v: i32) {
    if v <= 0 {
        panic!("not positive: {v}");
    }
}
