use super::*;
use wiremock::{
    matchers::{header, method, path, query_param},
    Mock, MockServer, Request, ResponseTemplate,
};

async fn alpha_server(text: &'static str) -> MockServer {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(header("authorization", "Bearer alpha-key"))
        .respond_with(move |request: &Request| {
            let rpc: Value = request.body_json().unwrap();
            let result = match rpc["method"].as_str().unwrap() {
                "initialize" => json!({
                    "protocolVersion":"2025-06-18", "capabilities":{"tools":{}},
                    "serverInfo":{"name":"mock","version":"1"}
                }),
                "notifications/initialized" => return ResponseTemplate::new(202),
                "tools/list" => {
                    json!({"tools":[{"name":"discover_papers","inputSchema":{"type":"object"}}]})
                }
                "tools/call" => {
                    assert_eq!(rpc["params"]["name"], "discover_papers");
                    assert_eq!(
                        rpc["params"]["arguments"],
                        json!({
                            "question":"Jupiter", "keywords":["Jupiter"], "difficulty":5
                        })
                    );
                    json!({"content":[{"type":"text","text":text}]})
                }
                other => panic!("unexpected method {other}"),
            };
            ResponseTemplate::new(200)
                .set_body_json(json!({"jsonrpc":"2.0","id":rpc["id"],"result":result}))
        })
        .mount(&server)
        .await;
    server
}

#[tokio::test]
async fn interleaves_ranks_and_merges_late_duplicates_after_page_is_full() {
    let ads = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/search/query"))
        .and(header("authorization", "Bearer ads-key"))
        .and(query_param("q", "Jupiter"))
        .and(query_param("rows", "3"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"response":{
            "numFound":2, "docs":[
                {"bibcode":"A", "title":["Water"], "identifier":["arXiv:2307.12307v2"],
                 "year":"2023", "author":["Lee, B."], "abstract":"Original abstract"},
                {"bibcode":"B", "title":"Clouds"}
            ]
        }})))
        .expect(1)
        .mount(&ads)
        .await;
    let alpha = alpha_server(
        "[ID=paper-99] **Lightning** (https://www.alphaxiv.org/abs/2401.10000)\n\
         [ID=paper-53] **Excess hit**\n\
         [ID=2307.12307] **Water preprint**\nAbstract preview",
    )
    .await;
    let results = search_at(
        "Jupiter",
        3,
        Some((&ads.uri(), "ads-key".into())),
        Some((&alpha.uri(), "alpha-key".into())),
    )
    .await
    .unwrap();
    assert!(results.warnings.is_empty());
    let papers = results.papers;
    assert_eq!(
        papers
            .iter()
            .map(|p| p.title.as_deref().unwrap())
            .collect::<Vec<_>>(),
        ["Water", "Lightning", "Clouds"]
    );
    assert_eq!(papers[0].sources, ["ads", "alphaxiv"]);
    assert_eq!(papers[0].alphaxiv_id.as_deref(), Some("2307.12307"));
    assert_eq!(
        papers[0].abstract_text.as_deref(),
        Some("Original abstract")
    );
    assert!(papers[0]
        .alphaxiv_text
        .as_deref()
        .unwrap()
        .contains("Abstract preview"));
    assert_eq!(papers[1].alphaxiv_id.as_deref(), Some("paper-99"));
    assert_eq!(papers[1].arxiv_id.as_deref(), Some("2401.10000"));
}

#[tokio::test]
async fn empty_results_are_success_but_malformed_results_are_not() {
    let ads = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(401))
        .mount(&ads)
        .await;
    let uri = ads.uri();
    let run = |url| {
        search_at(
            "Jupiter",
            1,
            Some((&uri, "ads-key".into())),
            Some((url, "alpha-key".into())),
        )
    };
    let empty = alpha_server("No papers found.").await;
    let malformed = alpha_server("unrecognized response").await;
    let empty_uri = empty.uri();
    let malformed_uri = malformed.uri();
    let results = run(&empty_uri).await.unwrap();
    assert!(results.papers.is_empty());
    assert_eq!(results.warnings.len(), 1);
    assert!(results.warnings[0].starts_with("ADS:"));
    let error = run(&malformed_uri).await.unwrap_err().to_string();
    assert!(error.contains("ADS:") && error.contains("alphaXiv:"));
}

#[test]
fn normalized_identifiers_take_priority_over_bibliographic_fallback() {
    let url = "https://doi.org/10.1000/EXAMPLE";
    assert_eq!(identifier(url).unwrap(), "10.1000/EXAMPLE");
    assert!(identifier("doi: ").is_err());
    let papers = paper::ads(json!({"docs":[
        {"title":"Jupiter", "year":"2023", "author":["Lee"], "doi":[url]},
        {"doi":"doi:10.1000/example"},
        {"title":"Jupiter", "year":2023, "author":["Lee"], "doi":"10.1000/other"},
        {"title":"JUPITER", "year":2023, "author":["Lee"]},
        {"title":"Jupiter", "year":2023}
    ]}))
    .unwrap();
    assert!(papers[0].matches(&papers[1]));
    assert!(!papers[0].matches(&papers[2]));
    assert!(papers[0].matches(&papers[3]));
    assert!(!papers[0].matches(&papers[4]));
}

#[test]
fn numbered_alpha_results_preserve_handle_and_preview_boundaries() {
    let response = json!({"content":[{"type":"text","text":concat!(
        "1. [ID=2505.12345] **Jupiter** (https://www.alphaxiv.org/abs/2505.12345?source=mcp). ",
        "Published 2025-05-22 by Example · 0 votes · 1 view: Cloud\nphysics...\n",
        "2. [ID=other] **Water** https://arxiv.org/pdf/astro-ph/9901234v2.pdf."
    )}]});
    let papers = paper::alpha(response).unwrap();
    assert_eq!(papers.len(), 2);
    assert_eq!(papers[0].year, Some(2025));
    assert!(papers[0]
        .alphaxiv_text
        .as_ref()
        .unwrap()
        .ends_with("physics..."));
    assert_eq!(papers[1].arxiv_id.as_deref(), Some("astro-ph/9901234"));
}

#[test]
fn publication_metadata_wins_when_preprint_ranks_first() {
    let preview = "1. [ID=2501.12345] **Preprint** Published 2025-01-09";
    let mut hits = paper::alpha(json!({"content":[{"text":preview}]})).unwrap();
    let published = paper::ads(json!({"docs":[{"bibcode":"A", "title":["Published"],
        "identifier":["arXiv:2501.12345"], "year":"2026", "doi":["10.1000/published"]}]}))
    .unwrap();
    assert!(hits[0].matches(&published[0]));
    hits[0].merge(published.into_iter().next().unwrap());
    assert_eq!(hits[0].title.as_deref(), Some("Published"));
    assert_eq!(hits[0].year, Some(2026));
    assert_eq!(hits[0].alphaxiv_text.as_deref(), Some(preview));
}
