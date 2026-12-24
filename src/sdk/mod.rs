//! Library operations shared by the CLI and Python bindings.
use crate::{alphaxiv, scix};
use anyhow::{bail, ensure, Context, Result};
use serde::Serialize;
use serde_json::{json, Value};

mod paper;
pub use paper::Paper;

/// Papers in interleaved rank order. A successful provider may have no hits.
#[derive(Debug, Default, Serialize)]
pub struct SearchResults {
    pub papers: Vec<Paper>,
    /// A configured provider failed but another provider returned a valid response.
    pub warnings: Vec<String>,
}

fn check_limit(limit: usize) -> Result<()> {
    ensure!(
        (1..=100).contains(&limit),
        "limit must be between 1 and 100"
    );
    Ok(())
}

/// Search "ads" (alias "scix"), "alphaxiv", or "all" configured providers.
/// Only the selected services receive the query. The limit is applied after merging.
pub async fn search(query: &str, provider: &str, limit: usize) -> Result<SearchResults> {
    ensure!(!query.trim().is_empty(), "query is required");
    check_limit(limit)?;
    let configured = |key| std::env::var(key).ok().filter(|v| !v.is_empty());
    let ads = || configured(scix::TOKEN_ENV).map(|t| (scix::ENDPOINT, t));
    let alpha = || configured(alphaxiv::TOKEN_ENV).map(|t| (alphaxiv::ENDPOINT, t));
    let (ads, alpha) = match provider {
        "ads" | "scix" => (Some(ads().context("set ADS_TOKEN")?), None),
        "alphaxiv" => (None, Some(alpha().context("set ALPHAXIV_TOKEN")?)),
        "all" => (ads(), alpha()),
        _ => bail!("provider must be ads, alphaxiv or all"),
    };
    ensure!(
        ads.is_some() || alpha.is_some(),
        "set ADS_TOKEN or ALPHAXIV_TOKEN"
    );
    search_at(query.trim(), limit, ads, alpha).await
}

async fn search_at(
    query: &str,
    limit: usize,
    ads: Option<(&str, String)>,
    alpha: Option<(&str, String)>,
) -> Result<SearchResults> {
    let from_ads = async {
        let (endpoint, token) = ads?;
        Some(
            scix::search_papers(endpoint, token, query, limit)
                .await
                .and_then(paper::ads),
        )
    };
    let from_alpha = async {
        let (endpoint, token) = alpha?;
        let args = json!({"keywords": [query], "question": query, "difficulty": 5});
        Some(
            alphaxiv::call_at(endpoint, token, "discover_papers", args)
                .await
                .and_then(paper::alpha),
        )
    };
    let (ads, alpha) = tokio::join!(from_ads, from_alpha);
    let mut results = SearchResults::default();
    let mut hits = Vec::new();
    for (name, response) in [("ADS", ads), ("alphaXiv", alpha)] {
        match response {
            Some(Ok(papers)) => hits.push(papers.into_iter()),
            Some(Err(e)) => results.warnings.push(format!("{name}: {e}")),
            None => {}
        }
    }
    ensure!(!hits.is_empty(), "{}", results.warnings.join(", "));
    // Ranks are comparable within one provider only. Preserve both orderings
    // and consider later duplicate hits even after the page is full.
    while hits.iter().any(|h| h.len() > 0) {
        for paper in hits.iter_mut().filter_map(Iterator::next) {
            if let Some(existing) = results.papers.iter_mut().find(|p| p.matches(&paper)) {
                existing.merge(paper);
            } else if results.papers.len() < limit {
                results.papers.push(paper);
            }
        }
    }
    Ok(results)
}

/// Call a named provider operation. ADS library writes require an explicit tool call.
pub async fn call(provider: &str, name: &str, arguments: Value) -> Result<Value> {
    ensure!(arguments.is_object(), "arguments must be a JSON object");
    match provider {
        "ads" | "scix" => scix::call(name, arguments).await,
        "alphaxiv" => alphaxiv::call(name, arguments).await,
        _ => bail!("provider must be ads or alphaxiv"),
    }
}

fn identifier(value: &str) -> Result<&str> {
    let trimmed = value.trim();
    let id = trimmed
        .strip_prefix("https://doi.org/")
        .or_else(|| trimmed.strip_prefix("http://doi.org/"))
        .or_else(|| trimmed.strip_prefix("doi:"))
        .unwrap_or(trimmed)
        .trim();
    ensure!(!id.is_empty(), "identifier is required");
    Ok(id)
}

/// Retrieve the full ADS record for a bibcode, DOI or arXiv identifier.
pub async fn resolve(id: &str) -> Result<Value> {
    scix::call("get_paper", json!({"bibcode": identifier(id)?})).await
}

async fn related(tool: &str, id: &str, limit: usize) -> Result<Value> {
    check_limit(limit)?;
    scix::call(tool, json!({"bibcode": identifier(id)?, "rows": limit})).await
}

/// Papers citing the given work, from ADS.
pub async fn citations(id: &str, limit: usize) -> Result<Value> {
    related("get_citations", id, limit).await
}

/// Papers cited by the given work, from ADS.
pub async fn references(id: &str, limit: usize) -> Result<Value> {
    related("get_references", id, limit).await
}

/// Export one or more ADS bibcodes in a format such as bibtex or ris.
pub async fn export(bibcodes: &[String], format: &str) -> Result<String> {
    ensure!(
        (1..=2000).contains(&bibcodes.len()) && bibcodes.iter().all(|s| !s.trim().is_empty()),
        "provide 1 to 2000 nonempty ADS bibcodes"
    );
    let value = scix::call("export", json!({"bibcodes": bibcodes, "format": format})).await?;
    value
        .as_str()
        .map(str::to_owned)
        .context("ADS returned no bibliography")
}

#[cfg(test)]
mod tests;
