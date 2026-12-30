//! Explicit, bounded discovery. Only public identifiers leave the server.
//! Names and aliases are compared locally against confirmed papers' bylines.
use super::{authors::orcid, matching_contributor, Author, Contributor, Error, PaperInput, Result};
use reqwest::{Client, Url};
use serde_json::Value;
use std::time::Duration;

const ORIGIN: &str = "https://api.openalex.org";
const MAX_BYTES: usize = 8 * 1024 * 1024;
const FIELDS: &str =
    "id,doi,ids,title,publication_year,primary_location,authorships,topics,is_authors_truncated";

pub(super) fn id(value: &str, kind: char) -> Result<String> {
    let value = value.trim();
    let bare = value
        .strip_prefix("https://openalex.org/")
        .unwrap_or(value)
        .to_ascii_uppercase();
    if !bare.strip_prefix(kind).is_some_and(|n| {
        (1..=20).contains(&n.len()) && !n.starts_with('0') && n.bytes().all(|c| c.is_ascii_digit())
    }) {
        return Err(Error::Invalid(format!(
            "expected an OpenAlex {kind} identifier"
        )));
    }
    Ok(bare)
}

pub(super) async fn discover(
    author: &Author,
    seed_dois: &[String],
    limit: usize,
) -> Result<(String, Vec<PaperInput>)> {
    let key = std::env::var("SCHOLAR_OPENALEX_API_KEY").unwrap_or_default();
    let client = OpenAlex::new(ORIGIN, &key)?;
    tokio::time::timeout(
        Duration::from_secs(25),
        client.works(author, seed_dois, limit),
    )
    .await
    .map_err(|_| Error::Provider("OpenAlex discovery timed out"))?
}

struct OpenAlex<'a> {
    http: Client,
    origin: &'a str,
    key: &'a str,
}

impl<'a> OpenAlex<'a> {
    fn new(origin: &'a str, key: &'a str) -> Result<Self> {
        if key.is_empty() || !key.bytes().all(|b| b.is_ascii_graphic()) {
            return Err(Error::Invalid(
                "set SCHOLAR_OPENALEX_API_KEY to enable OpenAlex discovery".into(),
            ));
        }
        let http = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .connect_timeout(Duration::from_secs(5))
            .timeout(Duration::from_secs(12))
            .build()
            .map_err(|_| Error::Provider("OpenAlex client setup failed"))?;
        Ok(Self { http, origin, key })
    }

    async fn get(&self, path: &str, query: &[(&str, &str)]) -> Result<Option<Value>> {
        let mut url = Url::parse(self.origin).expect("fixed OpenAlex origin");
        url.path_segments_mut().unwrap().extend(path.split('/'));
        url.query_pairs_mut()
            .extend_pairs(query)
            .append_pair("api_key", self.key);
        // OpenAlex requires a key in the URL. Never forward reqwest errors,
        // redirect targets, or upstream response text to clients or logs.
        let mut response = self
            .http
            .get(url)
            .send()
            .await
            .map_err(|_| Error::Provider("OpenAlex request failed"))?;
        match response.status().as_u16() {
            200 => {}
            400 | 410 if query.iter().any(|(k, v)| *k == "cursor" && *v != "*") => {
                return Err(Error::Conflict("OpenAlex rejected the checkpoint".into()))
            }
            404 => return Ok(None),
            401 | 403 => return Err(Error::Provider("OpenAlex rejected the API key")),
            429 => return Err(Error::Provider("OpenAlex rate limit reached")),
            _ => return Err(Error::Provider("OpenAlex request failed")),
        }
        let mut body = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|_| Error::Provider("OpenAlex response failed"))?
        {
            if body.len() + chunk.len() > MAX_BYTES {
                return Err(Error::Provider(
                    "OpenAlex response too large, reduce the limit",
                ));
            }
            body.extend_from_slice(&chunk);
        }
        let value: Value = serde_json::from_slice(&body)
            .map_err(|_| Error::Provider("invalid OpenAlex response"))?;
        if value.to_string().contains(self.key) {
            return Err(Error::Provider("OpenAlex echoed a credential"));
        }
        Ok(Some(value))
    }

    async fn resolve(&self, author: &Author, seed_dois: &[String]) -> Result<Identity> {
        if let Some(orcid_id) = &author.orcid {
            let record = self
                .get(
                    &format!("authors/orcid:{orcid_id}"),
                    &[("select", "id,orcid")],
                )
                .await?
                .ok_or_else(|| Error::Invalid("ORCID not found in OpenAlex".into()))?;
            let resolved = record["id"]
                .as_str()
                .and_then(|s| id(s, 'A').ok())
                .ok_or(Error::Provider("OpenAlex returned no author ID"))?;
            if record["orcid"]
                .as_str()
                .and_then(|s| orcid(s).ok())
                .as_ref()
                != Some(orcid_id)
                || author.openalex_id.as_ref().is_some_and(|a| *a != resolved)
            {
                return Err(Error::Conflict(
                    "OpenAlex identity conflicts with profile identifiers".into(),
                ));
            }
            return Ok(Identity {
                id: resolved,
                orcid: Some(orcid_id.clone()),
            });
        }
        if let Some(value) = &author.openalex_id {
            return Ok(Identity {
                id: id(value, 'A')?,
                orcid: None,
            });
        }

        let mut identity: Option<Identity> = None;
        for doi in seed_dois.iter().take(3) {
            let Some(work) = self
                .get(
                    &format!("works/doi:{doi}"),
                    &[("select", "doi,authorships")],
                )
                .await?
            else {
                continue;
            };
            if work["doi"].as_str().is_none_or(|s| {
                !s.trim_start_matches("https://doi.org/")
                    .eq_ignore_ascii_case(doi)
            }) {
                continue;
            }
            let contributors = byline(&work)?;
            let Some(person) = matching_contributor(author, &contributors) else {
                continue;
            };
            let Some(openalex_id) = &person.openalex_id else {
                continue;
            };
            let current = identity.get_or_insert_with(|| Identity {
                id: openalex_id.clone(),
                orcid: None,
            });
            if current.id != *openalex_id {
                return Err(Error::Conflict(
                    "confirmed papers point to different OpenAlex authors".into(),
                ));
            }
            current.check(person, &contributors)?;
        }
        identity.ok_or_else(|| {
            Error::Invalid(
                "provide an ORCID, OpenAlex ID or a confirmed DOI with an unambiguous author name"
                    .into(),
            )
        })
    }

    async fn works(
        &self,
        author: &Author,
        seeds: &[String],
        limit: usize,
    ) -> Result<(String, Vec<PaperInput>)> {
        if !(1..=100).contains(&limit) {
            return Err(Error::Invalid("OpenAlex limit must be 1..100".into()));
        }
        let identity = self.resolve(author, seeds).await?;
        let (identity, papers, _) = self.page(identity, limit, None).await?;
        Ok((identity.id, papers))
    }

    async fn page(
        &self,
        mut identity: Identity,
        limit: usize,
        cursor: Option<&str>,
    ) -> Result<(Identity, Vec<PaperInput>, Option<String>)> {
        let filter = format!("authorships.author.id:{}", identity.id);
        let size = limit.to_string();
        let mut params = vec![
            ("filter", filter.as_str()),
            ("sort", "publication_date:desc"),
            ("per_page", size.as_str()),
            ("select", FIELDS),
        ];
        if let Some(token) = cursor {
            params.push(("cursor", token));
        }
        let response = self
            .get("works", &params)
            .await?
            .ok_or(Error::Provider("OpenAlex works unavailable"))?;
        let next = match &response["meta"]["next_cursor"] {
            Value::Null => None,
            Value::String(c) if !c.is_empty() && c.len() <= 2048 && Some(c.as_str()) != cursor => {
                Some(c.clone())
            }
            _ => return Err(Error::Provider("invalid OpenAlex cursor")),
        };
        let records = response["results"]
            .as_array()
            .ok_or(Error::Provider("OpenAlex returned no work list"))?;
        let mut papers = Vec::new();
        for work in records.iter().take(limit) {
            let Some(title) = text(&work["title"], 32768) else {
                continue;
            };
            let Some(work_id) = work["id"].as_str().and_then(|s| id(s, 'W').ok()) else {
                continue;
            };
            // List filters search the full byline, but only the first 100
            // contributors are returned. Never infer a missing author.
            if work["is_authors_truncated"] == true {
                continue;
            }
            let contributors = byline(work)?;
            let mut matches = contributors
                .iter()
                .filter(|p| p.openalex_id.as_ref() == Some(&identity.id));
            let Some(person) = matches.next() else {
                continue;
            };
            if matches.next().is_some() {
                continue;
            }
            identity.check(person, &contributors)?;
            papers.push(PaperInput {
                title,
                year: work["publication_year"]
                    .as_i64()
                    .filter(|n| (1..=9999).contains(n))
                    .map(|n| n as i32),
                journal: text(&work["primary_location"]["source"]["display_name"], 4096),
                doi: text(&work["doi"], 2048),
                arxiv_id: work["ids"]["arxiv"]
                    .as_str()
                    .and_then(|s| crate::arxiv_id(s.trim_start_matches("https://arxiv.org/abs/"))),
                openalex_id: Some(work_id),
                bibcode: None,
                external: None,
                contributors: Some(contributors),
                topics: Some(labels(&work["topics"], 100)),
            });
        }
        Ok((identity, papers, next))
    }
}

/// One author record with the institutions OpenAlex associates with the person
/// by year. Only the profile's own OpenAlex ID or verified ORCID is sent.
pub(super) async fn author_record(author: &Author) -> Result<Option<Value>> {
    let key = std::env::var("SCHOLAR_OPENALEX_API_KEY").unwrap_or_default();
    let provider = OpenAlex::new(ORIGIN, &key)?;
    let path = match (&author.openalex_id, &author.orcid) {
        (Some(id), _) => format!("authors/{id}"),
        (None, Some(orcid)) => format!("authors/orcid:{orcid}"),
        _ => return Ok(None),
    };
    provider
        .get(&path, &[("select", "id,orcid,affiliations")])
        .await
}

/// One page of the works OpenAlex lists for an author, with the fields a
/// publication list needs. Only the OpenAlex author ID is sent.
pub(super) async fn works_page(author: &str, cursor: &str) -> Result<Option<Value>> {
    let key = std::env::var("SCHOLAR_OPENALEX_API_KEY").unwrap_or_default();
    let provider = OpenAlex::new(ORIGIN, &key)?;
    let filter = format!("authorships.author.id:{}", id(author, 'A')?);
    let params = [
        ("filter", filter.as_str()),
        ("sort", "publication_date:desc"),
        ("per_page", "200"),
        (
            "select",
            "id,doi,ids,title,publication_year,type,primary_location,best_oa_location",
        ),
        ("cursor", cursor),
    ];
    provider.get("works", &params).await
}

pub(super) async fn scan_page(
    author: &Author,
    seeds: &[String],
    prior: Option<Identity>,
    cursor: &str,
    limit: usize,
) -> Result<(Identity, Vec<PaperInput>, Option<String>)> {
    let key = std::env::var("SCHOLAR_OPENALEX_API_KEY").unwrap_or_default();
    let provider = OpenAlex::new(ORIGIN, &key)?;
    let identity = match prior {
        Some(known) => known,
        None => provider.resolve(author, seeds).await?,
    };
    provider.page(identity, limit, Some(cursor)).await
}

#[derive(Clone, serde::Deserialize, serde::Serialize)]
pub(super) struct Identity {
    pub(super) id: String,
    orcid: Option<String>,
}

impl Identity {
    fn check(&mut self, person: &Contributor, byline: &[Contributor]) -> Result<()> {
        if let Some(value) = &person.orcid {
            if self.orcid.as_ref().is_some_and(|old| old != value) {
                return Err(Error::Conflict("OpenAlex bylines disagree on ORCID".into()));
            }
            self.orcid = Some(value.clone());
        }
        if self.orcid.is_some()
            && byline
                .iter()
                .any(|other| !std::ptr::eq(person, other) && other.orcid == self.orcid)
        {
            return Err(Error::Conflict(
                "ORCID also claimed by a different contributor".into(),
            ));
        }
        Ok(())
    }
}

fn text(value: &Value, limit: usize) -> Option<String> {
    value
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty() && s.len() <= limit && !s.contains('\0'))
        .map(str::to_owned)
}

fn labels(values: &Value, limit: usize) -> Vec<String> {
    values
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| text(&v["display_name"], 512))
        .take(limit)
        .collect()
}

fn byline(work: &Value) -> Result<Vec<Contributor>> {
    let authorships = work["authorships"]
        .as_array()
        .ok_or(Error::Provider("missing OpenAlex byline"))?;
    if authorships.len() > 500 {
        return Ok(vec![]);
    }
    let mut contributors = Vec::new();
    for entry in authorships {
        let person = &entry["author"];
        let Some(name) =
            text(&person["display_name"], 512).or_else(|| text(&entry["raw_author_name"], 512))
        else {
            continue;
        };
        contributors.push(Contributor {
            name,
            openalex_id: person["id"]
                .as_str()
                .map(|s| id(s, 'A'))
                .transpose()
                .map_err(|_| Error::Provider("invalid OpenAlex byline ID"))?,
            orcid: person["orcid"]
                .as_str()
                .map(orcid)
                .transpose()
                .map_err(|_| Error::Provider("invalid OpenAlex byline ORCID"))?,
            affiliations: labels(&entry["institutions"], 64),
        });
    }
    Ok(contributors)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use wiremock::{
        matchers::{method, path, query_param},
        Mock, MockServer, ResponseTemplate,
    };

    const KEY: &str = "mock-openalex-key";
    const ORCID: &str = "0000-0002-1825-0097";

    fn profile() -> Author {
        Author {
            id: uuid::Uuid::new_v4(),
            revision: 1,
            name: "Alex Lee".into(),
            aliases: vec!["A. Lee".into()],
            openalex_id: None,
            orcid: None,
        }
    }

    fn work() -> Value {
        json!({
            "id":"https://openalex.org/W2", "doi":"https://doi.org/10.1000/winds",
            "title":"Jupiter winds", "publication_year":2024,
            "ids": {"arxiv":"https://arxiv.org/abs/2401.12345"},
            "primary_location":{"source":{"display_name":"Test Journal"}},
            "authorships":[
                {"author":{"id":"https://openalex.org/A1","display_name":"A. Lee",
                    "orcid":format!("https://orcid.org/{ORCID}")},
                    "institutions":[{"display_name":"Physics Institute"}]},
                {"author":{"display_name":"B. Chen","id":null}}
            ],
            "topics":[{"display_name":"Planetary science"}]
        })
    }

    #[test]
    fn identifiers_and_credentials_are_checked_before_requests() {
        assert_eq!(id("https://openalex.org/a123", 'A').unwrap(), "A123");
        assert_eq!(id(" W9 ", 'W').unwrap(), "W9");
        for raw in ["A", "W1", "A1|A2", "https://wrong.invalid/A1", "A34?key=1"] {
            assert!(id(raw, 'A').is_err());
        }
        assert!(OpenAlex::new(ORIGIN, "").is_err());
        assert!(OpenAlex::new(ORIGIN, "broken\nkey").is_err());
    }

    #[tokio::test]
    async fn orcid_lookup_preserves_evidence_and_bounds_results() {
        let server = MockServer::start().await;
        let url = server.uri();
        let api = OpenAlex::new(&url, KEY).unwrap();
        let mut author = profile();
        author.orcid = Some(ORCID.into());
        Mock::given(path(format!("/authors/orcid:{ORCID}")))
            .and(query_param("api_key", KEY))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({
                "id":"https://openalex.org/A1", "orcid":format!("https://orcid.org/{ORCID}")
            })))
            .expect(2)
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/works"))
            .and(query_param("api_key", KEY))
            .and(query_param("filter", "authorships.author.id:A1"))
            .and(query_param("per_page", "1"))
            .and(query_param("sort", "publication_date:desc"))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(json!({"results":[work(),work()]})),
            )
            .expect(1)
            .mount(&server)
            .await;
        let (target, papers) = api.works(&author, &[], 1).await.unwrap();
        assert_eq!(target, "A1");
        assert_eq!(papers.len(), 1);
        let paper = &papers[0];
        assert!(paper.external.is_none());
        assert_eq!(paper.openalex_id.as_deref(), Some("W2"));
        assert_eq!(paper.arxiv_id.as_deref(), Some("2401.12345"));
        assert_eq!(paper.year, Some(2024));
        assert_eq!(paper.journal.as_deref(), Some("Test Journal"));
        assert_eq!(paper.topics.as_ref().unwrap(), &["Planetary science"]);
        let byline = paper.contributors.as_ref().unwrap();
        assert_eq!(byline.len(), 2);
        assert_eq!(byline[0].orcid.as_deref(), Some(ORCID));
        assert_eq!(byline[0].affiliations, ["Physics Institute"]);
        author.openalex_id = Some("A9".into());
        assert!(matches!(
            api.works(&author, &[], 1).await,
            Err(Error::Conflict(_))
        ));
    }

    #[tokio::test]
    async fn continues_with_checked_identity_and_stops_on_expired_cursor() {
        let server = MockServer::start().await;
        let url = server.uri();
        let api = OpenAlex::new(&url, KEY).unwrap();
        Mock::given(path("/works"))
            .and(query_param("cursor", "*"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(json!({"results":[work()],"meta":{"next_cursor":"a+b=="}})),
            )
            .expect(1)
            .mount(&server)
            .await;
        Mock::given(path("/works"))
            .and(query_param("cursor", "a+b=="))
            .respond_with(ResponseTemplate::new(410))
            .expect(1)
            .mount(&server)
            .await;
        let (identity, papers, cursor) = api
            .page(
                Identity {
                    id: "A1".into(),
                    orcid: None,
                },
                1,
                Some("*"),
            )
            .await
            .unwrap();
        assert_eq!(identity.orcid.as_deref(), Some(ORCID));
        assert_eq!(papers.len(), 1);
        assert!(matches!(
            api.page(identity, 1, cursor.as_deref()).await,
            Err(Error::Conflict(_))
        ));
    }

    #[tokio::test]
    async fn only_unambiguous_confirmed_byline_can_resolve_a_name() {
        let server = MockServer::start().await;
        let url = server.uri();
        let api = OpenAlex::new(&url, KEY).unwrap();
        for (suffix, other_id) in [("winds", "A1"), ("clouds", "A2"), ("ambiguous", "A3")] {
            let mut record = work();
            record["doi"] = json!(format!("https://doi.org/10.1000/{suffix}"));
            record["authorships"][0]["author"]["id"] = json!(other_id);
            if suffix == "ambiguous" {
                record["authorships"][1]["author"] = json!({"display_name":"A. Lee","id":"A4"});
            }
            Mock::given(path(format!("/works/doi:10.1000/{suffix}")))
                .respond_with(ResponseTemplate::new(200).set_body_json(record))
                .mount(&server)
                .await;
        }
        let author = profile();
        assert!(api.works(&author, &[], 10).await.is_err());
        assert!(api
            .resolve(&author, &["10.1000/ambiguous".into()])
            .await
            .is_err());
        let mut seeds = vec!["10.1000/winds".into()];
        assert_eq!(api.resolve(&author, &seeds).await.unwrap().id, "A1");
        seeds.push("10.1000/clouds".into());
        assert!(matches!(
            api.resolve(&author, &seeds).await,
            Err(Error::Conflict(_))
        ));
        for request in server.received_requests().await.unwrap() {
            assert!(request.url.path().starts_with("/works/doi:10.1000/"));
            assert!(!request.url.as_str().contains("Lee"));
        }
    }

    #[tokio::test]
    async fn explicit_id_requires_target_byline_and_consistent_orcid() {
        let server = MockServer::start().await;
        let url = server.uri();
        let api = OpenAlex::new(&url, KEY).unwrap();
        let mut author = profile();
        author.openalex_id = Some("A1".into());
        let mut missing = work();
        missing["authorships"][0]["author"]["id"] = json!("A2");
        let mut truncated = work();
        truncated["is_authors_truncated"] = json!(true);
        let mut conflicting = work();
        conflicting["authorships"][0]["author"]["orcid"] = json!("0000-0002-1694-233X");
        Mock::given(path("/works"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(json!({"results":[missing, truncated, work(), conflicting]})),
            )
            .expect(2)
            .mount(&server)
            .await;
        assert!(api.works(&author, &[], 0).await.is_err());
        assert!(api.works(&author, &[], 101).await.is_err());
        assert!(api.works(&author, &[], 2).await.unwrap().1.is_empty());
        assert!(matches!(
            api.works(&author, &[], 4).await,
            Err(Error::Conflict(_))
        ));
    }

    #[test]
    fn conflicting_orcid_on_the_same_work_cannot_resolve_a_person() {
        let mut record = work();
        record["authorships"][1]["author"]["orcid"] = json!(ORCID);
        let contributors = byline(&record).unwrap();
        let mut found = Identity {
            id: "A1".into(),
            orcid: None,
        };
        assert!(matches!(
            found.check(&contributors[0], &contributors),
            Err(Error::Conflict(_))
        ));
    }

    #[tokio::test]
    async fn redirects_and_echoes_never_return_credentials() {
        let server = MockServer::start().await;
        let url = server.uri();
        let api = OpenAlex::new(&url, KEY).unwrap();
        for (route, response) in [
            (
                "redirect",
                ResponseTemplate::new(302).insert_header("location", format!("{url}/unexpected")),
            ),
            ("error", ResponseTemplate::new(429).set_body_string(KEY)),
            (
                "echo",
                ResponseTemplate::new(200).set_body_json(json!({"title":KEY})),
            ),
            ("broken", ResponseTemplate::new(200).set_body_string(KEY)),
            (
                "oversized",
                ResponseTemplate::new(200).set_body_bytes(vec![b' '; MAX_BYTES + 1]),
            ),
        ] {
            Mock::given(path(format!("/{route}")))
                .respond_with(response)
                .mount(&server)
                .await;
            let err = api.get(route, &[]).await.unwrap_err();
            assert!(matches!(err, Error::Provider(_)));
            assert!(!err.to_string().contains(KEY));
        }
        assert_eq!(server.received_requests().await.unwrap().len(), 5);
    }
}
