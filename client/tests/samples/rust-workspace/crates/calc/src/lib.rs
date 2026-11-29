//! Arithmetic for the progon Rust sample: each test's outcome is part of the design.

pub mod checks;

/// Adds two numbers.
///
/// ```
/// assert_eq!(calc::add(2, 3), 5);
/// ```
pub fn add(a: i32, b: i32) -> i32 {
    a + b
}

/// Halves a number; this doctest fails on purpose.
///
/// ```
/// assert_eq!(calc::half(4), 3);
/// ```
pub fn half(v: i32) -> i32 {
    v / 2
}

/// The error a test returns instead of panicking.
#[derive(Debug)]
pub struct Marker(pub &'static str);

#[cfg(test)]
mod tests {
    use super::*;

    // A test the macro writes: its body is the block given where the macro is used.
    macro_rules! case {
        ($name:ident, $body:block) => {
            #[test]
            fn $name() $body
        };
    }

    // Runs a future that never waits to its end: enough for an async test without a runtime.
    fn block_on<F: std::future::Future>(future: F) -> F::Output {
        use std::task::{Context, Poll, RawWaker, RawWakerVTable, Waker};
        fn raw() -> RawWaker {
            RawWaker::new(std::ptr::null(), &VTABLE)
        }
        static VTABLE: RawWakerVTable = RawWakerVTable::new(|_| raw(), |_| {}, |_| {}, |_| {});
        let waker = unsafe { Waker::from_raw(raw()) };
        let mut future = std::pin::pin!(future);
        loop {
            if let Poll::Ready(value) = future.as_mut().poll(&mut Context::from_waker(&waker)) {
                return value;
            }
        }
    }

    // The marker of the first attempt, in this run's own target directory: both attempts of one run see it.
    fn marker(name: &str) -> std::path::PathBuf {
        let dir = std::env::var_os("CARGO_TARGET_DIR").map(std::path::PathBuf::from).unwrap_or_else(std::env::temp_dir);
        dir.join(format!("progon-sample-{name}"))
    }

    #[test]
    fn adds() {
        assert_eq!(add(2, 3), 5);
    }

    #[test]
    fn adds_wrong() {
        assert_eq!(add(2, 2), 5);
    }

    #[test]
    fn explodes() {
        panic!("calc exploded");
    }

    #[test]
    fn helper_panics() {
        checks::must_be_positive(-1);
    }

    #[test]
    fn returns_err() -> Result<(), Marker> {
        Err(Marker("returns-err-marker"))
    }

    #[test]
    fn shared_name() {
        assert_eq!(half(8), 4);
    }

    #[test]
    #[ignore = "needs a network"]
    fn ignored_with_reason() {}

    #[test]
    fn flaky() {
        let first = marker("flaky");
        if first.exists() {
            std::fs::remove_file(&first).unwrap();
        } else {
            std::fs::write(&first, b"first attempt").unwrap();
            panic!("first attempt fails");
        }
    }

    #[test]
    fn always_fails() {
        panic!("fails on every attempt");
    }

    case!(macro_made, {
        panic!("from the macro's block");
    });

    #[test]
    fn async_panics() {
        block_on(async {
            let value = std::future::ready(1).await;
            assert!(value > 1, "after await: {value}");
        });
    }
}
