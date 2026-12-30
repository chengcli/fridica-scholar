//! The works each source lists for a person. An entry is matched to a paper by
//! identifier every time it is read, so it never needs a placeholder paper. A
//! title alone matches nothing.
use super::super::{ingest, openalex, Decision, Error, PaperInput, Result, Status, Store};
use serde_json::{json, Value};
use sqlx::{types::Json, PgConnection};
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

/// A curator's record that a paper's text can or cannot be obtained.
#[derive(Debug, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GapInput {
    pub unobtainable: bool,
    pub evidence: String,
}

/// One source keeps at most this many works for one person.
pub(super) const MAX_WORKS: usize = 5000;

/// One entry of a source's publication list.
#[derive(Debug, Clone, Default, PartialEq)]
pub(super) struct Work {
    pub doi: Option<String>,
    pub arxiv: Option<String>,
    pub bibcode: Option<String>,
    pub openalex: Option<String>,
    pub title: Option<String>,
    pub year: Option<i32>,
    pub venue: Option<String>,
    pub kind: Option<String>,
    pub open_access: Option<String>,
}

/// Which earlier entries of the same source a list replaces.
#[derive(Debug, Clone, Default, PartialEq)]
pub(super) enum Sweep {
    /// One page of a longer list. Earlier entries stay.
    #[default]
    Keep,
    /// The whole list. Entries it no longer has are removed.
    Now,
    /// The last page of a list that started at this time.
    Since(String),
}

#[derive(Debug, Clone, Default, PartialEq)]
pub(super) struct Listed {
    pub works: Vec<Work>,
    pub sweep: Sweep,
}

fn short(text: Option<String>, limit: usize) -> Option<String> {
    let text = text?;
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    (!text.is_empty()).then(|| text.chars().take(limit).collect())
}

impl Work {
    /// Normalize the identifiers as ingest stores them. Returns the one the
    /// entry is filed under, or nothing when it has none.
    fn file(&mut self) -> Option<(&'static str, String)> {
        self.doi = self.doi.take().and_then(|d| ingest::publication_doi(&d));
        // An arXiv DOI and an arXiv ID name the same preprint.
        let preprint = self
            .doi
            .as_deref()
            .filter(|d| d.starts_with(ingest::ARXIV_DOI))
            .and_then(crate::arxiv_id);
        self.arxiv = self
            .arxiv
            .take()
            .and_then(|a| crate::arxiv_id(&a))
            .or(preprint);
        self.bibcode = self.bibcode.take().and_then(|b| {
            let b = b.trim().to_owned();
            (b.len() == 19 && b.is_ascii() && !b.contains(char::is_whitespace)).then_some(b)
        });
        self.openalex = self
            .openalex
            .take()
            .and_then(|w| openalex::id(&w, 'W').ok());
        self.title = short(self.title.take(), 1024);
        self.venue = short(self.venue.take(), 512);
        self.kind = short(self.kind.take(), 64);
        self.year = self.year.filter(|y| (1500..=2200).contains(y));
        self.open_access = self.open_access.take().filter(|u| {
            u.len() <= 2048
                && reqwest::Url::parse(u).is_ok_and(|u| u.scheme() == "https" && u.has_host())
        });
        [
            ("doi", &self.doi),
            ("arxiv", &self.arxiv),
            ("bibcode", &self.bibcode),
            ("openalex", &self.openalex),
        ]
        .into_iter()
        .find_map(|(scheme, value)| value.clone().map(|v| (scheme, v)))
    }

    fn record(&self) -> Value {
        json!({"title": self.title, "year": self.year, "venue": self.venue,
               "type": self.kind, "open_access": self.open_access})
    }
}

/// Save one source's list. An entry without an identifier is counted and
/// dropped. A complete list removes the entries the source no longer has.
pub(super) async fn replace(
    conn: &mut PgConnection,
    source: Uuid,
    listed: Listed,
) -> Result<Value> {
    let (mut saved, mut unidentified) = (0, 0);
    let mut seen = BTreeSet::new();
    for mut work in listed.works {
        let Some((scheme, identifier)) = work.file() else {
            unidentified += 1;
            continue;
        };
        if !seen.insert((scheme, identifier.clone())) || seen.len() > MAX_WORKS {
            continue;
        }
        sqlx::query(
            "INSERT INTO scholar_known_works
                (source_id,scheme,identifier,doi,arxiv,bibcode,openalex,record,seen_at)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,now())
             ON CONFLICT (source_id,scheme,identifier) DO UPDATE SET doi=excluded.doi,
                arxiv=excluded.arxiv,bibcode=excluded.bibcode,openalex=excluded.openalex,
                record=excluded.record,seen_at=now()",
        )
        .bind(source)
        .bind(scheme)
        .bind(&identifier)
        .bind(&work.doi)
        .bind(&work.arxiv)
        .bind(&work.bibcode)
        .bind(&work.openalex)
        .bind(Json(work.record()))
        .execute(&mut *conn)
        .await?;
        saved += 1;
    }
    let since = match &listed.sweep {
        Sweep::Keep => None,
        Sweep::Now => Some(None),
        Sweep::Since(time) => Some(Some(time.as_str())),
    };
    let mut removed = 0;
    if let Some(since) = since {
        // now() is the start of this transaction, the time just written above.
        removed = sqlx::query(
            "DELETE FROM scholar_known_works
             WHERE source_id=$1 AND seen_at < coalesce($2::timestamptz, now())",
        )
        .bind(source)
        .bind(since)
        .execute(&mut *conn)
        .await?
        .rows_affected();
        sqlx::query("UPDATE scholar_profile_sources SET works_at=now() WHERE id=$1")
            .bind(source)
            .execute(&mut *conn)
            .await?;
    }
    Ok(json!({"works": saved, "without_identifier": unidentified, "removed": removed}))
}

/// One work, as all bound sources together describe it.
#[derive(Debug, Default)]
pub(super) struct Known {
    pub entries: Vec<Uuid>,
    pub ids: BTreeMap<&'static str, String>,
    pub record: Value,
    pub sources: BTreeSet<String>,
    pub papers: BTreeSet<Uuid>,
    /// The person's authorship of the one paper it names.
    pub link: Option<Status>,
}

impl Known {
    /// Where the work stands. `missing` is not in the library. `review` is in
    /// the library and nobody decided whether this person wrote it.
    pub fn state(&self) -> &'static str {
        match (self.papers.len(), self.link) {
            (0, _) => "missing",
            (1, Some(Status::Confirmed)) => "confirmed",
            (1, Some(Status::Rejected)) => "rejected",
            // Two identifiers of one entry name two papers. A curator merges them.
            _ => "review",
        }
    }

    fn json(&self) -> Value {
        json!({"id": self.entries[0], "state": self.state(), "ids": self.ids,
               "title": self.record["title"], "year": self.record["year"],
               "venue": self.record["venue"], "type": self.record["type"],
               "open_access": self.record["open_access"],
               "sources": self.sources, "papers": self.papers})
    }
}

type Entry = (
    Uuid,
    String,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Json<Value>,
    Option<Uuid>,
    Option<Status>,
);

/// Entries of bound sources, grouped into works. Two entries are one work when
/// they share an identifier or name the same paper.
pub(super) async fn known(conn: &mut PgConnection, author: Uuid) -> Result<Vec<Known>> {
    let rows: Vec<Entry> = sqlx::query_as(
        "SELECT w.id,s.kind,w.doi,w.arxiv,w.bibcode,w.openalex,w.record,k.paper_id,a.status
         FROM scholar_known_works w
         JOIN scholar_profile_sources s ON s.id=w.source_id
         JOIN scholar_known_work_papers k ON k.work_id=w.id
         LEFT JOIN scholar_authorships a ON a.paper_id=k.paper_id AND a.author_id=s.author_id
         WHERE s.author_id=$1 AND s.binding NOT IN ('unbound','rejected')
         -- The person's own record describes a work first, then OpenAlex.
         ORDER BY array_position(ARRAY['orcid','openalex'],s.kind),s.kind,
                  w.scheme,w.identifier,w.id",
    )
    .bind(author)
    .fetch_all(&mut *conn)
    .await?;
    // Union the entries over every key they carry.
    let mut group: Vec<usize> = (0..rows.len()).collect();
    fn root(group: &mut [usize], mut i: usize) -> usize {
        while group[i] != i {
            group[i] = group[group[i]];
            i = group[i];
        }
        i
    }
    let mut first: BTreeMap<String, usize> = BTreeMap::new();
    for (i, row) in rows.iter().enumerate() {
        let keys = [
            row.2.as_ref().map(|v| format!("doi:{v}")),
            row.3.as_ref().map(|v| format!("arxiv:{v}")),
            row.4.as_ref().map(|v| format!("bibcode:{v}")),
            row.5.as_ref().map(|v| format!("openalex:{v}")),
            row.7.map(|v| format!("paper:{v}")),
        ];
        for key in keys.into_iter().flatten() {
            match first.get(&key) {
                Some(&j) => {
                    let (a, b) = (root(&mut group, i), root(&mut group, j));
                    group[a.max(b)] = a.min(b);
                }
                None => {
                    first.insert(key, i);
                }
            }
        }
    }
    let mut works: BTreeMap<usize, Known> = BTreeMap::new();
    for (i, row) in rows.into_iter().enumerate() {
        let (id, source, doi, arxiv, bibcode, openalex, Json(record), paper, link) = row;
        let work = works.entry(root(&mut group, i)).or_default();
        work.entries.push(id);
        work.sources.insert(source);
        for (scheme, value) in [
            ("doi", doi),
            ("arxiv", arxiv),
            ("bibcode", bibcode),
            ("openalex", openalex),
        ] {
            if let Some(value) = value {
                work.ids.entry(scheme).or_insert(value);
            }
        }
        // Keep the first value each source order gives. Never blend two titles.
        if work.record.is_null() {
            work.record = record;
        } else {
            for (key, value) in record.as_object().into_iter().flatten() {
                if work.record[key].is_null() {
                    work.record[key] = value.clone();
                }
            }
        }
        if let Some(paper) = paper {
            if work.papers.insert(paper) && work.papers.len() == 1 {
                work.link = link;
            }
        }
    }
    let mut works: Vec<Known> = works.into_values().collect();
    // Newest first. Undated works come last.
    works.sort_by_key(|w| {
        let year = w.record["year"].as_i64();
        (
            std::cmp::Reverse(year),
            w.record["title"].as_str().map(str::to_lowercase),
            w.entries[0],
        )
    });
    Ok(works)
}

/// Counts for the profile and its progress. Nothing when no bound source has
/// been asked for the person's works.
pub(super) async fn summary(conn: &mut PgConnection, author: Uuid) -> Result<Option<Value>> {
    let sources: Vec<String> = sqlx::query_scalar(
        "SELECT kind FROM scholar_profile_sources
         WHERE author_id=$1 AND works_at IS NOT NULL AND binding NOT IN ('unbound','rejected')
         ORDER BY kind",
    )
    .bind(author)
    .fetch_all(&mut *conn)
    .await?;
    if sources.is_empty() {
        return Ok(None);
    }
    let works = known(conn, author).await?;
    let count = |state: &str| works.iter().filter(|w| w.state() == state).count();
    // Confirmed papers that no source lists. They are not an error.
    let unlisted: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM scholar_authorships a
         WHERE a.author_id=$1 AND a.status='confirmed' AND NOT EXISTS (
             SELECT FROM scholar_known_work_papers k
             WHERE k.author_id=a.author_id AND k.paper_id=a.paper_id)",
    )
    .bind(author)
    .fetch_one(&mut *conn)
    .await?;
    Ok(Some(json!({
        "sources": sources, "known": works.len(), "confirmed": count("confirmed"),
        "rejected": count("rejected"), "review": count("review"),
        "missing": count("missing"), "unlisted": unlisted,
    })))
}

impl Store {
    /// The works bound sources list for a person, newest first, with where
    /// each one stands in the library.
    pub async fn known_works(&self, author: Uuid) -> Result<Value> {
        let mut tx = self.pool.begin().await?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            .execute(&mut *tx)
            .await?;
        sqlx::query_scalar::<_, Uuid>(
            "SELECT id FROM scholar_authors WHERE id=$1 AND redirect_to IS NULL",
        )
        .bind(author)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        let summary = summary(&mut tx, author).await?;
        let works = known(&mut tx, author).await?;
        tx.commit().await?;
        Ok(json!({
            "author_id": author, "summary": summary,
            "works": works.iter().map(Known::json).collect::<Vec<_>>(),
        }))
    }

    /// Import one listed work that the library does not have. The paper is
    /// found or created by its identifiers, so a second import returns the
    /// same paper. The authorship is only suggested. A curator confirms it.
    pub async fn import_known_work(&self, author: Uuid, entry: Uuid, actor: &str) -> Result<Value> {
        let mut conn = self.pool.acquire().await?;
        let works = known(&mut conn, author).await?;
        drop(conn);
        let work = works
            .iter()
            .find(|w| w.entries.contains(&entry))
            .ok_or(Error::NotFound)?;
        let title = work.record["title"].as_str().ok_or_else(|| {
            Error::Invalid("no source gives a title for this work. Import it by DOI".into())
        })?;
        let id = |scheme| work.ids.get(scheme).cloned();
        let input = PaperInput {
            title: title.to_owned(),
            year: work.record["year"].as_i64().map(|y| y as i32),
            journal: work.record["venue"].as_str().map(str::to_owned),
            doi: id("doi"),
            bibcode: id("bibcode"),
            arxiv_id: id("arxiv"),
            openalex_id: id("openalex"),
            contributors: None,
            topics: None,
            external: None,
        };
        let paper = ingest::ingest(self, input, actor).await?;
        let sources = work.sources.iter().cloned().collect::<Vec<_>>().join(", ");
        let suggestion = Decision {
            status: Status::Suggested,
            expected_revision: 0,
            evidence: Some(format!("Listed for this person by: {sources}")),
        };
        // An authorship that already has a decision is left as it is.
        match self.decide(paper, author, suggestion, actor).await {
            Ok(_) | Err(Error::Conflict(_)) => {}
            Err(error) => return Err(error),
        }
        Ok(json!({"paper_id": paper}))
    }
}

impl Store {
    /// Record that nobody can obtain a text of one of the person's confirmed
    /// papers, or take that back. The paper then stops counting as missing
    /// from the corpus.
    pub async fn mark_corpus_gap(
        &self,
        author: Uuid,
        paper: Uuid,
        mut input: GapInput,
        actor: &str,
    ) -> Result<Value> {
        ingest::clean(&mut input.evidence, 8192, "evidence")?;
        let mut tx = self.pool.begin().await?;
        sqlx::query_scalar::<_, Uuid>(
            "SELECT a.paper_id FROM scholar_authorships a
             JOIN scholar_authors p ON p.id=a.author_id AND p.redirect_to IS NULL
             WHERE a.author_id=$1 AND a.paper_id=$2 AND a.status='confirmed' FOR SHARE OF a",
        )
        .bind(author)
        .bind(paper)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        super::removal::open(&mut tx, author).await?;
        let changed = if input.unobtainable {
            sqlx::query(
                "INSERT INTO scholar_corpus_gaps(author_id,paper_id,evidence) VALUES ($1,$2,$3)
                 ON CONFLICT (author_id,paper_id) DO NOTHING",
            )
        } else {
            sqlx::query(
                "DELETE FROM scholar_corpus_gaps WHERE author_id=$1 AND paper_id=$2 AND $3<>''",
            )
        }
        .bind(author)
        .bind(paper)
        .bind(&input.evidence)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        if changed > 0 {
            let action = if input.unobtainable {
                "corpus.unobtainable"
            } else {
                "corpus.obtainable"
            };
            let details = json!({"paper_id": paper, "evidence": input.evidence});
            super::event(&mut tx, actor, action, author, &details).await?;
        }
        tx.commit().await?;
        Ok(json!({"author_id": author, "paper_id": paper, "unobtainable": input.unobtainable}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identifiers_are_filed_as_the_library_stores_them() {
        let mut work = Work {
            doi: Some(" https://doi.org/10.1234/Example.A ".into()),
            arxiv: Some("arXiv:2301.12345v3".into()),
            bibcode: Some("2025PSJ.....6..109S".into()),
            openalex: Some("https://openalex.org/W123".into()),
            title: Some("  Cloud \n layers ".into()),
            year: Some(2024),
            open_access: Some("http://example.org/a.pdf".into()),
            ..Work::default()
        };
        assert_eq!(work.file(), Some(("doi", "10.1234/example.a".into())));
        assert_eq!(work.arxiv.as_deref(), Some("2301.12345"));
        assert_eq!(work.openalex.as_deref(), Some("W123"));
        assert_eq!(work.title.as_deref(), Some("Cloud layers"));
        // Only an https address is offered for download.
        assert_eq!(work.open_access, None);

        // An arXiv DOI also files the preprint under its arXiv ID.
        let mut preprint = Work {
            doi: Some("10.48550/arXiv.2301.12345".into()),
            ..Work::default()
        };
        assert_eq!(
            preprint.file(),
            Some(("doi", "10.48550/arxiv.2301.12345".into()))
        );
        assert_eq!(preprint.arxiv.as_deref(), Some("2301.12345"));

        // A title alone, or a malformed identifier, files nothing.
        for mut loose in [
            Work {
                title: Some("Cloud layers".into()),
                year: Some(2024),
                ..Work::default()
            },
            Work {
                doi: Some("not a doi".into()),
                bibcode: Some("short".into()),
                arxiv: Some("nonsense".into()),
                openalex: Some("A123".into()),
                ..Work::default()
            },
        ] {
            assert_eq!(loose.file(), None);
        }
    }
}
