//! Demo crate root: modules, use trees, re-exports.

mod util;

pub use crate::util::stats::Stats as Summary;

use std::collections::HashMap;
use serde::{Serialize, Deserialize};
use crate::util::greet::greeting;

/// Top-level configuration record.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Config {
    pub name: String,
    pub retries: u32,
}

/// Build the greeting line for a config.
pub fn announce(config: &Config) -> String {
    let line = greeting(&config.name);
    format!("{line} (retries={})", config.retries)
}

/// Count word frequencies; exercises std collections + local modules.
pub fn word_counts(text: &str) -> HashMap<String, u32> {
    let mut counts = HashMap::new();
    for word in text.split_whitespace() {
        *counts.entry(word.to_string()).or_insert(0) += 1;
    }
    counts
}

impl Config {
    /// Default config for the demo binary.
    pub fn demo() -> Self {
        Config {
            name: String::from("demo"),
            retries: 3,
        }
    }

    fn backoff(&self) -> u32 {
        self.retries * 2
    }
}

/// Trait with a default method; exercises trait extraction.
pub trait Runnable {
    fn run(&self) -> bool;

    fn label(&self) -> String {
        String::from("runnable")
    }
}

impl Runnable for Config {
    fn run(&self) -> bool {
        self.retries > 0
    }
}

pub const MAX_RETRIES: u32 = 10;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn announce_mentions_retries() {
        let config = Config::demo();
        assert!(announce(&config).contains("retries=3"));
    }
}
