//! Evidence-driven candidate review. A score orders the inbox, never changes
//! who counts as an author. Only curator decisions can confirm a publication.
use super::{Author, Contributor, Error, Paper, Result, Store};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::{types::Json, PgConnection};
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

#[derive(Clone, Copy, Debug, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum Provider {
    #[default]
    Local,
    Openalex,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Discovery {
    pub provider: Provider,
    pub limit: Option<usize>,
}

#[derive(Debug, Default, Serialize)]
pub struct DiscoveryReport {
    pub openalex_id: Option<String>,
    pub scanned: usize,
    pub suggested: usize,
    pub skipped: usize,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct Suggestion {
    pub paper: Paper,
    pub revision: i64,
    pub evidence: String,
    pub score: Option<i32>,
    pub source: String,
}

pub(super) fn name_key(s: &str) -> String {
    // ADS commonly returns "family, given". Preserve initials, accents and
    // word boundaries. More substantial spelling variants need a curator alias.
    let reordered;
    let s = if let Some((family, given)) = s.split_once(',') {
        reordered = format!("{given} {family}");
        &reordered
    } else {
        s
    };
    s.replace('.', "")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}

pub(super) fn same_name(author: &Author, c: &Contributor) -> bool {
    let key = name_key(&c.name);
    !key.is_empty()
        && std::iter::once(&author.name)
            .chain(&author.aliases)
            .any(|s| name_key(s) == key)
}

fn conflicts(author: &Author, c: &Contributor) -> bool {
    [
        (&author.orcid, &c.orcid),
        (&author.openalex_id, &c.openalex_id),
    ]
    .iter()
    .any(|(a, b)| matches!((a,b),(Some(x),Some(y)) if x != y))
}

pub(super) fn strong(author: &Author, c: &Contributor) -> bool {
    (author.orcid.is_some() && author.orcid == c.orcid)
        || (author.openalex_id.is_some() && author.openalex_id == c.openalex_id)
}

pub(super) fn matching_contributor<'a>(
    author: &Author,
    contributors: &'a [Contributor],
) -> Option<&'a Contributor> {
    let mut identified = contributors.iter().filter(|c| strong(author, c));
    if let Some(first) = identified.next() {
        return (!conflicts(author, first) && identified.next().is_none()).then_some(first);
    }
    let mut named = contributors.iter().filter(|c| same_name(author, c));
    let first = named.next()?;
    (!conflicts(author, first) && named.next().is_none()).then_some(first)
}

fn keys<'a>(
    names: impl Iterator<Item = &'a String>,
    orcid: &Option<String>,
    openalex: &Option<String>,
) -> Vec<String> {
    let mut v: Vec<_> = names.map(|s| format!("name:{}", name_key(s))).collect();
    if let Some(id) = orcid {
        v.push(format!("orcid:{id}"));
    }
    if let Some(id) = openalex {
        v.push(format!("openalex:{id}"));
    }
    v
}

pub(super) fn contributor_keys(byline: &[Contributor]) -> Vec<String> {
    byline
        .iter()
        .flat_map(|c| keys(std::iter::once(&c.name), &c.orcid, &c.openalex_id))
        .collect()
}

#[derive(sqlx::FromRow)]
struct Observation {
    paper_id: Uuid,
    source: String,
    contributors: Json<Vec<Contributor>>,
    topics: Vec<String>,
}

#[derive(Default)]
struct Context {
    seeded: bool,
    collaborators: BTreeSet<String>,
    institutions: BTreeSet<String>,
    topics: BTreeSet<String>,
}

impl Context {
    async fn load(conn: &mut PgConnection, author: &Author) -> Result<Self> {
        let mut ctx = Self::default();
        let confirmed: Vec<Uuid> = sqlx::query_scalar(
            "SELECT paper_id FROM scholar_authorships WHERE author_id=$1 AND status='confirmed'",
        )
        .bind(author.id)
        .fetch_all(&mut *conn)
        .await?;
        ctx.seeded = !confirmed.is_empty();
        if ctx.seeded {
            let names:Vec<String>=sqlx::query_scalar(
                "SELECT DISTINCT a.name FROM scholar_authorships l JOIN scholar_authors a ON a.id=l.author_id
                 WHERE l.paper_id=ANY($1) AND l.author_id<>$2 AND l.status='confirmed'")
                .bind(&confirmed).bind(author.id).fetch_all(&mut *conn).await?;
            ctx.collaborators.extend(names.iter().map(|s| name_key(s)));
            let observations: Vec<Observation> =
                sqlx::query_as("SELECT * FROM scholar_observations WHERE paper_id=ANY($1)")
                    .bind(&confirmed)
                    .fetch_all(&mut *conn)
                    .await?;
            for row in observations {
                ctx.topics
                    .extend(row.topics.iter().map(|s| s.to_lowercase()));
                if let Some(c) = matching_contributor(author, &row.contributors) {
                    ctx.institutions
                        .extend(c.affiliations.iter().map(|s| s.to_lowercase()));
                    ctx.collaborators.extend(
                        row.contributors
                            .iter()
                            .filter(|other| !same_name(author, other) && !strong(author, other))
                            .map(|other| name_key(&other.name)),
                    );
                }
            }
        }
        let names: Vec<String> = sqlx::query_scalar(
            "SELECT institution FROM scholar_affiliation_records WHERE author_id=$1",
        )
        .bind(author.id)
        .fetch_all(conn)
        .await?;
        ctx.institutions
            .extend(names.iter().map(|s| s.to_lowercase()));
        Ok(ctx)
    }

    fn rank(&self, author: &Author, row: &Observation) -> Option<(i32, String)> {
        let c = matching_contributor(author, &row.contributors)?;
        let mut reasons = vec![];
        let mut score = if strong(author, c) {
            if c.orcid.is_some() && c.orcid == author.orcid {
                reasons.push(format!("Matching ORCID {}", c.orcid.as_deref()?));
                95
            } else {
                reasons.push(format!(
                    "Matching OpenAlex ID {}",
                    c.openalex_id.as_deref()?
                ));
                90
            }
        } else if self.seeded {
            reasons.push(format!("Name or alias on byline: {}", c.name));
            35
        } else {
            return None;
        };
        if let Some(other) = row.contributors.iter().find(|other| {
            !same_name(author, other)
                && !strong(author, other)
                && self.collaborators.contains(&name_key(&other.name))
        }) {
            reasons.push(format!("Shared collaborator name: {}", other.name));
            score += 25;
        }
        if let Some(s) = c
            .affiliations
            .iter()
            .find(|s| self.institutions.contains(&s.to_lowercase()))
        {
            reasons.push(format!("Shared institution: {s}"));
            score += 15;
        }
        if let Some(s) = row
            .topics
            .iter()
            .find(|s| self.topics.contains(&s.to_lowercase()))
        {
            reasons.push(format!("Shared topic: {s}"));
            score += 10;
        }
        Some((score.min(100), reasons.join(". ")))
    }
}

pub(super) async fn locked_author(conn: &mut PgConnection, id: Uuid) -> Result<Author> {
    sqlx::query_scalar::<_, Json<Author>>(
        "SELECT to_jsonb(a) FROM scholar_authors a
         WHERE id=$1 AND redirect_to IS NULL FOR NO KEY UPDATE",
    )
    .bind(id)
    .fetch_optional(conn)
    .await?
    .map(|v| v.0)
    .ok_or(Error::NotFound)
}

// Re-evaluate only machine-generated links. A retained revision for withdrawn
// proposals makes an old approval fail, even if the evidence later returns.
pub(super) async fn refresh(
    conn: &mut PgConnection,
    id: Uuid,
    only: Option<Uuid>,
) -> Result<DiscoveryReport> {
    let mut author = locked_author(conn, id).await?;
    if author.openalex_id.is_none() {
        // Invalidate a seed-derived hint when any supporting paper is
        // unlinked. Adding another confirmed work does not change its basis.
        sqlx::query(
            "DELETE FROM scholar_discovery_hints h WHERE author_id=$1
          AND NOT h.seed_dois <@ ARRAY(SELECT i.value FROM scholar_authorships l
           JOIN scholar_paper_ids i ON i.paper_id=l.paper_id
           WHERE l.author_id=$1 AND l.status='confirmed' AND i.scheme='doi')",
        )
        .bind(id)
        .execute(&mut *conn)
        .await?;
        author.openalex_id = sqlx::query_scalar(
            "SELECT openalex_id FROM scholar_discovery_hints WHERE author_id=$1",
        )
        .bind(id)
        .fetch_optional(&mut *conn)
        .await?;
    }
    let match_keys = keys(
        std::iter::once(&author.name).chain(&author.aliases),
        &author.orcid,
        &author.openalex_id,
    );
    let rows: Vec<Observation> = sqlx::query_as(
        "SELECT o.* FROM scholar_observations o
          WHERE ($1::uuid IS NULL OR o.paper_id=$1) AND o.paper_id IN
            (SELECT paper_id FROM scholar_observations WHERE match_keys && $2)
          AND NOT EXISTS (SELECT 1 FROM scholar_authorships l WHERE l.paper_id=o.paper_id
                          AND l.author_id=$3 AND l.score IS NULL)
          ORDER BY o.paper_id, o.source",
    )
    .bind(only)
    .bind(match_keys)
    .bind(id)
    .fetch_all(&mut *conn)
    .await?;
    let mut groups = BTreeMap::<Uuid, Vec<Observation>>::new();
    for row in rows {
        groups.entry(row.paper_id).or_default().push(row);
    }
    let pending: Vec<Uuid> = sqlx::query_scalar(
        "SELECT paper_id FROM scholar_authorships WHERE author_id=$1 AND status='suggested'
         AND score IS NOT NULL AND ($2::uuid IS NULL OR paper_id=$2)",
    )
    .bind(id)
    .bind(only)
    .fetch_all(&mut *conn)
    .await?;
    for paper in pending {
        groups.entry(paper).or_default();
    }
    let mut report = DiscoveryReport::default();
    if groups.is_empty() {
        return Ok(report);
    }
    let ctx = Context::load(conn, &author).await?;
    let assigned:Vec<String>=sqlx::query_scalar(
        "SELECT unnest(array_remove(ARRAY[orcid,openalex_id],NULL)) FROM scholar_authors WHERE id<>$1")
        .bind(id).fetch_all(&mut *conn).await?;
    let assigned: BTreeSet<_> = assigned.into_iter().collect();
    report.scanned = groups.len();
    for (paper, observations) in groups {
        let conflict = observations.iter().any(|o| {
            o.contributors
                .iter()
                .any(|c| (strong(&author, c) || same_name(&author, c)) && conflicts(&author, c))
        });
        let claimed_elsewhere = observations.iter().any(|o| {
            matching_contributor(&author, &o.contributors).is_some_and(|person| {
                person
                    .orcid
                    .iter()
                    .chain(&person.openalex_id)
                    .any(|id| assigned.contains(id))
            })
        });
        let best = observations
            .iter()
            .filter(|_| !claimed_elsewhere)
            .filter_map(|row| {
                ctx.rank(&author, row)
                    .map(|(score, evidence)| (score, evidence, &row.source))
            })
            .filter(|(score, _, _)| !conflict || *score >= 90)
            .max_by_key(|t| t.0);
        let (status, score, evidence, source) = match best {
            Some((s, e, origin)) => ("suggested", s, e, origin.as_str()),
            None => (
                "withdrawn",
                0,
                "Matching evidence no longer applies".to_string(),
                "discovery",
            ),
        };
        let revision: Option<i64> = sqlx::query_scalar(
            "INSERT INTO scholar_authorships AS a (paper_id,author_id,status,revision,score,evidence,source)
             SELECT $1,$2,$3::text,1,$4,$5,$6 WHERE $3='suggested' OR EXISTS
               (SELECT 1 FROM scholar_authorships WHERE paper_id=$1 AND author_id=$2 AND score IS NOT NULL)
             ON CONFLICT (paper_id,author_id) DO UPDATE SET status=excluded.status,
               revision=a.revision+1,score=excluded.score,evidence=excluded.evidence,source=excluded.source
             WHERE a.score IS NOT NULL AND a.status IN ('suggested','withdrawn')
                AND (a.status,a.score,a.evidence,a.source) IS DISTINCT FROM
                    (excluded.status,excluded.score,excluded.evidence,excluded.source)
             RETURNING revision")
            .bind(paper).bind(id).bind(status).bind(score).bind(&evidence).bind(source)
            .fetch_optional(&mut *conn).await?;
        if let Some(revision) = revision {
            sqlx::query(
                "INSERT INTO scholar_events(actor,action,entity_id,details)
                VALUES ('discovery','authorship.changed',$1,$2)",
            )
            .bind(paper)
            .bind(json!({"link":{"id":id,"status":status,"revision":revision},
                    "score":score,"evidence":evidence,"source":source}))
            .execute(&mut *conn)
            .await?;
            if status == "suggested" {
                report.suggested += 1;
            }
        }
    }
    report.skipped = report.scanned - report.suggested;
    Ok(report)
}

// Evaluate each affected profile once per batch, including matches that
// disappeared. Acquire the locks in UUID order before updating any links.
async fn affected(
    conn: &mut PgConnection,
    papers: &[Uuid],
    target: Option<Uuid>,
) -> Result<BTreeMap<Uuid, Option<Uuid>>> {
    let people: Vec<(Json<Author>, Option<String>, bool, bool)> = sqlx::query_as(
        "SELECT to_jsonb(a),h.openalex_id,
            EXISTS (SELECT 1 FROM scholar_authorships l WHERE l.author_id=a.id
                     AND l.paper_id=ANY($1) AND l.status='confirmed'),
            EXISTS (SELECT 1 FROM scholar_authorships l WHERE l.author_id=a.id
                     AND l.paper_id=ANY($1) AND l.status='suggested' AND score IS NOT NULL)
         FROM scholar_authors a LEFT JOIN scholar_discovery_hints h ON a.id=h.author_id
         WHERE a.redirect_to IS NULL",
    )
    .bind(papers)
    .fetch_all(&mut *conn)
    .await?;
    let byline_keys: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT unnest(match_keys) FROM scholar_observations WHERE paper_id=ANY($1)",
    )
    .bind(papers)
    .fetch_all(&mut *conn)
    .await?;
    let byline_keys: BTreeSet<_> = byline_keys.into_iter().collect();
    let mut affected = BTreeMap::new();
    for (Json(author), hint, confirmed, pending) in people {
        if confirmed || target == Some(author.id) {
            affected.insert(author.id, None);
        } else if pending
            || keys(
                std::iter::once(&author.name).chain(&author.aliases),
                &author.orcid,
                &author.openalex_id.or(hint),
            )
            .iter()
            .any(|key| byline_keys.contains(key))
        {
            let only = match papers {
                [paper] => Some(*paper),
                _ => None,
            };
            affected.insert(author.id, only);
        }
    }
    // A merge can commit between candidate selection and the row locks.
    // Retry against the survivor instead of reviving a retired suggestion.
    let locked = sqlx::query_scalar::<_, Uuid>(
        "SELECT id FROM scholar_authors WHERE id=ANY($1) AND redirect_to IS NULL
         ORDER BY id FOR NO KEY UPDATE",
    )
    .bind(affected.keys().copied().collect::<Vec<_>>())
    .fetch_all(conn)
    .await?;
    if locked.len() != affected.len() {
        return Err(Error::Conflict(
            "author merged during discovery, retry the import".into(),
        ));
    }
    Ok(affected)
}

pub(super) async fn observed(conn: &mut PgConnection, paper: Uuid) -> Result<()> {
    for (id, only) in affected(conn, &[paper], None).await? {
        refresh(conn, id, only).await?;
    }
    Ok(())
}

// Serialize explicit identifier changes with provider hint assignment. An
// inferred identity never prevents a curator from assigning a verified ID.
pub(super) async fn lock_identities(conn: &mut PgConnection) -> Result<()> {
    sqlx::query("SELECT pg_advisory_xact_lock(71281, 1)")
        .execute(conn)
        .await?;
    Ok(())
}

pub(super) async fn claim_identity(conn: &mut PgConnection, author: &Author) -> Result<()> {
    let identifiers = keys(std::iter::empty(), &author.orcid, &author.openalex_id);
    if identifiers.is_empty() {
        return Ok(());
    }
    // Even without a provider hint, a byline may already have generated
    // name-only suggestions for another person. Retire those stale revisions.
    let displaced: Vec<Uuid> = sqlx::query_scalar(
        "WITH revoked AS (
           DELETE FROM scholar_discovery_hints WHERE openalex_id=$1 AND author_id<>$2
           RETURNING author_id
         )
         SELECT author_id FROM revoked
         UNION SELECT l.author_id FROM scholar_authorships l
           JOIN scholar_observations o ON l.paper_id=o.paper_id
           WHERE l.author_id<>$2 AND l.status='suggested' AND l.score IS NOT NULL
             AND o.match_keys && $3
         ORDER BY author_id",
    )
    .bind(&author.openalex_id)
    .bind(author.id)
    .bind(identifiers)
    .fetch_all(&mut *conn)
    .await?;
    for other in displaced {
        refresh(conn, other, None).await?;
    }
    Ok(())
}

pub(super) async fn profile_changed(conn: &mut PgConnection, author: Uuid) -> Result<()> {
    sqlx::query("DELETE FROM scholar_discovery_hints WHERE author_id=$1")
        .bind(author)
        .execute(&mut *conn)
        .await?;
    refresh(conn, author, None).await?;
    Ok(())
}

pub(super) async fn seeds(conn: &mut PgConnection, id: Uuid) -> Result<Vec<String>> {
    Ok(sqlx::query_scalar(
        "SELECT i.value FROM scholar_paper_ids i JOIN scholar_authorships l ON i.paper_id=l.paper_id
         WHERE l.author_id=$1 AND l.status='confirmed' AND i.scheme='doi' ORDER BY i.value LIMIT 3")
        .bind(id).fetch_all(conn).await?)
}

impl Store {
    pub async fn suggestions(&self, id: Uuid) -> Result<Vec<Suggestion>> {
        self.author(id).await?;
        Ok(sqlx::query_scalar::<_, Json<Suggestion>>(
            "SELECT jsonb_build_object('paper',to_jsonb(r),'revision',l.revision,
               'evidence',l.evidence,'score',l.score,'source',coalesce(l.source,'manual'))
             FROM scholar_authorships l JOIN scholar_records r ON r.id=l.paper_id
             WHERE author_id=$1 AND status='suggested'
             ORDER BY l.score DESC NULLS LAST,r.year DESC NULLS LAST,r.title,r.id",
        )
        .bind(id)
        .fetch_all(&self.pool)
        .await?
        .into_iter()
        .map(|row| row.0)
        .collect())
    }

    pub async fn discover(&self, id: Uuid, request: Discovery) -> Result<DiscoveryReport> {
        let limit = request.limit.unwrap_or(50);
        if !(1..=100).contains(&limit) {
            return Err(Error::Invalid("limit must be 1..100".into()));
        }
        if matches!(request.provider, Provider::Local) {
            let mut tx = self.pool.begin().await?;
            let report = refresh(&mut tx, id, None).await?;
            tx.commit().await?;
            return Ok(report);
        }
        let author = self.author(id).await?;
        let dois = seeds(&mut *self.pool.acquire().await?, id).await?;
        // Never hold database locks or an open transaction over a network call.
        let (resolved, papers) = super::openalex::discover(&author, &dois, limit).await?;
        self.apply_discoveries(&author, &dois, resolved, papers)
            .await
    }

    async fn apply_discoveries(
        &self,
        author: &Author,
        dois: &[String],
        resolved: String,
        papers: Vec<super::PaperInput>,
    ) -> Result<DiscoveryReport> {
        let mut tx = self.pool.begin().await?;
        let report = apply_page(&mut tx, author, dois, resolved, papers).await?;
        tx.commit().await?;
        Ok(report)
    }
}

pub(super) async fn apply_page(
    conn: &mut PgConnection,
    author: &Author,
    dois: &[String],
    resolved: String,
    papers: Vec<super::PaperInput>,
) -> Result<DiscoveryReport> {
    // Serialize provider batches. All works in a response are committed
    // together, including their evidence and the curator's review inbox.
    lock_identities(conn).await?;
    let target_orcid = papers
        .iter()
        .flat_map(|p| p.contributors.iter().flatten())
        .filter(|c| c.openalex_id.as_deref() == Some(&resolved))
        .find_map(|c| c.orcid.clone());
    let mut ids = Vec::with_capacity(papers.len());
    for paper in papers {
        ids.push(super::ingest::write(conn, paper, "openalex").await?);
    }
    let profiles = affected(conn, &ids, Some(author.id)).await?;
    let current = locked_author(conn, author.id).await?;
    if current.revision != author.revision || seeds(conn, author.id).await? != dois {
        return Err(Error::Conflict(
            "profile or seed papers changed during discovery".into(),
        ));
    }
    let other: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT 1 FROM scholar_authors a
              LEFT JOIN scholar_discovery_hints h ON a.id=h.author_id
              WHERE (a.openalex_id=$1 OR h.openalex_id=$1 OR a.orcid=$3) AND a.id<>$2)",
    )
    .bind(&resolved)
    .bind(author.id)
    .bind(target_orcid)
    .fetch_one(&mut *conn)
    .await?;
    if other {
        return Err(Error::Conflict(
            "OpenAlex identity belongs to another profile".into(),
        ));
    }
    if author.openalex_id.is_none() {
        sqlx::query(
            "INSERT INTO scholar_discovery_hints(author_id,openalex_id,seed_dois)
                VALUES ($1,$2,$3) ON CONFLICT(author_id) DO UPDATE SET
                openalex_id=excluded.openalex_id,seed_dois=excluded.seed_dois",
        )
        .bind(author.id)
        .bind(&resolved)
        .bind(if author.orcid.is_some() {
            &[][..]
        } else {
            dois
        })
        .execute(&mut *conn)
        .await?;
    }
    for (id, only) in profiles {
        if id != author.id {
            refresh(conn, id, only).await?;
        }
    }
    let mut report = refresh(conn, author.id, None).await?;
    report.openalex_id = Some(resolved);
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::knowledge::{
        CorrectionDecision, CorrectionRequest, Decision, Filter, PaperInput, Status,
    };
    use sqlx::PgPool;

    fn work(id: &str) -> PaperInput {
        serde_json::from_value(json!({
            "openalex_id":id,"title":"Ice clouds","year":2023,
            "contributors":[{"name":"A. Rivera","openalex_id":"A123"}],
            "topics":["Clouds"]
        }))
        .unwrap()
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn merged_profiles_cannot_be_revived_by_discovery_or_stale_edits(
        pool: PgPool,
    ) -> Result<()> {
        let db = Store::from_pool(pool);
        let source = Uuid::new_v4();
        let original = json!({"id":source,"name":"A. Rivera"});
        let old = db
            .create_author(serde_json::from_value(original.clone()).unwrap(), "curator")
            .await?;
        let target = db
            .create_author(
                serde_json::from_value(json!({"name":"Ana Rivera","openalex_id":"A123"})).unwrap(),
                "curator",
            )
            .await?
            .id;
        let request = CorrectionRequest::Merge { source, target };
        let preview = db.preview_correction(request.clone()).await?;
        db.apply_correction(
            CorrectionDecision {
                request,
                token: preview["token"].as_str().unwrap().into(),
                evidence: "Reviewed the same institution and researcher page".into(),
            },
            "curator",
        )
        .await?;

        // A provider lookup began before the merge. Nothing from its response
        // may survive the rejected transaction, including newly imported works.
        assert!(matches!(
            db.apply_discoveries(&old, &[], "A123".into(), vec![work("W456")])
                .await,
            Err(Error::NotFound)
        ));
        let inventory = db.inventory().await?;
        assert_eq!((inventory.profiles, inventory.papers), (1, 0));
        assert_eq!(db.authors().await?.len(), 1);
        assert!(matches!(db.author(source).await, Err(Error::NotFound)));
        assert!(matches!(db.trajectory(source).await, Err(Error::NotFound)));
        assert!(matches!(db.suggestions(source).await, Err(Error::NotFound)));
        assert!(matches!(
            db.discover(source, Discovery::default()).await,
            Err(Error::NotFound)
        ));
        assert!(matches!(
            db.create_author(serde_json::from_value(original).unwrap(), "curator")
                .await,
            Err(Error::Conflict(_))
        ));
        let edit = serde_json::from_value(json!({
            "name":"A. Rivera", "expected_revision":old.revision
        }))
        .unwrap();
        assert!(matches!(
            db.update_author(source, edit, "curator").await,
            Err(Error::NotFound)
        ));
        let affiliation = serde_json::from_value(json!({
            "institution":"Michigan", "start_year":2023, "evidence":"CV"
        }))
        .unwrap();
        assert!(matches!(
            db.add_affiliation(source, affiliation, "curator").await,
            Err(Error::NotFound)
        ));

        // The old display name can still identify the survivor on new imports.
        let paper = db.import(work("W456"), "curator").await?;
        let entry = db.bylines(paper.id).await?.remove(0);
        let matches = db.byline_candidates(entry.id).await?.candidates;
        assert_eq!(matches.len(), 1);
        assert_eq!(matches[0].author.id, target);
        assert_eq!(db.suggestions(target).await?[0].paper.id, paper.id);
        let stale = Decision {
            expected_revision: 0,
            status: Status::Suggested,
            evidence: Some("Old profile".into()),
        };
        assert!(matches!(
            db.decide(paper.id, source, stale, "agent").await,
            Err(Error::NotFound)
        ));
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn provider_matches_are_reviewable_and_retries_preserve_human_choices(
        pool: PgPool,
    ) -> Result<()> {
        let db = Store::from_pool(pool);
        let author = db
            .create_author(
                serde_json::from_value(json!({"name":"Ana Rivera"})).unwrap(),
                "curator",
            )
            .await?;
        let seed = db
            .import(
                serde_json::from_value(json!({"title":"Seed","doi":"10.1234/seed"})).unwrap(),
                "curator",
            )
            .await?;
        db.decide(
            seed.id,
            author.id,
            Decision {
                expected_revision: 0,
                status: Status::Confirmed,
                evidence: None,
            },
            "curator",
        )
        .await?;
        let dois = vec!["10.1234/seed".into()];
        let fetch = || {
            db.apply_discoveries(
                &author,
                &dois,
                "A123".into(),
                vec![work("W456"), work("W457")],
            )
        };
        assert_eq!(fetch().await?.suggested, 2);
        assert_eq!(fetch().await?.suggested, 0);
        let inbox = db.suggestions(author.id).await?;
        assert_eq!(inbox.len(), 2);
        let first = &inbox[0];
        assert_eq!(first.source, "OpenAlex");
        assert_eq!(first.score, Some(90));
        assert!(first.paper.external_items.is_empty());
        assert!(db.author(author.id).await?.openalex_id.is_none());
        assert_eq!(db.trajectory(author.id).await?.papers.len(), 1);
        db.decide(
            first.paper.id,
            author.id,
            Decision {
                expected_revision: first.revision,
                status: Status::Rejected,
                evidence: None,
            },
            "curator",
        )
        .await?;
        assert_eq!(fetch().await?.suggested, 0);
        assert_eq!(db.suggestions(author.id).await?.len(), 1);
        db.decide(
            seed.id,
            author.id,
            Decision {
                expected_revision: 1,
                status: Status::Unlinked,
                evidence: None,
            },
            "curator",
        )
        .await?;
        assert!(db.suggestions(author.id).await?.is_empty());
        assert!(matches!(fetch().await, Err(Error::Conflict(_))));
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn provider_identity_and_metadata_conflicts_roll_back_entire_batch(
        pool: PgPool,
    ) -> Result<()> {
        let db = Store::from_pool(pool);
        let author = db
            .create_author(
                serde_json::from_value(json!({"name":"Ana","openalex_id":"A123"})).unwrap(),
                "curator",
            )
            .await?;
        db.create_author(
            serde_json::from_value(json!({"name":"Ben","orcid":"0000-0002-1825-0097"})).unwrap(),
            "curator",
        )
        .await?;
        let mut other = work("W456");
        other.contributors.as_mut().unwrap()[0].orcid = Some("0000-0002-1825-0097".into());
        let mut a = work("W457");
        let mut b = work("W458");
        a.doi = Some("10.1000/shared".into());
        b.doi = a.doi.clone();
        for batch in [vec![other], vec![a, b]] {
            let result = db
                .apply_discoveries(&author, &[], "A123".into(), batch)
                .await;
            assert!(matches!(result, Err(Error::Conflict(_))));
            assert!(db.papers(Filter::default()).await?.is_empty());
            assert!(db.suggestions(author.id).await?.is_empty());
        }
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn provider_changes_refresh_coauthors_and_saved_ids_override_hints(
        pool: PgPool,
    ) -> Result<()> {
        let db = Store::from_pool(pool);
        let first = db
            .create_author(
                serde_json::from_value(json!({"name":"Ana","orcid":"0000-0002-1825-0097"}))
                    .unwrap(),
                "curator",
            )
            .await?;
        let second = db
            .create_author(
                serde_json::from_value(json!({"name":"Ben","openalex_id":"A321"})).unwrap(),
                "curator",
            )
            .await?;
        let mut paper = work("W123");
        paper
            .contributors
            .as_mut()
            .unwrap()
            .push(serde_json::from_value(json!({"name":"Ben","openalex_id":"A321"})).unwrap());
        db.apply_discoveries(&first, &[], "A123".into(), vec![paper])
            .await?;
        let stale = db.suggestions(second.id).await?.pop().unwrap();
        assert_eq!(db.suggestions(first.id).await?.len(), 1);
        db.apply_discoveries(&first, &[], "A123".into(), vec![work("W123")])
            .await?;
        assert!(db.suggestions(second.id).await?.is_empty());
        assert!(matches!(
            db.decide(
                stale.paper.id,
                second.id,
                Decision {
                    status: Status::Confirmed,
                    expected_revision: stale.revision,
                    evidence: None
                },
                "curator"
            )
            .await,
            Err(Error::Conflict(_))
        ));
        let verified = db
            .create_author(
                serde_json::from_value(json!({"name":"Rivera","openalex_id":"A123"})).unwrap(),
                "curator",
            )
            .await?;
        assert!(db.suggestions(first.id).await?.is_empty());
        assert_eq!(db.suggestions(verified.id).await?.len(), 1);
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn claiming_an_orcid_invalidates_a_namesakes_pending_approval(
        pool: PgPool,
    ) -> Result<()> {
        let db = Store::from_pool(pool);
        let weak = db
            .create_author(
                serde_json::from_value(json!({"name":"A. Rivera"})).unwrap(),
                "curator",
            )
            .await?;
        let seed = db.import(work("W100"), "curator").await?;
        db.decide(
            seed.id,
            weak.id,
            Decision {
                status: Status::Confirmed,
                expected_revision: 0,
                evidence: None,
            },
            "curator",
        )
        .await?;
        let mut candidate = work("W101");
        candidate.contributors.as_mut().unwrap()[0].orcid = Some("0000-0002-1825-0097".into());
        let pending = db.import(candidate, "curator").await?;
        let revision = db.suggestions(weak.id).await?[0].revision;
        let verified = db
            .create_author(
                serde_json::from_value(json!({"name":"A. Rivera","orcid":"0000-0002-1825-0097"}))
                    .unwrap(),
                "curator",
            )
            .await?;
        assert!(db.suggestions(weak.id).await?.is_empty());
        assert_eq!(db.suggestions(verified.id).await?.len(), 1);
        assert!(matches!(
            db.decide(
                pending.id,
                weak.id,
                Decision {
                    status: Status::Confirmed,
                    expected_revision: revision,
                    evidence: None
                },
                "curator"
            )
            .await,
            Err(Error::Conflict(_))
        ));
        Ok(())
    }
}
