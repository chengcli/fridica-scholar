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
