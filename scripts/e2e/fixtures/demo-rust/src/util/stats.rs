//! Frequency summary type for the demo's counting helper.

/// Running tally produced by `word_counts`.
pub struct Stats {
    pub words: u32,
}

impl Stats {
    /// A zeroed tally.
    pub fn new() -> Self {
        Stats { words: 0 }
    }
}
