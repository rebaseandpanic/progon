//! A crate that does not compile, on purpose: line 5 assigns a string to an integer (E0308).

/// Never builds.
pub fn two() -> i32 {
    let value: i32 = "two";
    value
}

#[cfg(test)]
mod tests {
    #[test]
    fn two() {
        assert_eq!(super::two(), 2);
    }
}
