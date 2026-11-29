// The integration tests of words: one passes, one fails with assert!'s own message.

#[test]
fn long_is_not_short() {
    assert!(!words::is_short("abcdef"));
}

#[test]
fn six_letters_are_short() {
    assert!(words::is_short("abcdef"), "abcdef should be short");
}
