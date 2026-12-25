#![cfg(feature = "cli")]
use std::process::{Command, Output};

fn command() -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_fridica-scholar"));
    cmd.env_remove("ALPHAXIV_TOKEN")
        .env_remove("ADS_TOKEN")
        .env_remove("SCHOLAR_URL")
        .env_remove("SCHOLAR_TOKEN")
        .env_remove("SCHOLAR_AGENT_TOKEN")
        .env_remove("SCHOLAR_DATABASE_URL");
    cmd
}

fn cli(args: &[&str]) -> Output {
    command().args(args).output().unwrap()
}

#[test]
fn help_and_usage_have_distinct_exit_codes() {
    let help = cli(&["--help"]);
    assert!(help.status.success());
    assert!(String::from_utf8(help.stdout).unwrap().contains("search"));
    assert_eq!(cli(&["export"]).status.code(), Some(2));
    let error = cli(&["search", "Io", "--token", "private-test-value"]);
    assert_eq!(error.status.code(), Some(2));
    assert!(!String::from_utf8(error.stderr)
        .unwrap()
        .contains("private-test-value"));
}

#[test]
fn commands_dispatch_without_credentials() {
    for (args, diagnostic) in [
        (&["health"][..], "SCHOLAR_TOKEN"),
        (
            &["search", "Io", "--provider", "alphaxiv"][..],
            "ALPHAXIV_TOKEN",
        ),
        (&["resolve", "Io"], "ADS_TOKEN"),
        (&["citations", "Io", "--limit", "20"], "ADS_TOKEN"),
        (&["references", "Io"], "ADS_TOKEN"),
        (&["export", "Io", "Europa", "--format", "ris"], "ADS_TOKEN"),
        (&["call", "ads", "search", "{}"], "ADS_TOKEN"),
        (&["search", "Io", "--limit", "0"], "limit"),
        (&["call", "ads", "search", "[]"], "JSON object"),
        (&["call", "ads", "search", "{"], "invalid JSON"),
    ] {
        let result = cli(args);
        assert_eq!(result.status.code(), Some(1), "{args:?}");
        assert!(result.stdout.is_empty());
        let message = String::from_utf8(result.stderr).unwrap();
        assert!(message.contains(diagnostic), "{args:?}: {message}");
    }
}

const TOKEN: &str = "private-test-value-for-health";

fn health(url: &str) -> Output {
    command()
        .arg("health")
        .env("SCHOLAR_URL", url)
        .env("SCHOLAR_TOKEN", TOKEN)
        .output()
        .unwrap()
}

#[test]
fn health_rejects_unsafe_urls_without_disclosure() {
    for base in [
        "http://example.org",
        "https://user:private-test-value@example.org",
        "https://example.org?token=private-test-value",
        "https://example.org/#private-test-value",
        "file:///tmp",
    ] {
        let result = health(base);
        assert_eq!(result.status.code(), Some(1));
        assert!(result.stdout.is_empty());
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(error.contains("SCHOLAR_URL"));
        assert!(!error.contains("private-test-value"));
    }
}

#[tokio::test]
async fn health_uses_api_path_and_token_and_only_reports_expected_fields() {
    use wiremock::{
        matchers::{header, method, path},
        Mock, MockServer, ResponseTemplate,
    };
    let server = MockServer::start().await;
    let status = serde_json::json!({"status":"ok", "pending_jobs":2});
    let mut response = status.clone();
    response["extra"] = TOKEN.into();
    Mock::given(method("GET"))
        .and(path("/scholar/v1/health"))
        .and(header("authorization", format!("Bearer {TOKEN}")))
        .respond_with(ResponseTemplate::new(200).set_body_json(response))
        .expect(1)
        .mount(&server)
        .await;
    let result = health(&format!("{}/scholar/", server.uri()));
    assert!(result.status.success());
    assert!(result.stderr.is_empty());
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&result.stdout).unwrap(),
        status
    );
}

#[tokio::test]
async fn health_rejects_redirects_and_invalid_responses_without_disclosure() {
    use wiremock::{matchers::path, Mock, MockServer, ResponseTemplate};
    let server = MockServer::start().await;
    for (prefix, response, diagnostic) in [
        (
            "redirect",
            ResponseTemplate::new(302)
                .insert_header("location", format!("{}/{TOKEN}", server.uri())),
            "HTTP 302",
        ),
        (
            "denied",
            ResponseTemplate::new(401).set_body_string(TOKEN),
            "HTTP 401",
        ),
        (
            "invalid",
            ResponseTemplate::new(200).set_body_string(TOKEN),
            "invalid",
        ),
        (
            "unready",
            ResponseTemplate::new(200)
                .set_body_json(serde_json::json!({"status":TOKEN,"pending_jobs":0})),
            "not ready",
        ),
        (
            "negative",
            ResponseTemplate::new(200)
                .set_body_json(serde_json::json!({"status":"ok","pending_jobs":-1})),
            "invalid",
        ),
        (
            "large",
            ResponseTemplate::new(200).set_body_string(TOKEN.repeat(200)),
            "too large",
        ),
    ] {
        Mock::given(path(format!("/{prefix}/v1/health")))
            .respond_with(response)
            .mount(&server)
            .await;
        let result = health(&format!("{}/{prefix}", server.uri()));
        assert_eq!(result.status.code(), Some(1));
        assert!(result.stdout.is_empty());
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(error.contains(diagnostic), "{error}");
        assert!(!error.contains(TOKEN));
    }
    assert_eq!(server.received_requests().await.unwrap().len(), 6);
}

#[cfg(feature = "server")]
#[test]
fn service_validates_access_before_opening_a_database() {
    for (args, diagnostic) in [
        (&["serve", "--listen", "0.0.0.0:8710"][..], "loopback"),
        (&["serve"], "SCHOLAR_TOKEN"),
        (&["db", "migrate"], "SCHOLAR_DATABASE_URL"),
        (&["db", "index"], "SCHOLAR_DATABASE_URL"),
    ] {
        let result = cli(args);
        assert_eq!(result.status.code(), Some(1));
        assert!(String::from_utf8(result.stderr)
            .unwrap()
            .contains(diagnostic));
    }
}
