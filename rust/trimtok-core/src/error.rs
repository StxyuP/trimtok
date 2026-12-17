//! The single error type crossing `trimtok-core`'s API.
//!
//! Fail-open is the adapter's job: core returns `Result<T, TtError>` and the
//! pyo3 adapter decides what a Python caller sees (the original TimeoutError
//! for `Deadline`, ValueError for `BadInput`, OSError for `Io`) or that the
//! payload ships verbatim.

use std::fmt;

#[derive(Debug)]
pub enum TtError {
    /// The caller's deadline fired (Python `TimeoutError`).
    Deadline,
    /// The caller passed something the core cannot accept.
    BadInput(&'static str),
    /// Filesystem failure.
    Io(std::io::Error),
}

impl fmt::Display for TtError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            TtError::Deadline => write!(f, "deadline exceeded"),
            TtError::BadInput(m) => write!(f, "bad input: {}", m),
            TtError::Io(e) => write!(f, "io error: {}", e),
        }
    }
}

impl std::error::Error for TtError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            TtError::Io(e) => Some(e),
            _ => None,
        }
    }
}

impl From<std::io::Error> for TtError {
    fn from(e: std::io::Error) -> Self {
        TtError::Io(e)
    }
}
