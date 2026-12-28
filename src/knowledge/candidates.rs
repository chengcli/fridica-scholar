//! Compare saved people for one source position. This is deliberately separate
//! from P2 paper discovery, which can create or withdraw suggestions.
use super::{
    discovery::{name_key, same_name, strong},
    Author, BylineEntry, Error, Result, Status, Store,
};
use serde::Serialize;
use sqlx::types::Json;
use std::{cmp::Reverse, collections::BTreeMap};
use uuid::Uuid;

#[derive(Debug, Serialize)]
pub struct BylineComparison {
    pub entry: BylineEntry,
    pub outcome: BylineOutcome,
    pub reason: &'static str,
    /// Present only when there is one candidate to examine. Never a decision.
    pub review_author_id: Option<Uuid>,
    pub candidates: Vec<BylineCandidate>,
}

#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum BylineOutcome {
    Linked,
    Review,
    Unresolved,
}

#[derive(Debug, Serialize)]
pub struct BylineCandidate {
    pub author: Author,
    pub status: Option<Status>,
    pub authorship_revision: i64,
    /// Ordering within this comparison only. Conflicts always take precedence.
    pub score: i32,
    pub context_signals: u8,
    pub evidence: Vec<String>,
    pub conflicts: Vec<String>,
}

// Source order can change between catalogues. A different source is a
// reason to pause if its only comparable entry points to someone else.
// A matching name across sources never supplies positive evidence.
fn other_source_conflict(person: &Author, entry: &BylineEntry, rows: &[BylineEntry]) -> bool {
    let key = name_key(&entry.contributor.name);
    let mut matches = rows.iter().filter(|b| {
        same_name(person, &b.contributor)
            || (!key.is_empty() && name_key(&b.contributor.name) == key)
    });
    let (Some(other), None) = (matches.next(), matches.next()) else {
        return false;
    };
    let c = &other.contributor;
    other.author_id.is_some_and(|id| id != person.id)
        || (c.orcid.is_some() && c.orcid != person.orcid)
        || (c.openalex_id.is_some() && c.openalex_id != person.openalex_id)
}

#[derive(sqlx::FromRow)]
struct Context {
    author_id: Uuid,
    collaborator: Option<Uuid>,
    joint_paper: Option<Uuid>,
    institution: Option<String>,
    topic: Option<String>,
    topic_paper: Option<Uuid>,
}

impl BylineCandidate {
    fn compare(
        &mut self,
        entry: &BylineEntry,
        others: &[BylineEntry],
        year: Option<i32>,
        context: &Context,
    ) {
        let person = &self.author;
        let source = &entry.contributor;
        if same_name(person, source) {
            self.score += 10;
            let label = if name_key(&person.name) == name_key(&source.name) {
                "Name"
            } else {
                "Alias"
            };
            self.evidence
                .push(format!("{label} matches {}", source.name));
        }
        for (label, claimed, verified) in [
            ("ORCID", &source.orcid, &person.orcid),
            ("OpenAlex", &source.openalex_id, &person.openalex_id),
        ] {
            if let Some(id) = claimed {
                match verified {
                    Some(value) if value == id => {
                        self.score += 100;
                        self.evidence.push(format!("Matching {label} {id}"));
                    }
                    Some(value) => self
                        .conflicts
                        .push(format!("Source {label} {id} differs from profile {value}")),
                    None => self
                        .conflicts
                        .push(format!("Source {label} {id} is unverified on this profile")),
                }
            }
        }

        if matches!(self.status, Some(Status::Rejected | Status::Unlinked)) {
            self.conflicts
                .push("Curator rejected or unlinked this authorship".into());
        }
        // Never infer one namesake's position by eliminating another.
        let mut siblings = others.iter().filter(|b| b.source == entry.source);
        if let Some(other) = siblings
            .clone()
            .find(|b| b.author_id == Some(person.id) || strong(person, &b.contributor))
        {
            self.conflicts.push(format!(
                "This profile or its identifier also occurs at position {}",
                other.position
            ));
        } else if !strong(person, source) && siblings.any(|b| same_name(person, &b.contributor)) {
            self.conflicts
                .push("More than one position matches this name or alias".into());
        }
        for rows in others.chunk_by(|a, b| a.source == b.source) {
            if rows[0].source != entry.source && other_source_conflict(person, entry, rows) {
                self.conflicts.push(format!(
                    "Check the identity reported by source {}",
                    rows[0].source
                ));
            }
        }

        if let (Some(peer), Some(paper)) = (context.collaborator, context.joint_paper) {
            self.context_signals += 1;
            self.score += 25;
            self.evidence
                .push(format!("Confirmed coauthor {peer} also on paper {paper}"));
        }
        if let (Some(org), Some(year)) = (&context.institution, year) {
            self.context_signals += 1;
            self.score += 20;
            self.evidence
                .push(format!("Documented affiliation in {year} at {org}"));
        }
        if let (Some(topic), Some(paper)) = (&context.topic, context.topic_paper) {
            self.context_signals += 1;
            self.score += 10;
            self.evidence
                .push(format!("Shared topic {topic} on paper {paper}"));
        }
    }
}

impl BylineComparison {
    fn rank(entry: BylineEntry, mut candidates: Vec<BylineCandidate>) -> Self {
        use BylineOutcome::*;
        candidates.sort_by_key(|c| {
            (
                entry.author_id != Some(c.author.id),
                !c.conflicts.is_empty(),
                Reverse(c.score),
                c.author.id,
            )
        });
        let (outcome, reason) = match candidates.as_slice() {
            _ if entry.author_id.is_some() => (Linked, "A curator linked this position"),
            _ if entry.revision > 0 => (Unresolved, "A previous assignment was cleared"),
            [] => (
                Unresolved,
                "No saved profile matches this name, alias or identifier",
            ),
            [first, ..] if !first.conflicts.is_empty() => {
                (Unresolved, "All matching profiles have conflicts")
            }
            [first, second, ..] if second.conflicts.is_empty() && first.score == second.score => {
                (Unresolved, "Several profiles share the highest score")
            }
            [first, ..] if strong(&first.author, &entry.contributor) => {
                (Review, "A profile matches the source identifiers")
            }
            [first, ..] if first.context_signals < 2 => (
                Unresolved,
                "Insufficient independent evidence for this position",
            ),
            _ => (Review, "Multiple types of evidence support one profile"),
        };
        let review_author_id = (outcome == Review).then(|| candidates[0].author.id);
        Self {
            entry,
            outcome,
            reason,
            review_author_id,
            candidates,
        }
    }
}

impl Store {
    /// Compare profiles in a consistent snapshot, with no provider calls or writes.
    pub async fn byline_candidates(&self, id: Uuid) -> Result<BylineComparison> {
        let mut tx = self.pool.begin().await?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            .execute(&mut *tx)
            .await?;
        let (Json(entry), year, Json(others)): (
            Json<BylineEntry>,
            Option<i32>,
            Json<Vec<BylineEntry>>,
        ) = sqlx::query_as(
            "SELECT to_jsonb(b) || jsonb_build_object('author_orcid',a.orcid), p.year,
                    COALESCE((SELECT jsonb_agg(other ORDER BY other.source,other.position)
                      FROM scholar_byline_entries other
                      WHERE other.paper_id=b.paper_id
                        AND other.retired_at IS NULL AND other.id<>b.id), '[]')
                 FROM scholar_byline_entries b JOIN scholar_papers p ON p.id=b.paper_id
                 LEFT JOIN scholar_authors a ON a.id=b.author_id
                 WHERE b.id=$1 AND b.retired_at IS NULL",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;

        // Reuse P2's exact normalization, including aliases and family-first names.
        // The discovery hint table contains unverified guesses and is never joined.
        let profiles = sqlx::query_as::<_, (Json<Author>, Option<Status>, i64)>(
            "SELECT to_jsonb(a), l.status, COALESCE(l.revision,0)
             FROM scholar_authors a LEFT JOIN scholar_authorships l
               ON l.author_id=a.id AND l.paper_id=$1
             WHERE a.redirect_to IS NULL",
        )
        .bind(entry.paper_id)
        .fetch_all(&mut *tx)
        .await?;
        let mut candidates = BTreeMap::new();
        for (Json(author), status, authorship_revision) in profiles {
            if entry.author_id == Some(author.id)
                || strong(&author, &entry.contributor)
                || same_name(&author, &entry.contributor)
            {
                candidates.insert(
                    author.id,
                    BylineCandidate {
                        author,
                        status,
                        authorship_revision,
                        score: 0,
                        context_signals: 0,
                        evidence: vec![],
                        conflicts: vec![],
                    },
                );
            }
        }
        if !candidates.is_empty() {
            let ids: Vec<_> = candidates.keys().copied().collect();
            let context = sqlx::query_as::<_, Context>(CONTEXT)
                .bind(&ids)
                .bind(entry.paper_id)
                .bind(&entry.source)
                .bind(year)
                .bind(&entry.contributor.affiliations)
                .fetch_all(&mut *tx)
                .await?;
            for facts in context {
                if let Some(candidate) = candidates.get_mut(&facts.author_id) {
                    candidate.compare(&entry, &others, year, &facts);
                }
            }
        }
        tx.commit().await?;
        Ok(BylineComparison::rank(
            entry,
            candidates.into_values().collect(),
        ))
    }
}

// One example per category, ordered for stable explanations. Count an actual
// confirmed peer on both papers, never a shared name or a competing candidate.
// Only the selected source supplies the target's topics and affiliations.
const CONTEXT: &str = "
WITH prior AS (
    SELECT author_id,paper_id FROM scholar_authorships
    WHERE author_id=ANY($1) AND paper_id<>$2 AND status='confirmed'
), peers AS (
    SELECT DISTINCT ON (p.author_id) p.author_id, co.author_id AS collaborator,
        p.paper_id AS joint_paper
    FROM prior p JOIN scholar_authorships co ON co.paper_id=p.paper_id
    JOIN scholar_authorships target ON target.author_id=co.author_id AND target.paper_id=$2
    WHERE co.status='confirmed' AND target.status='confirmed' AND co.author_id<>ALL($1)
    ORDER BY p.author_id, p.paper_id, co.author_id
), institutions AS (
    SELECT author_id, min(institution) AS institution
    FROM scholar_affiliation_records
    WHERE author_id=ANY($1) AND $4 BETWEEN start_year AND COALESCE(end_year,9999)
        AND lower(institution) IN (SELECT lower(x) FROM unnest($5::text[]) x)
    GROUP BY author_id
), topics AS (
    SELECT DISTINCT ON (p.author_id) p.author_id, topic, p.paper_id AS topic_paper
    FROM prior p JOIN scholar_observations o ON o.paper_id=p.paper_id,
         unnest(o.topics) topic
    WHERE lower(topic) IN (
        SELECT lower(t) FROM scholar_observations, unnest(topics) t
        WHERE paper_id=$2 AND source=$3
    )
    ORDER BY p.author_id, p.paper_id, topic
)
SELECT author_id, collaborator, joint_paper, institution, topic, topic_paper
FROM unnest($1::uuid[]) AS candidate(author_id)
LEFT JOIN peers USING(author_id)
LEFT JOIN institutions USING(author_id)
LEFT JOIN topics USING(author_id)";
