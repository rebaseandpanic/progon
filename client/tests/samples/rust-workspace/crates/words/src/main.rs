//! The words binary: its unit tests have the same names as the library's.

fn main() {
    println!("{}", words::is_short("ab"));
}

#[cfg(test)]
mod tests {
    // The same path as a test of the words library, in another test binary.
    #[test]
    fn shared_name() {
        assert!(words::is_short("abcdef"), "bin-shared-name-marker");
    }
}
