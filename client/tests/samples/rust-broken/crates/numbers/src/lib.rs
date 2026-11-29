//! Does not compile, on purpose: line 5 assigns a string to an integer (E0308).

/// Never builds.
pub fn two() -> i32 {
    let value: i32 = "two";
    value
}
