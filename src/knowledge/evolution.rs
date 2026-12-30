//! Read-only coverage and one-hop citation history over curated metadata.
use super::{
    ingest::clean,
    trajectory::{publication_years, Year},
    Author, Citation, Error, Result, Store,
};
use serde::{Deserialize, Deserializer, Serialize};
use sqlx::FromRow;
use std::collections::BTreeSet;
use uuid::Uuid;

#[derive(Debug, Serialize, FromRow)]
pub struct Inventory {
    pub papers: i64,
    pub dated: i64,
    pub with_doi: i64,
    pub with_byline: i64,
    pub with_topics: i64,
    pub profiles: i64,
    pub confirmed_papers: i64,
    pub citation_edges: i64,
    #[sqlx(skip)]
    pub next_steps: Vec<&'static str>,
}

#[derive(Default, Debug, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub struct EvolutionFilter {
    pub year_from: Option<i32>,
    pub year_to: Option<i32>,
    pub topic: Option<String>,
    #[serde(deserialize_with = "seed_ids")]
    pub seed_ids: Option<Vec<Uuid>>,
    pub limit: Option<i64>,
    pub offset: i64,
    pub citation_limit: Option<i64>,
    pub citation_offset: i64,
}

// URLs use one comma-separated field. JSON selections use a UUID array.
fn seed_ids<'de, D: Deserializer<'de>>(d: D) -> std::result::Result<Option<Vec<Uuid>>, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Seeds {
        Query(String),
        List(Vec<Uuid>),
    }
    match Option::<Seeds>::deserialize(d)? {
        None => Ok(None),
        Some(Seeds::List(ids)) => Ok(Some(ids)),
        Some(Seeds::Query(value)) => value
            .split(',')
            .map(|id| Uuid::parse_str(id).map_err(serde::de::Error::custom))
            .collect::<std::result::Result<Vec<_>, _>>()
            .map(Some),
    }
}

impl EvolutionFilter {
    fn validate(&mut self) -> Result<()> {
        if !(1..=100).contains(self.limit.get_or_insert(50))
            || !(1..=200).contains(self.citation_limit.get_or_insert(100))
            || self.offset < 0
            || self.citation_offset < 0
        {
            return Err(Error::Invalid(
                "expected limit 1..100, citation_limit 1..200 and nonnegative offsets".into(),
            ));
        }
        let (from, to) = (self.year_from.unwrap_or(1), self.year_to.unwrap_or(9999));
        if from < 1 || from > to || to > 9999 {
            return Err(Error::Invalid(
                "expected 1 <= year_from <= year_to <= 9999".into(),
            ));
        }
        if let Some(topic) = &mut self.topic {
            clean(topic, 512, "topic")?;
            *topic = topic.to_lowercase();
        }
        if let Some(ids) = &mut self.seed_ids {
            if self.topic.is_some() || !(1..=100).contains(&ids.len()) {
                return Err(Error::Invalid(
                    "choose either a topic or 1..100 seed IDs".into(),
                ));
            }
            ids.sort_unstable();
            ids.dedup();
        }
        Ok(())
    }

    fn matches(&self, entry: &Entry) -> bool {
        self.year_from
            .is_none_or(|lo| entry.year.is_some_and(|y| y >= lo))
            && self
                .year_to
                .is_none_or(|hi| entry.year.is_some_and(|y| y <= hi))
            && self
                .seed_ids
                .as_ref()
                .is_none_or(|ids| ids.binary_search(&entry.id).is_ok())
            && self
                .topic
                .as_ref()
                .is_none_or(|q| entry.topics.iter().any(|t| t.to_lowercase() == *q))
    }
}

#[derive(FromRow)]
struct Entry {
    id: Uuid,
    year: Option<i32>,
    topics: Vec<String>,
}

#[derive(Debug, Serialize)]
pub struct Coverage {
    pub confirmed: usize,
    pub selected: usize,
    pub dated: usize,
    pub undated: usize,
    pub with_topics: usize,
    pub with_references: i64,
    pub citation_edges: i64,
    pub scan_coverage: &'static str,
}

#[derive(Debug, Serialize, FromRow)]
pub struct Work {
    pub id: Uuid,
    pub title: String,
    pub year: Option<i32>,
    pub doi: Option<String>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct TopicSource {
    pub topic: String,
    pub source: String,
}

#[derive(Debug, Serialize, FromRow)]
pub struct SelectedPaper {
    #[sqlx(flatten)]
    #[serde(flatten)]
    pub work: Work,
    pub topics: Vec<String>,
    #[sqlx(json)]
    pub topic_sources: Vec<TopicSource>,
}

#[derive(Debug, Serialize)]
pub struct Evolution {
    pub author: Author,
    pub selection: EvolutionFilter,
    pub coverage: Coverage,
    pub papers: Vec<SelectedPaper>,
    pub years: Vec<Year>,
    pub undated_ids: Vec<Uuid>,
    pub context: Vec<Work>,
    pub citations: Vec<Citation>,
    pub next_offset: Option<i64>,
    pub next_citation_offset: Option<i64>,
    pub truncated: bool,
    pub next_steps: Vec<&'static str>,
}

fn next_offset(offset: i64, count: usize, total: i64) -> Option<i64> {
    let end = offset.saturating_add(count as i64);
    (end < total).then_some(end)
}

impl Store {
    /// Count papers once, even if several sources supplied their metadata.
    pub async fn inventory(&self) -> Result<Inventory> {
        let mut inventory = sqlx::query_as::<_, Inventory>(
            "SELECT count(*) AS papers, count(year) AS dated,
                (SELECT count(*) FROM scholar_paper_ids WHERE scheme='doi') AS with_doi,
                (SELECT count(DISTINCT paper_id) FROM scholar_observations
                    WHERE jsonb_array_length(contributors)>0) AS with_byline,
                (SELECT count(DISTINCT paper_id) FROM scholar_observations
                    WHERE cardinality(topics)>0) AS with_topics,
                (SELECT count(*) FROM scholar_authors WHERE redirect_to IS NULL) AS profiles,
                (SELECT count(DISTINCT paper_id) FROM scholar_authorships
                    WHERE status='confirmed') AS confirmed_papers,
                (SELECT count(*) FROM scholar_citations) AS citation_edges
             FROM scholar_papers",
        )
        .fetch_one(&self.pool)
        .await?;
        let steps = &mut inventory.next_steps;
        if inventory.papers == 0 {
            steps.push("Import or sync a paper with a byline.");
        } else if inventory.with_byline == 0 {
            steps.push("Sync contributor metadata for local matching.");
        }
        if inventory.profiles == 0 {
            steps.push("Create an author profile after checking the researcher's identity.");
        }
        if inventory.confirmed_papers == 0 {
            steps.push("Confirm a verified seed paper, then run local discovery.");
        } else if inventory.citation_edges == 0 {
            steps.push("Check the bibliography and record a directed citation with evidence.");
        }
        Ok(inventory)
    }

    /// Paper and edge pages are independent. Coverage always describes the
    /// entire selection, including selected endpoints outside the paper page.
    pub async fn evolution(&self, id: Uuid, mut filter: EvolutionFilter) -> Result<Evolution> {
        filter.validate()?;
        let (mut tx, author, mut entries) = self
            .confirmed_snapshot::<Entry>(id, "r.id,r.year,r.topics")
            .await?;
        let confirmed = entries.len();
        entries.retain(|e| filter.matches(e));
        let ids: Vec<_> = entries.iter().map(|e| e.id).collect();
        let dated = entries.iter().filter(|e| e.year.is_some()).count();
        let (citation_edges, with_references): (i64, i64) = sqlx::query_as(
            "SELECT count(*),count(DISTINCT citing) FILTER (WHERE citing=ANY($1))
             FROM scholar_citations WHERE citing=ANY($1) OR cited=ANY($1)",
        )
        .bind(&ids)
        .fetch_one(&mut *tx)
        .await?;
        // Only committed reference pages count. A capped bibliography is
        // partial even when all its observed works have since been imported.
        let (checked, complete): (i64, i64) = sqlx::query_as(
            "SELECT count(*),count(*) FILTER (WHERE outcome='complete')
             FROM (SELECT DISTINCT ON (p.subject_id) p.outcome
                   FROM scholar_discovery_pages p JOIN scholar_discovery_runs r ON r.id=p.run_id
                   WHERE r.author_id=$1 AND p.operation='references' AND p.subject_id=ANY($2)
                   AND r.state<>'stale' AND r.author_revision=$3
                   ORDER BY p.subject_id,p.observed_at DESC,p.id) latest",
        )
        .bind(id)
        .bind(&ids)
        .bind(author.revision)
        .fetch_one(&mut *tx)
        .await?;
        let coverage = Coverage {
            confirmed,
            selected: ids.len(),
            dated,
            undated: ids.len() - dated,
            with_topics: entries.iter().filter(|e| !e.topics.is_empty()).count(),
            with_references,
            citation_edges,
            scan_coverage: if checked == 0 {
                "unknown"
            } else if complete == ids.len() as i64 {
                "complete"
            } else {
                "partial"
            },
        };

        // Only load titles, topic provenance and citation evidence for the requested pages.
        let start = filter.offset.min(ids.len() as i64) as usize;
        let page = &ids[start..];
        let page = &page[..page.len().min(filter.limit.unwrap() as usize)];
        let papers = sqlx::query_as::<_, SelectedPaper>(
            "SELECT r.id,r.title,r.year,r.doi,r.topics,
                COALESCE((SELECT jsonb_agg(jsonb_build_object('source',o.source,'topic',t)
                                           ORDER BY o.source,t)
                    FROM scholar_observations o, unnest(o.topics) t
                    WHERE o.paper_id=r.id), '[]') AS topic_sources
             FROM scholar_records r WHERE r.id=ANY($1)
             ORDER BY r.year NULLS LAST,r.title,r.id",
        )
        .bind(page)
        .fetch_all(&mut *tx)
        .await?;
        let citations = sqlx::query_as::<_, Citation>(
            "SELECT citing,cited,evidence FROM scholar_citations
             WHERE citing=ANY($1) OR cited=ANY($1)
             ORDER BY citing,cited LIMIT $2 OFFSET $3",
        )
        .bind(&ids)
        .bind(filter.citation_limit)
        .bind(filter.citation_offset)
        .fetch_all(&mut *tx)
        .await?;
        let endpoints: Vec<_> = citations.iter().flat_map(|c| [c.citing, c.cited]).collect();
        let context = sqlx::query_as(
            "SELECT id,title,year,doi FROM scholar_records
             WHERE id=ANY($1) AND NOT (id=ANY($2)) ORDER BY year NULLS LAST,title,id",
        )
        .bind(&endpoints)
        .bind(&ids)
        .fetch_all(&mut *tx)
        .await?;
        tx.commit().await?;

        // A year split across pages is still a single first-appearance year.
        let first_year = papers.first().and_then(|p| p.work.year);
        let seen = entries
            .iter()
            .take_while(|e| e.year.is_some() && e.year < first_year)
            .flat_map(|e| e.topics.iter().map(|s| s.to_lowercase()))
            .collect::<BTreeSet<_>>();
        let years = publication_years(
            papers
                .iter()
                .map(|p| (p.work.id, p.work.year, p.topics.as_slice())),
            seen,
        );
        let undated_ids = papers
            .iter()
            .filter(|p| p.work.year.is_none())
            .map(|p| p.work.id)
            .collect();

        let next_citation_offset =
            next_offset(filter.citation_offset, citations.len(), citation_edges);
        let next_offset = next_offset(filter.offset, papers.len(), ids.len() as i64);
        let truncated = papers.len() < ids.len() || (citations.len() as i64) < citation_edges;
        let mut next_steps = Vec::new();
        if confirmed == 0 {
            next_steps.push("Confirm a verified seed for this author, then run local discovery.");
        } else if ids.is_empty() {
            next_steps.push(
                "Check the year range and select confirmed paper IDs if topic labels are missing.",
            );
        } else {
            if dated < 2 {
                next_steps.push("Verify dates and authorship for at least two papers.");
            }
            if with_references == 0 {
                next_steps
                    .push("Inspect the selected bibliographies and record verified citations.");
            }
        }
        Ok(Evolution {
            author,
            selection: filter,
            coverage,
            papers,
            years,
            undated_ids,
            context,
            citations,
            next_offset,
            next_citation_offset,
            truncated,
            next_steps,
        })
    }
}
