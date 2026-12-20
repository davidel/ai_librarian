//! Greeting helper: the crate's one cross-module call target.

/// Render a greeting line for `name`.
pub fn greeting(name: &str) -> String {
    format!("hello, {name}")
}
