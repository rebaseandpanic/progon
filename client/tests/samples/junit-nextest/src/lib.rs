pub fn add(a: i32, b: i32) -> i32 {
    a + b
}

pub fn divide(a: i32, b: i32) -> i32 {
    a / b
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn adds() {
        assert_eq!(add(1, 2), 3);
    }

    #[test]
    fn add_fails() {
        assert_eq!(add(1, 2), 4, "one plus two");
    }

    #[test]
    fn divides_by_zero() {
        divide(1, std::hint::black_box(0));
    }

    #[test]
    #[ignore = "not today"]
    fn ignored() {}

    #[test]
    fn flaky() {
        // Fails on the first attempt only: the marker survives into the retry.
        let marker = std::env::temp_dir().join("junit-nextest-flaky");
        if !marker.exists() {
            std::fs::write(&marker, b"").unwrap();
            panic!("first attempt");
        }
    }

    #[test]
    #[should_panic(expected = "divide by zero")]
    fn panics_as_expected() {
        divide(1, std::hint::black_box(0));
    }
}
