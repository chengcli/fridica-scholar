use anyhow::{ensure, Context, Result};
use regex::Regex;
use serde::Serialize;
use serde_json::Value;
use std::sync::LazyLock;

/// A search hit, with the provider keys needed to retrieve or export the work.
/// Absent metadata is left empty. alphaXiv returns free text, retained here
/// separately from an ADS abstract.
#[derive(Debug, Default, Serialize)]
pub struct Paper {
    pub title: Option<String>,
    pub authors: Vec<String>,
    pub year: Option<u16>,
    pub doi: Option<String>,
    pub bibcode: Option<String>,
    pub arxiv_id: Option<String>,
    pub alphaxiv_id: Option<String>,
    pub abstract_text: Option<String>,
    pub alphaxiv_text: Option<String>,
    pub sources: Vec<&'static str>,
}

impl Paper {
    pub(super) fn matches(&self, other: &Self) -> bool {
        // Conflicting identifiers take priority over bibliographic similarity.
        for (a, b) in [
            (&self.doi, &other.doi),
            (&self.bibcode, &other.bibcode),
            (&self.arxiv_id, &other.arxiv_id),
            (&self.alphaxiv_id, &other.alphaxiv_id),
        ] {
            if let (Some(a), Some(b)) = (a, b) {
                return a == b;
            }
        }
        self.year.is_some()
            && self.year == other.year
            && !self.authors.is_empty()
            && self.authors == other.authors
            && self
                .title
                .as_ref()
                .zip(other.title.as_ref())
                .is_some_and(|(a, b)| a.eq_ignore_ascii_case(b))
    }

    pub(super) fn merge(&mut self, other: Self) {
        for source in other.sources {
            if !self.sources.contains(&source) {
                self.sources.push(source);
            }
        }
        if self.authors.is_empty() {
            self.authors = other.authors;
        }
        // A publication can rank below its preprint. Prefer its bibliographic
        // fields even if we saw the preprint first.
        if self.bibcode.is_none() && other.bibcode.is_some() {
            self.title = other.title.or(self.title.take());
            self.year = other.year.or(self.year);
        } else {
            self.title = self.title.take().or(other.title);
            self.year = self.year.or(other.year);
        }
        self.doi = self.doi.take().or(other.doi);
        self.bibcode = self.bibcode.take().or(other.bibcode);
        self.arxiv_id = self.arxiv_id.take().or(other.arxiv_id);
        self.alphaxiv_id = self.alphaxiv_id.take().or(other.alphaxiv_id);
        self.abstract_text = self.abstract_text.take().or(other.abstract_text);
        self.alphaxiv_text = self.alphaxiv_text.take().or(other.alphaxiv_text);
    }
}

fn arxiv_id(id: &str) -> Option<String> {
    static ID: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r"(?i)^(?:arxiv:|10\.48550/arxiv\.)?([0-9]{4}\.[0-9]{4,5}|[a-z.-]+/[0-9]{7})(?:v[0-9]+)?$"
    ).unwrap()
    });
    ID.captures(id.trim()).map(|c| c[1].to_ascii_lowercase())
}

fn string(value: &Value) -> Option<&str> {
    let first = value.get(0).unwrap_or(value);
    first.as_str().map(str::trim).filter(|s| !s.is_empty())
}

pub(super) fn ads(response: Value) -> Result<Vec<Paper>> {
    let docs = response["docs"]
        .as_array()
        .context("missing ADS search records")?;
    docs.iter()
        .map(|record| {
            let doi = string(&record["doi"]).and_then(|d| {
                let lower = d.to_ascii_lowercase();
                super::identifier(&lower).ok().map(String::from)
            });
            let arxiv_id = record["identifier"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .find_map(arxiv_id)
                .or_else(|| doi.as_deref().and_then(arxiv_id));
            let paper = Paper {
                bibcode: string(&record["bibcode"]).map(String::from),
                title: string(&record["title"]).map(String::from),
                authors: record["author"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(string)
                    .map(String::from)
                    .collect(),
                year: string(&record["year"])
                    .and_then(|y| y.parse().ok())
                    .or_else(|| record["year"].as_u64().and_then(|y| y.try_into().ok())),
                doi,
                arxiv_id,
                abstract_text: string(&record["abstract"]).map(String::from),
                sources: vec!["ads"],
                ..Paper::default()
            };
            ensure!(
                paper.bibcode.is_some() || paper.title.is_some() || paper.doi.is_some(),
                "invalid ADS search record"
            );
            Ok(paper)
        })
        .collect()
}

// discover_papers returns a ranked text list, not a bibliographic JSON schema.
// Keep opaque handles usable for follow-up tools even when they are not arXiv IDs.
pub(super) fn alpha(response: Value) -> Result<Vec<Paper>> {
    static HANDLE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?m)^[ \t]*(?:[0-9]+\.[ \t]+|[-*] )?\[ID=([^\]\s]+)\]").unwrap()
    });
    static PUBLISHED: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\bPublished (\d{4})-\d{2}-\d{2}").unwrap());
    static TITLE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\*\*([^*\n]+)\*\*").unwrap());
    static LINK: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"https?://(?:www\.)?(?:alphaxiv\.org|arxiv\.org)/(?:abs|overview|pdf)/([\w./-]+)",
        )
        .unwrap()
    });
    let text = response["content"]
        .as_array()
        .context("missing alphaXiv content")?
        .iter()
        .filter_map(|item| item["text"].as_str())
        .collect::<Vec<_>>()
        .join("\n");
    let handles: Vec<_> = HANDLE.captures_iter(&text).collect();
    if handles.is_empty() {
        let lower = text.trim().to_lowercase();
        ensure!(
            [
                "no papers",
                "no results",
                "no relevant",
                "no matches",
                "no matching",
                "no candidate"
            ]
            .iter()
            .any(|start| lower.starts_with(start)),
            "unrecognized alphaXiv discovery response"
        );
    }
    let mut papers = Vec::new();
    for (i, handle) in handles.iter().enumerate() {
        let marker = handle.get(0).unwrap();
        let end = handles
            .get(i + 1)
            .map_or(text.len(), |next| next.get(0).unwrap().start());
        let body = text[marker.end()..end].trim();
        let title = TITLE
            .captures(body)
            .map(|c| c[1].trim().to_owned())
            .or_else(|| {
                let line = body.lines().next()?.split("http").next()?.trim();
                let label = line.trim_matches(['*', '[', ']', '(', ' ', ':', '-']);
                (!label.is_empty()).then(|| label.to_owned())
            });
        let arxiv_id = arxiv_id(&handle[1]).or_else(|| {
            LINK.captures(body)
                .and_then(|c| arxiv_id(c[1].trim_end_matches('.').trim_end_matches(".pdf")))
        });
        papers.push(Paper {
            title,
            arxiv_id,
            year: PUBLISHED.captures(body).and_then(|c| c[1].parse().ok()),
            alphaxiv_id: Some(handle[1].to_owned()),
            alphaxiv_text: Some(text[marker.start()..end].trim().to_owned()),
            sources: vec!["alphaxiv"],
            ..Paper::default()
        });
    }
    Ok(papers)
}
