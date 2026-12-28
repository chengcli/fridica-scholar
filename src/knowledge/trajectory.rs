//! An author's confirmed publications, with evidence for each summary.
use super::{
    matching_contributor, Affiliation, Author, Contributor, Error, Link, Result, Status, Store,
};
use serde::{Deserialize, Serialize};
use sqlx::{postgres::PgRow, types::Json, FromRow, Postgres, Transaction};
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

#[derive(Debug, Serialize)]
pub struct Trajectory {
    pub author: Author,
    pub papers: Vec<Publication>,
    pub collaborators: Vec<Collaborator>,
    pub years: Vec<Year>,
    /// Curator-recorded affiliations, independent of publication bylines.
    pub affiliations: Vec<Affiliation>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct LibraryCopy {
    pub manager: String,
    pub library: String,
    pub key: String,
}

#[derive(Debug, Serialize, sqlx::FromRow)]
pub struct Publication {
    pub id: Uuid,
    pub title: String,
    pub year: Option<i32>,
    pub journal: Option<String>,
    pub doi: Option<String>,
    pub arxiv_id: Option<String>,
    pub bibcode: Option<String>,
    pub openalex_id: Option<String>,
    #[sqlx(json)]
    pub external_items: Vec<LibraryCopy>,
    pub topics: Vec<String>,
    /// Attributed to this paper only. These observations imply no employment dates.
    #[sqlx(skip)]
    pub reported_affiliations: Vec<String>,
}

#[derive(Debug, Serialize)]
pub struct Collaborator {
    pub id: Uuid,
    pub name: String,
    pub count: usize,
    pub paper_ids: Vec<Uuid>,
}

#[derive(Debug, Default, Serialize)]
pub struct Year {
    pub year: i32,
    pub paper_ids: Vec<Uuid>,
    pub topics: Vec<String>,
    /// First appearances among this profile's dated, confirmed papers.
    pub new_topics: Vec<String>,
}

#[derive(sqlx::FromRow)]
struct Entry {
    #[sqlx(flatten)]
    paper: Publication,
    #[sqlx(json)]
    authors: Vec<Link>,
    #[sqlx(json)]
    bylines: Vec<Vec<Contributor>>,
}

fn reported(author: &Author, bylines: &[Vec<Contributor>]) -> Vec<String> {
    // Match within each source's byline so duplicate copies do not look like
    // namesakes. Withhold ambiguous attribution across conflicting sources.
    let mut orcids = BTreeSet::new();
    let mut openalex = BTreeSet::new();
    let mut institutions = BTreeSet::new();
    for byline in bylines {
        if let Some(person) = matching_contributor(author, byline) {
            orcids.extend(person.orcid.iter());
            openalex.extend(person.openalex_id.iter());
            if orcids.len() > 1 || openalex.len() > 1 {
                return Vec::new();
            }
            institutions.extend(person.affiliations.iter().cloned());
        }
    }
    institutions.into_iter().collect()
}

/// Both history views use the same first-appearance rule. A paginated
/// view can seed it with labels seen in earlier years of its selection.
pub(super) fn publication_years<'a>(
    papers: impl Iterator<Item = (Uuid, Option<i32>, &'a [String])>,
    mut seen: BTreeSet<String>,
) -> Vec<Year> {
    let mut years = BTreeMap::new();
    for (id, year, topics) in papers {
        if let Some(year) = year {
            let bucket = years.entry(year).or_insert_with(|| Year {
                year,
                ..Year::default()
            });
            bucket.paper_ids.push(id);
            bucket.topics.extend_from_slice(topics);
        }
    }
    for year in years.values_mut() {
        year.topics.sort_by_cached_key(|s| s.to_lowercase());
        year.topics
            .dedup_by(|a, b| a.to_lowercase() == b.to_lowercase());
        year.new_topics = year
            .topics
            .iter()
            .filter(|topic| seen.insert(topic.to_lowercase()))
            .cloned()
            .collect();
    }
    years.into_values().collect()
}

impl Store {
    /// The caller supplies a fixed column list and completes all dependent
    /// reads in this transaction. Never interpolate a client-provided value.
    pub(super) async fn confirmed_snapshot<T>(
        &self,
        id: Uuid,
        columns: &'static str,
    ) -> Result<(Transaction<'static, Postgres>, Author, Vec<T>)>
    where
        T: for<'r> FromRow<'r, PgRow> + Unpin + Send,
    {
        let mut tx = self.pool.begin().await?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            .execute(&mut *tx)
            .await?;
        let Json(author) = sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a WHERE id=$1",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        let rows = sqlx::query_as::<_, T>(&format!(
            "SELECT {columns}
             FROM scholar_records r JOIN scholar_authorships l ON l.paper_id=r.id
             WHERE l.author_id=$1 AND l.status='confirmed'
             ORDER BY r.year NULLS LAST, r.title, r.id"
        ))
        .bind(id)
        .fetch_all(&mut *tx)
        .await?;
        Ok((tx, author, rows))
    }

    /// Use a single snapshot so a concurrent correction cannot mix two
    /// revisions of a profile or a publication in one response.
    pub async fn trajectory(&self, id: Uuid) -> Result<Trajectory> {
        let (mut tx, author, entries) = self
            .confirmed_snapshot::<Entry>(
                id,
                "r.id,r.title,r.year,r.journal,r.doi,r.arxiv_id,r.bibcode,r.openalex_id,
             r.external_items,r.authors,r.topics,
             COALESCE((SELECT jsonb_agg(o.contributors ORDER BY o.source)
                FROM scholar_observations o WHERE o.paper_id=r.id), '[]') AS bylines",
            )
            .await?;
        let affiliations = sqlx::query_as(
            "SELECT * FROM scholar_affiliation_records WHERE author_id=$1
             ORDER BY start_year, institution, institution_id",
        )
        .bind(id)
        .fetch_all(&mut *tx)
        .await?;
        tx.commit().await?;

        let mut papers = Vec::with_capacity(entries.len());
        let mut people = BTreeMap::new();
        for Entry {
            mut paper,
            authors,
            bylines,
        } in entries
        {
            paper.reported_affiliations = reported(&author, &bylines);
            for link in authors {
                if link.id != id && link.status == Status::Confirmed {
                    let person = people.entry(link.id).or_insert_with(|| Collaborator {
                        id: link.id,
                        name: link.name,
                        count: 0,
                        paper_ids: Vec::new(),
                    });
                    person.paper_ids.push(paper.id);
                    person.count += 1;
                }
            }
            papers.push(paper);
        }
        let years = publication_years(
            papers.iter().map(|p| (p.id, p.year, p.topics.as_slice())),
            BTreeSet::new(),
        );
        let mut collaborators: Vec<_> = people.into_values().collect();
        collaborators.sort_by(|a, b| {
            b.count
                .cmp(&a.count)
                .then(a.name.cmp(&b.name))
                .then(a.id.cmp(&b.id))
        });
        Ok(Trajectory {
            author,
            papers,
            collaborators,
            years,
            affiliations,
        })
    }
}
