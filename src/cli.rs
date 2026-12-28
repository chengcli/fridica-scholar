//! Shared command line for the Rust binary and the Python console script.
use anyhow::{Context, Result};
use clap::Parser;
use serde_json::to_string_pretty;
use std::io::{self, Write};

mod health;

#[derive(Parser)]
#[command(
    name = "fridica-scholar",
    bin_name = "fridica-scholar",
    version,
    about = "Discover research literature and manage a shared library",
    after_help = "For discovery, set ADS_TOKEN or ALPHAXIV_TOKEN in the environment."
)]
enum Command {
    /// Check SCHOLAR_URL with SCHOLAR_LIBRARY_TOKEN or SCHOLAR_TOKEN.
    Health,
    /// Server only. Manage the PostgreSQL database configured by SCHOLAR_DATABASE_URL.
    #[cfg(feature = "server")]
    Db {
        #[command(subcommand)]
        action: DbAction,
    },
    /// Run the knowledge API with SCHOLAR_TOKEN and optional SCHOLAR_ACCOUNTS.
    #[cfg(feature = "server")]
    Serve {
        /// Loopback only. Use an HTTPS reverse proxy or SSH tunnel for remote access.
        #[arg(long, default_value = "127.0.0.1:8710")]
        listen: std::net::SocketAddr,
        /// Verify migrations without DDL when using a restricted runtime role.
        #[arg(long)]
        skip_migrations: bool,
    },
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

#[cfg(feature = "server")]
#[derive(clap::Subcommand)]
enum DbAction {
    /// Apply pending embedded PostgreSQL migrations.
    Migrate,
    /// Drain pending title and identifier indexing jobs.
    Index,
    /// Check the trusted catalogue in a read-only snapshot and emit a JSON report.
    Integrity {
        /// Fail if any recorded domain differs from this earlier, clean report.
        #[arg(long, value_name = "REPORT.json")]
        compare: Option<std::path::PathBuf>,
    },
}

#[cfg(feature = "server")]
async fn connect_database() -> Result<crate::knowledge::Store> {
    let url = std::env::var("SCHOLAR_DATABASE_URL").context(
        "set SCHOLAR_DATABASE_URL on the server. For an existing library use SCHOLAR_URL and the health command",
    )?;
    crate::knowledge::Store::connect(&url)
        .await
        .map_err(|_| anyhow::anyhow!("cannot connect to Scholar PostgreSQL database"))
}

#[cfg(feature = "server")]
async fn database(skip_migrations: bool) -> Result<crate::knowledge::Store> {
    let db = connect_database().await?;
    if skip_migrations {
        db.check_schema().await?;
        return Ok(db);
    }
    db.migrate()
        .await
        .map_err(|_| anyhow::anyhow!("cannot apply Scholar migrations"))?;
    Ok(db)
}

async fn execute(command: Command) -> Result<String> {
    Ok(match command {
        Command::Health => health::check().await?,
        #[cfg(feature = "server")]
        Command::Db { action } => match action {
            DbAction::Integrity { compare } => {
                let baseline = compare
                    .map(std::fs::File::open)
                    .transpose()
                    .context("cannot open integrity baseline")?
                    .map(|file| serde_json::from_reader(io::BufReader::new(file)))
                    .transpose()
                    .map_err(|_| anyhow::anyhow!("invalid integrity baseline JSON"))?;
                let report = connect_database()
                    .await?
                    .integrity(baseline.as_ref())
                    .await?;
                let output = to_string_pretty(&report)?;
                if !report.ok {
                    write_output(&output)?;
                    anyhow::bail!("catalogue integrity violations or baseline differences");
                }
                output
            }
            DbAction::Migrate => {
                database(false).await?;
                "Database migrated".to_owned()
            }
            DbAction::Index => {
                let db = database(false).await?;
                let mut total = 0;
                loop {
                    let count = db.index_pending().await?;
                    total += count;
                    if count < 100 {
                        break;
                    }
                }
                format!("Indexed {total} papers")
            }
        },
        #[cfg(feature = "server")]
        Command::Serve {
            listen,
            skip_migrations,
        } => {
            anyhow::ensure!(
                listen.ip().is_loopback(),
                "use a loopback address behind HTTPS or an SSH tunnel"
            );
            let access = crate::knowledge::Access::new(
                std::env::var("SCHOLAR_TOKEN").context("set SCHOLAR_TOKEN")?,
                std::env::var("SCHOLAR_AGENT_TOKEN").ok(),
            )?;
            let access = match std::env::var_os("SCHOLAR_CONTENT_GRANTS") {
                Some(value) => {
                    access.with_content_grants(value.to_str().context("invalid content grants")?)?
                }
                None => access,
            };
            let db = database(skip_migrations).await?;
            let access = match std::env::var_os("SCHOLAR_ACCOUNTS") {
                Some(value) => {
                    access
                        .with_accounts(&db, value.to_str().context("invalid account config")?)
                        .await?
                }
                None => access,
            };
            let listener = tokio::net::TcpListener::bind(listen).await?;
            eprintln!("Scholar listening on http://{}", listener.local_addr()?);
            crate::knowledge::serve(listener, db, access).await?;
            "Scholar stopped".to_owned()
        }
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
    write_output(&output)
}

fn write_output(output: &str) -> Result<()> {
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
