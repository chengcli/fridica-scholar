//! Shared command line for the Rust binary and the Python console script.
use anyhow::{Context, Result};
use clap::Parser;
use serde_json::to_string_pretty;
use std::io::{self, Write};

#[derive(Parser)]
#[command(
    name = "fridica-scholar",
    bin_name = "fridica-scholar",
    version,
    about = "Search research literature with NASA ADS and alphaXiv",
    after_help = "Set ADS_TOKEN or ALPHAXIV_TOKEN in the environment."
)]
enum Command {
    /// Search configured providers and merge duplicate results.
    Search {
        query: String,
        /// One of all, ads, or alphaxiv.
        #[arg(long, default_value = "all")]
        provider: String,
        #[arg(long, default_value_t = 10)]
        limit: usize,
    },
    /// Retrieve an ADS record by bibcode, DOI, or arXiv ID.
    Resolve { id: String },
    /// Find papers that cite this work in ADS.
    Citations {
        id: String,
        #[arg(long, default_value_t = 20)]
        limit: usize,
    },
    /// Find papers that this work cites in ADS.
    References {
        id: String,
        #[arg(long, default_value_t = 20)]
        limit: usize,
    },
    /// Export ADS records as a bibliography.
    Export {
        #[arg(required = true, value_name = "BIBCODE")]
        bibcodes: Vec<String>,
        #[arg(long, default_value = "bibtex")]
        format: String,
    },
    /// Invoke a provider tool directly. ADS library tools can modify your library.
    Call {
        provider: String,
        name: String,
        #[arg(value_name = "JSON_OBJECT")]
        arguments: String,
    },
}

async fn execute(command: Command) -> Result<String> {
    Ok(match command {
        Command::Search {
            query,
            provider,
            limit,
        } => to_string_pretty(&crate::search(&query, &provider, limit).await?)?,
        Command::Resolve { id } => to_string_pretty(&crate::resolve(&id).await?)?,
        Command::Citations { id, limit } => to_string_pretty(&crate::citations(&id, limit).await?)?,
        Command::References { id, limit } => {
            to_string_pretty(&crate::references(&id, limit).await?)?
        }
        Command::Export { bibcodes, format } => crate::export(&bibcodes, &format).await?,
        Command::Call {
            provider,
            name,
            arguments,
        } => {
            let args = serde_json::from_str(&arguments).context("invalid JSON arguments")?;
            to_string_pretty(&crate::call(&provider, &name, args).await?)?
        }
    })
}

fn dispatch(command: Command) -> Result<()> {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    let output = runtime.block_on(execute(command))?;
    let mut stdout = io::stdout().lock();
    stdout.write_all(output.as_bytes())?;
    if !output.ends_with('\n') {
        stdout.write_all(b"\n")?;
    }
    stdout.flush()?;
    Ok(())
}

/// Accept argv including the program name and return a status without exiting the host.
pub fn run(args: Vec<String>) -> i32 {
    let command = match Command::try_parse_from(args) {
        Ok(command) => command,
        Err(err) => {
            return if err.print().is_ok() {
                err.exit_code()
            } else {
                1
            }
        }
    };
    match dispatch(command) {
        Ok(()) => 0,
        Err(err) => {
            let _ = writeln!(io::stderr(), "fridica-scholar: {err:#}");
            1
        }
    }
}
