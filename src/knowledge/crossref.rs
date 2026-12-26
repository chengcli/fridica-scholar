//! Build a public citation and independently verify a DOI against its registry.
use super::{publication_doi, Error, PaperInput, Result};
use reqwest::{Client, Url};
use serde_json::Value;
use std::time::Duration;
use tokio::{sync::Mutex, time::Instant};

const WORKS: &str = "https://api.crossref.org/works";
const MAX_BYTES: usize = 2 * 1024 * 1024;

pub(super) async fn lookup(input: &PaperInput) -> Result<Option<String>> {
    lookup_at(input, WORKS).await
}

async fn lookup_at(input: &PaperInput, endpoint: &str) -> Result<Option<String>> {
    let Some(citation) = Citation::from_input(input) else {
        return Ok(None);
    };
    // Serialize requests across libraries and space their starts, including failures.
    static NEXT: Mutex<Option<Instant>> = Mutex::const_new(None);
    tokio::time::timeout(Duration::from_secs(25), async {
        let mut next = NEXT.lock().await;
        if let Some(at) = *next {
            tokio::time::sleep_until(at).await;
        }
        *next = Some(Instant::now() + Duration::from_secs(1));
        citation.query(endpoint).await
    })
    .await
    .map_err(|_| Error::Provider("Crossref lookup timed out"))?
}

fn words(text: &str) -> String {
    // Crossref supplies inline typesetting in some titles. Remove known
    // formatting tags only, preserving their content and all part numbers.
    static INLINE: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(r"(?i)</?(?:tt|i|em|b|strong|sup|sub|italic|bold)>").unwrap()
    });
    INLINE
        .replace_all(text, "")
        .split(|c: char| !c.is_alphanumeric())
        .filter(|word| !word.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}

fn first_family(input: &PaperInput) -> Option<&str> {
    let name = input.contributors.as_ref()?.first()?.name.trim();
    match name.split_once(',') {
        Some((family, _)) => Some(family.trim()),
        None => name.split_whitespace().next_back(),
    }
}

/// A hint can supply missing evidence. Never combine different citations.
pub(super) fn with_hint(mut saved: PaperInput, hint: PaperInput) -> Result<PaperInput> {
    if saved
        .arxiv_id
        .as_deref()
        .and_then(crate::arxiv_id)
        .zip(hint.arxiv_id.as_deref().and_then(crate::arxiv_id))
        .is_some_and(|(a, b)| a != b)
        || words(&saved.title) != words(&hint.title)
        || saved.year.zip(hint.year).is_some_and(|(a, b)| a != b)
        || first_family(&saved)
            .zip(first_family(&hint))
            .is_some_and(|(a, b)| words(a) != words(b))
    {
        return Err(Error::Conflict(
            "citation disagrees with the stored paper".into(),
        ));
    }
    if first_family(&saved).is_none() {
        saved.contributors = hint.contributors;
    }
    saved.arxiv_id = saved.arxiv_id.or(hint.arxiv_id);
    saved.year = saved.year.or(hint.year);
    saved.journal = saved.journal.or(hint.journal);
    Ok(saved)
}

fn full_title(work: &Value) -> Option<String> {
    let mut title = words(work["title"][0].as_str()?);
    // Crossref may separate a subtitle such as "Part II" from the main title.
    if !work["subtitle"].is_null() {
        for part in work["subtitle"].as_array()? {
            let subtitle = words(part.as_str()?);
            if !subtitle.is_empty() && !title.ends_with(&format!(" {subtitle}")) {
                title.push(' ');
                title.push_str(&subtitle);
            }
        }
    }
    Some(title)
}

struct Citation {
    title: String,
    family: String,
    year: i32,
    bibliographic: String,
}

impl Citation {
    fn from_input(input: &PaperInput) -> Option<Self> {
        if input.doi.as_deref().and_then(publication_doi).is_some() {
            return None;
        }
        let raw = input.title.trim();
        let year = input.year.filter(|year| (1000..=9999).contains(year))?;
        let surname = first_family(input)?;
        if raw.len() > 1024 || surname.len() > 128 {
            return None;
        }
        let title = words(raw);
        let family = words(surname);
        if title.split_whitespace().count() < 3
            || title.chars().filter(|c| c.is_alphanumeric()).count() < 15
            || family.chars().filter(|c| c.is_alphabetic()).count() < 2
            || matches!(
                title.split_whitespace().next()?,
                "erratum"
                    | "corrigendum"
                    | "correction"
                    | "retraction"
                    | "addendum"
                    | "supplement"
                    | "supplementary"
                    | "supplemental"
                    | "preprint"
            )
            || title.starts_with("supporting information ")
        {
            return None;
        }
        let mut bibliographic = format!("{raw} {surname} {year}");
        if let Some(journal) = input
            .journal
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty() && s.len() <= 256)
        {
            bibliographic.push(' ');
            bibliographic.push_str(journal);
        }
        Some(Self {
            title,
            family,
            year,
            bibliographic,
        })
    }

    fn candidate(&self, work: &Value) -> Option<String> {
        if !matches!(
            work["type"].as_str()?,
            "journal-article" | "proceedings-article"
        ) || !work["subtype"].is_null()
            || (!work["update-to"].is_null() && !work["update-to"].as_array()?.is_empty())
            || (!work["relation"].is_null() && !work["relation"].is_object())
            || ["is-preprint-of", "is-supplement-to", "is-correction-of"]
                .iter()
                .any(|key| !work["relation"][*key].is_null())
            || full_title(work)? != self.title
            || (!work["author"][0]["sequence"].is_null()
                && work["author"][0]["sequence"] != "first")
            || words(work["author"][0]["family"].as_str()?) != self.family
            || !["published", "issued", "published-print", "published-online"]
                .iter()
                .any(|key| work[*key]["date-parts"][0][0].as_i64() == Some(self.year.into()))
        {
            return None;
        }
        // Existing explicit arXiv DOIs qualify for indexing, but this lookup
        // can only suggest a journal or proceedings DOI.
        publication_doi(work["DOI"].as_str()?)
            .filter(|doi| !doi.starts_with(super::ingest::ARXIV_DOI))
    }

    fn resolve(&self, payload: &Value) -> Result<Option<String>> {
        let items = payload["message"]["items"]
            .as_array()
            .filter(|items| items.len() <= 5 && payload["status"] == "ok")
            .ok_or(Error::Provider("invalid Crossref response"))?;
        let mut matches = items.iter().filter_map(|item| self.candidate(item));
        let Some(doi) = matches.next() else {
            return Ok(None);
        };
        Ok(matches.all(|other| other == doi).then_some(doi))
    }

    async fn query(&self, endpoint: &str) -> Result<Option<String>> {
        let mut url = Url::parse(endpoint).expect("fixed Crossref endpoint");
        url.query_pairs_mut()
            .append_pair("query.bibliographic", &self.bibliographic)
            .append_pair("rows", "5");
        self.resolve(&fetch_json(url).await?)
    }
}

pub(super) fn agent_citation(input: &PaperInput) -> Option<Value> {
    let citation = Citation::from_input(input)?;
    Some(serde_json::json!({
        "title": input.title.trim(),
        "family": first_family(input)?,
        "year": citation.year,
        "journal": input.journal.as_deref().filter(|s| s.len() <= 256),
        "arxiv_id": input.arxiv_id.as_deref().and_then(crate::arxiv_id),
    }))
}

pub(super) async fn verify_arxiv(input: &PaperInput, doi: &str) -> Result<Option<String>> {
    let Some(citation) = Citation::from_input(input) else {
        return Ok(None);
    };
    if !doi.starts_with(super::ingest::ARXIV_DOI)
        || crate::arxiv_id(doi).is_none()
        || input
            .arxiv_id
            .as_deref()
            .is_some_and(|id| crate::arxiv_id(id) != crate::arxiv_id(doi))
    {
        return Ok(None);
    }
    // Only a normalized arXiv DOI can reach this path, including legacy archive/number IDs.
    let url = Url::parse(&format!("https://api.datacite.org/dois/{doi}"))
        .map_err(|_| Error::Provider("invalid DataCite identifier"))?;
    let record = fetch_json(url).await?;
    Ok(datacite_match(&citation, doi, &record))
}

fn datacite_match(citation: &Citation, doi: &str, record: &Value) -> Option<String> {
    let work = &record["data"]["attributes"];
    if !work["doi"].as_str()?.eq_ignore_ascii_case(doi)
        || words(work["titles"][0]["title"].as_str()?) != citation.title
        || words(work["creators"][0]["familyName"].as_str()?) != citation.family
        || work["publicationYear"].as_i64()? != i64::from(citation.year)
    {
        return None;
    }
    Some(doi.to_owned())
}

async fn fetch_json(url: Url) -> Result<Value> {
    let client = Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(12))
        .build()
        .map_err(|_| Error::Provider("DOI registry client setup failed"))?;
    // Never forward a request URL, redirect target or upstream body on error.
    let mut response = client
        .get(url)
        .send()
        .await
        .map_err(|_| Error::Provider("DOI registry request failed"))?;
    match response.status().as_u16() {
        200 => {}
        429 => return Err(Error::Provider("DOI registry rate limit reached")),
        _ => return Err(Error::Provider("DOI registry request failed")),
    }
    let mut body = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|_| Error::Provider("DOI registry response failed"))?
    {
        if body.len() + chunk.len() > MAX_BYTES {
            return Err(Error::Provider("DOI registry response too large"));
        }
        body.extend_from_slice(&chunk);
    }
    serde_json::from_slice(&body).map_err(|_| Error::Provider("invalid DOI registry response"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use wiremock::{
        matchers::{method, path, query_param},
        Mock, MockServer, ResponseTemplate,
    };

    fn input() -> PaperInput {
        serde_json::from_value(json!({
            "title": "Gravity waves in giant-planet atmospheres",
            "year": 2024, "journal": "J. Test",
            "contributors": [{"name":"Alex Lee", "affiliations":["Private Institute"]}],
            "external": {"manager":"zotero","library":"groups/123","key":"PRIVATE","version":1},
        }))
        .unwrap()
    }

    #[test]
    fn send_only_public_citation_fields_and_verify_datacite_records() {
        let mut paper = input();
        paper.arxiv_id = Some("2401.12345v2".into());
        assert_eq!(
            agent_citation(&paper),
            Some(json!({
                "title":paper.title, "family":"Lee", "journal":"J. Test", "year":2024, "arxiv_id":"2401.12345"
            }))
        );
        let mut other = paper.clone();
        other.arxiv_id = Some("2401.54321".into());
        assert!(with_hint(paper.clone(), other).is_err());
        let citation = Citation::from_input(&paper).unwrap();
        let doi = "10.48550/arxiv.2401.12345";
        let record = json!({"data":{"attributes":{
            "doi":"10.48550/arXiv.2401.12345", "titles":[{"title": paper.title}],
            "creators":[{"familyName":"LEE"}],"publicationYear":2024
        }}});
        assert_eq!(
            datacite_match(&citation, doi, &record).as_deref(),
            Some(doi)
        );
        for field in ["doi", "titles", "creators", "publicationYear"] {
            let mut missing = record.clone();
            missing["data"]["attributes"][field] = Value::Null;
            assert_eq!(datacite_match(&citation, doi, &missing), None);
        }
        assert_eq!(
            datacite_match(&citation, "10.48550/arxiv.2401.99999", &record),
            None
        );
    }

    fn work() -> Value {
        json!({
            "DOI":"https://doi.org/10.1000/WAVES", "type":"journal-article",
            "title":["Gravity Waves in Giant Planet Atmospheres."],
            "container-title":["Journal of Testing"],
            "author":[{"family":"LEE"}], "published-print":{"date-parts":[[2024,2,1]]},
        })
    }

    #[test]
    fn ignore_inline_typesetting_but_preserve_version_numbers() {
        let citation = Citation::from_input(&input()).unwrap();
        let mut record = work();
        record["title"][0] = json!("<tt>Gravity Waves</tt> in <i>Giant Planet</i> Atmospheres");
        assert_eq!(
            citation.candidate(&record).as_deref(),
            Some("10.1000/waves")
        );
        record["title"][0] = json!("<tt>Gravity Waves</tt> 2.0 in Giant Planet Atmospheres");
        assert_eq!(citation.candidate(&record), None);
    }

    #[test]
    fn only_compatible_hints_can_complete_a_citation() {
        let mut saved = input();
        saved.year = None;
        saved.contributors = None;
        let merged = with_hint(saved, input()).unwrap();
        assert!(Citation::from_input(&merged).is_some());
        for hint in [
            PaperInput {
                title: "Unrelated paper".into(),
                ..input()
            },
            PaperInput {
                year: Some(2020),
                ..input()
            },
            PaperInput {
                contributors: Some(serde_json::from_value(json!([{"name":"S. Jones"}])).unwrap()),
                ..input()
            },
        ] {
            assert!(matches!(with_hint(input(), hint), Err(Error::Conflict(_))));
        }
    }

    #[test]
    fn never_query_weak_or_already_resolved_citations() {
        for title in [
            "Editorial",
            "Winds on Io",
            "Erratum: Gravity waves in giant planets",
            "Supplementary data for measurements of Jupiter",
        ] {
            let mut paper = input();
            paper.title = title.into();
            assert!(Citation::from_input(&paper).is_none());
        }
        let paper = input();
        assert!(Citation::from_input(&PaperInput {
            year: None,
            ..paper.clone()
        })
        .is_none());
        assert!(Citation::from_input(&PaperInput {
            contributors: None,
            ..paper.clone()
        })
        .is_none());
        for doi in ["10.1234/known", "10.48550/arXiv.2501.12345v1"] {
            assert!(Citation::from_input(&PaperInput {
                doi: Some(doi.into()),
                ..paper.clone()
            })
            .is_none());
        }
    }

    #[test]
    fn reject_weak_and_non_publication_matches() {
        let citation = Citation::from_input(&input()).unwrap();
        let mut split = work();
        split["title"] = json!(["Gravity waves"]);
        split["subtitle"] = json!(["in giant-planet atmospheres"]);
        assert_eq!(citation.candidate(&split).as_deref(), Some("10.1000/waves"));
        for change in [
            json!({"title":["Gravity waves in giant planet atmospheres: more data"]}),
            json!({"subtitle":["Part II"]}),
            json!({"author":[{"family":"Chen"},{"family":"Lee"}]}),
            json!({"author":[{"family":"Lee","sequence":"additional"}]}),
            json!({"author":[], "editor":[{"family":"Lee"}]}),
            json!({"published-print":{"date-parts":[[2023]]}}),
            json!({"DOI":"invalid"}),
            json!({"DOI":"10.48550/arXiv.2401.12345"}),
            json!({"type":"posted-content"}),
            json!({"subtype":"preprint"}),
            json!({"relation":{"is-supplement-to":[{"id":"10.1000/original"}]}}),
            json!({"update-to":[{"type":"correction"}]}),
            json!({"update-to":{"type":"correction"}}),
        ] {
            let mut item = work();
            item.as_object_mut()
                .unwrap()
                .extend(change.as_object().unwrap().clone());
            assert_eq!(citation.candidate(&item), None, "{change}");
        }
    }

    #[tokio::test]
    async fn only_public_fields_sent_and_only_one_distinct_doi_accepted() {
        let server = MockServer::start().await;
        let endpoint = format!("{}/works", server.uri());
        let mut paper = input();
        paper.contributors.as_mut().unwrap()[0].name = "Lee, Alex".into();
        let started = Instant::now();
        let mut other = work();
        for (doi, expected) in [
            ("10.1000/waves", Some("10.1000/waves")),
            ("10.1000/other", None),
        ] {
            other["DOI"] = json!(doi);
            let response = json!({"status":"ok", "message":{"items":[work(), other]}});
            let mock = Mock::given(method("GET"))
                .and(path("/works"))
                .and(query_param("rows", "5"))
                .and(query_param(
                    "query.bibliographic",
                    "Gravity waves in giant-planet atmospheres Lee 2024 J. Test",
                ))
                .respond_with(ResponseTemplate::new(200).set_body_json(response))
                .expect(1)
                .mount_as_scoped(&server)
                .await;
            assert_eq!(
                lookup_at(&paper, &endpoint).await.unwrap().as_deref(),
                expected
            );
            let requests = mock.received_requests().await;
            let request = &requests[0];
            assert_eq!(request.url.query_pairs().count(), 2);
            assert!(request.body.is_empty() && !request.headers.contains_key("authorization"));
        }
        assert!(started.elapsed() >= Duration::from_secs(1));
    }

    #[tokio::test]
    async fn reject_malformed_oversize_and_redirects_without_echoing_provider_data() {
        let server = MockServer::start().await;
        let endpoint = format!("{}/works", server.uri());
        let citation = Citation::from_input(&input()).unwrap();
        for reply in [
            ResponseTemplate::new(200)
                .set_body_json(json!({"status":"ok","message":{"items":"private"}})),
            ResponseTemplate::new(200).set_body_string("private"),
            ResponseTemplate::new(200).set_body_bytes(vec![b'x'; MAX_BYTES + 1]),
            ResponseTemplate::new(302).insert_header("location", "/private"),
            ResponseTemplate::new(429).set_body_string("private"),
        ] {
            let _mock = Mock::given(path("/works"))
                .respond_with(reply)
                .expect(1)
                .mount_as_scoped(&server)
                .await;
            let message = citation.query(&endpoint).await.unwrap_err().to_string();
            assert!(!message.contains("private") && !message.contains("Gravity"));
        }
        assert_eq!(server.received_requests().await.unwrap().len(), 5);
    }
}
