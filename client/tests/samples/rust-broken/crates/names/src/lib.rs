//! Does not compile either, on its own: line 5 uses a name that is not declared (E0425).

/// Never builds.
pub fn greeting() -> String {
    format!("hello {}", undeclared_name)
}
