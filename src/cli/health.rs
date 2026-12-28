//! Check the shared API from a workstation without connecting to PostgreSQL.
use anyhow::{anyhow, ensure, Result};
use reqwest::{Client, StatusCode, Url};
use std::{env, time::Duration};

#[derive(serde::Deserialize, serde::Serialize)]
struct Health {
    status: String,
    pending_jobs: u64,
}

pub(super) async fn check() -> Result<String> {
    let base = match env::var("SCHOLAR_URL") {
        Ok(url) => url,
        Err(env::VarError::NotPresent) => "http://127.0.0.1:8710".into(),
        Err(_) => return Err(anyhow!("invalid SCHOLAR_URL")),
    };
    let mut url = Url::parse(&base).map_err(|_| anyhow!("invalid SCHOLAR_URL"))?;
    let local = matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"));
    ensure!(
        (url.scheme() == "https" || (local && url.scheme() == "http"))
            && url.username().is_empty()
            && url.password().is_none()
            && url.query().is_none()
            && url.fragment().is_none(),
        "SCHOLAR_URL must use HTTPS or loopback HTTP without credentials, query or fragment"
    );
    url.set_path(&format!("{}/v1/health", url.path().trim_end_matches('/')));
    let token = env::var("SCHOLAR_LIBRARY_TOKEN")
        .or_else(|error| match error {
            env::VarError::NotPresent => env::var("SCHOLAR_TOKEN"),
            _ => Err(error),
        })
        .unwrap_or_default();
    ensure!(
        !token.is_empty() && token.bytes().all(|c| c.is_ascii_graphic()),
        "set SCHOLAR_TOKEN or SCHOLAR_LIBRARY_TOKEN to a valid access token"
    );

    // Never print request URLs, redirect targets or arbitrary server responses.
    let mut response = Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(10))
        .build()
        .map_err(|_| anyhow!("Scholar HTTP client setup failed"))?
        .get(url)
        .bearer_auth(token)
        .send()
        .await
        .map_err(|_| anyhow!("cannot reach Scholar, check SCHOLAR_URL and connectivity"))?;
    ensure!(
        response.status() == StatusCode::OK,
        "Scholar health check failed (HTTP {})",
        response.status().as_u16()
    );
    let mut body = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|_| anyhow!("cannot read Scholar response"))?
    {
        ensure!(
            body.len() + chunk.len() <= 4096,
            "Scholar health response too large"
        );
        body.extend_from_slice(&chunk);
    }
    let health: Health =
        serde_json::from_slice(&body).map_err(|_| anyhow!("invalid Scholar health response"))?;
    ensure!(health.status == "ok", "Scholar is not ready");
    Ok(serde_json::to_string_pretty(&health)?)
}
