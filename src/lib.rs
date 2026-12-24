//! Standalone access to NASA ADS and alphaXiv. No database or agent required.
pub const LITERATURE_INSTRUCTIONS: &str = include_str!("literature.txt");

#[cfg(feature = "alphaxiv")]
pub mod alphaxiv;
#[cfg(feature = "scix")]
pub mod scix;

#[cfg(feature = "sdk")]
mod sdk;
#[cfg(feature = "sdk")]
pub use sdk::{call, citations, export, references, resolve, search, Paper, SearchResults};

#[cfg(feature = "cli")]
pub mod cli;

#[cfg(feature = "server")]
pub mod knowledge;

#[cfg(any(feature = "sdk", feature = "server"))]
fn arxiv_id(id: &str) -> Option<String> {
    use regex::Regex;
    use std::sync::LazyLock;
    static ID: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r"(?i)^(?:arxiv:|10\.48550/arxiv\.)?([0-9]{4}\.[0-9]{4,5}|[a-z.-]+/[0-9]{7})(?:v[0-9]+)?$"
    ).unwrap()
    });
    ID.captures(id.trim()).map(|c| c[1].to_ascii_lowercase())
}
