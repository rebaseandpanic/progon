//! Words for the progon Rust sample.

/// Whether a word is short.
///
/// ```
/// assert!(words::is_short("ab"));
/// ```
pub fn is_short(text: &str) -> bool {
    text.len() < 4
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn short() {
        assert!(is_short("ab"));
    }

    // The same name as a test of calc: a filterset tells them apart by package.
    #[test]
    fn shared_name() {
        assert!(is_short("abcde"), "shared-name-marker");
    }

    // A test of words that fails in calc's code.
    #[test]
    fn length_is_positive() {
        calc::checks::must_be_positive("".len() as i32);
    }
}
