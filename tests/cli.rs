#![cfg(feature = "cli")]
use std::process::{Command, Output};

fn cli(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_fridica-scholar"))
        .args(args)
        .env_remove("ALPHAXIV_TOKEN")
        .env_remove("ADS_TOKEN")
        .env_remove("SCHOLAR_TOKEN")
        .env_remove("SCHOLAR_AGENT_TOKEN")
        .env_remove("SCHOLAR_DATABASE_URL")
        .output()
        .unwrap()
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
