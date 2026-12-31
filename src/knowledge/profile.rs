//! A person's career beside their verified papers. Identifiers and positions
//! carry a review status. A read uses one snapshot and never starts collection.
use super::{
    authors, discovery, ingest::clean, relations, trajectory, Author, Error, Result, Store,
};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{types::Json, PgConnection};
use std::collections::BTreeMap;
use std::sync::LazyLock;
use uuid::Uuid;

mod compare;
mod lineage;
mod registry;
mod removal;
mod runs;
mod sections;
mod sources;
mod traced;
mod works;
pub use compare::Origin;
pub use lineage::{MentorKind, MentorshipInput};
pub use removal::RemovalInput;
pub use runs::ProfileRunOptions;
pub use traced::{ClaimInput, SnapshotInput, SourceDecision, SourceInput, SourceVerdict};
pub use works::GapInput;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, sqlx::Type)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub enum PositionKind {
    Undergraduate,
    Masters,
    Doctoral,
    Postdoctoral,
    Faculty,
    ResearchStaff,
    Visiting,
    Emeritus,
    Industry,
    Other,
}

/// The first three states are set by comparison rules. Only a curator
/// decision sets the last two.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, sqlx::Type)]
#[serde(rename_all = "lowercase")]
#[sqlx(type_name = "text", rename_all = "lowercase")]
pub enum FactStatus {
    Reported,
    Corroborated,
    Conflicting,
    Accepted,
    Rejected,
}

#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize, sqlx::Type,
)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub enum IdentifierScheme {
    Wikidata,
    Isni,
    Astrogen,
    Mgp,
    Scopus,
    GoogleScholar,
    Linkedin,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PositionInput {
    pub institution: String,
    pub ror: Option<String>,
    pub kind: PositionKind,
    pub title: Option<String>,
    pub department: Option<String>,
    pub research_group: Option<String>,
    /// Omit an unknown start. A month needs its year.
    pub start_year: Option<i32>,
    pub start_month: Option<i32>,
    pub end_year: Option<i32>,
    pub end_month: Option<i32>,
    /// The day an open-ended position was last seen, as YYYY-MM-DD.
    pub current_as_of: Option<String>,
    pub evidence: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FactDecision {
    pub status: FactStatus,
    pub expected_revision: i64,
    pub evidence: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct IdentifierInput {
    pub scheme: IdentifierScheme,
    pub value: String,
    pub evidence: String,
}

/// One fact and the revision the curator saw.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewedPosition {
    pub id: Uuid,
    pub expected_revision: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewedIdentifier {
    pub scheme: IdentifierScheme,
    pub value: String,
    pub expected_revision: i64,
}

/// Accept every listed corroborated fact of one person in a single decision.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FactsAccepted {
    #[serde(default)]
    pub positions: Vec<ReviewedPosition>,
    #[serde(default)]
    pub identifiers: Vec<ReviewedIdentifier>,
    pub evidence: String,
}

const POSITION: &str = "jsonb_build_object('id',p.id,'author_id',p.author_id,
    'institution',jsonb_build_object('id',i.id,'name',i.name,'ror',i.ror),
    'kind',p.kind,'title',p.title,'department',p.department,'research_group',p.research_group,
    'start_year',p.start_year,'start_month',p.start_month,
    'end_year',p.end_year,'end_month',p.end_month,'current_as_of',p.current_as_of,
    'status',p.status,'revision',p.revision,'evidence',p.evidence,'source','position')";

fn optional(value: &mut Option<String>, limit: usize, field: &str) -> Result<()> {
    value.as_mut().map_or(Ok(()), |v| clean(v, limit, field))
}

fn date(value: &str) -> bool {
    static DATE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new("^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$").unwrap()
    });
    DATE.is_match(value)
}

impl PositionInput {
    fn normalize(&mut self) -> Result<()> {
        clean(&mut self.institution, 512, "institution")?;
        clean(&mut self.evidence, 8192, "evidence")?;
        optional(&mut self.title, 512, "title")?;
        optional(&mut self.department, 512, "department")?;
        optional(&mut self.research_group, 512, "research group")?;
        if let Some(ror) = &mut self.ror {
            relations::normalize_ror(ror)?;
        }
        let year = |y: Option<i32>| y.is_none_or(|y| (1..=9999).contains(&y));
        let month =
            |m: Option<i32>, y: Option<i32>| m.is_none_or(|m| y.is_some() && (1..=12).contains(&m));
        let ordered = match (self.start_year, self.end_year) {
            (Some(start), Some(end)) => {
                end > start
                    || (end == start
                        && self.end_month.unwrap_or(12) >= self.start_month.unwrap_or(1))
            }
            _ => true,
        };
        if !year(self.start_year)
            || !year(self.end_year)
            || !month(self.start_month, self.start_year)
            || !month(self.end_month, self.end_year)
            || !ordered
        {
            return Err(Error::Invalid("invalid position dates".into()));
        }
        if let Some(day) = &mut self.current_as_of {
            *day = day.trim().to_owned();
            if !date(day) || self.end_year.is_some() {
                return Err(Error::Invalid(
                    "current_as_of needs a YYYY-MM-DD date and an open end".into(),
                ));
            }
        }
        Ok(())
    }
}

/// Store the bare identifier. A profile URL is accepted and reduced to it.
pub(super) fn identifier(scheme: IdentifierScheme, raw: &str) -> Result<String> {
    static FORMATS: LazyLock<[Regex; 4]> = LazyLock::new(|| {
        [
            "^Q[1-9][0-9]{0,11}$",
            "^[1-9][0-9]{0,11}$",
            "^[A-Za-z0-9_-]{12}$",
            "^[a-z0-9_%-]{3,128}$",
        ]
        .map(|pattern| Regex::new(pattern).unwrap())
    });
    let invalid = || Error::Invalid("invalid identifier for this scheme".into());
    let raw = raw.trim().trim_end_matches('/');
    let strip = |prefixes: &[&str]| {
        prefixes
            .iter()
            .find_map(|p| raw.strip_prefix(p))
            .unwrap_or(raw)
            .to_owned()
    };
    let (value, format) = match scheme {
        IdentifierScheme::Wikidata => (
            strip(&[
                "https://www.wikidata.org/wiki/",
                "http://www.wikidata.org/entity/",
                "https://www.wikidata.org/entity/",
            ]),
            0,
        ),
        IdentifierScheme::Isni => {
            // ISNI and ORCID share one number space and check digit.
            let digits: String = strip(&["https://isni.org/isni/"])
                .chars()
                .filter(|c| !c.is_whitespace())
                .collect();
            if digits.len() != 16 || authors::orcid(&digits).is_err() {
                return Err(invalid());
            }
            return Ok(digits.to_ascii_uppercase());
        }
        IdentifierScheme::Astrogen | IdentifierScheme::Mgp | IdentifierScheme::Scopus => {
            (raw.to_owned(), 1)
        }
        IdentifierScheme::GoogleScholar => {
            let rest = strip(&["https://scholar.google.com/citations?user="]);
            (rest.split('&').next().unwrap_or_default().to_owned(), 2)
        }
        IdentifierScheme::Linkedin => (
            strip(&["https://www.linkedin.com/in/", "https://linkedin.com/in/"])
                .to_ascii_lowercase(),
            3,
        ),
    };
    if !FORMATS[format].is_match(&value) {
        return Err(invalid());
    }
    Ok(value)
}

/// Shared catalogue facts about one person. A private library reads accepted
/// rows and those two independent origins agree on, without curator evidence.
pub(super) async fn facts(
    conn: &mut PgConnection,
    author: &Author,
    reader: bool,
) -> Result<(Vec<Value>, Vec<Value>)> {
    let mut identifiers = Vec::new();
    for (scheme, value) in [("orcid", &author.orcid), ("openalex", &author.openalex_id)] {
        if let Some(value) = value {
            identifiers.push(json!({"scheme":scheme,"value":value,"status":"accepted"}));
        }
    }
    let more: Vec<Value> = sqlx::query_scalar(
        "SELECT to_jsonb(x) - 'author_id' - 'created_at' - 'decided_at'
            - CASE WHEN $2 THEN ARRAY['evidence','revision'] ELSE '{}'::text[] END
         FROM scholar_person_ids x
         WHERE author_id=$1 AND status<>'rejected'
           AND (NOT $2 OR status IN ('accepted','corroborated'))
         ORDER BY scheme,value",
    )
    .bind(author.id)
    .bind(reader)
    .fetch_all(&mut *conn)
    .await?;
    identifiers.extend(more);
    // An earlier affiliation without a matching position reads as an accepted
    // position of unknown kind. Rejected rows stay in the audit history only.
    let positions = sqlx::query_scalar(&format!(
        "SELECT x.item - CASE WHEN $2 THEN ARRAY['evidence','revision','author_id']
                              ELSE '{{}}'::text[] END
         FROM (
           SELECT {POSITION} AS item, p.start_year, p.start_month, i.name, p.id
           FROM scholar_positions p JOIN scholar_institutions i ON i.id=p.institution_id
           WHERE p.author_id=$1 AND p.status<>'rejected'
             AND (NOT $2 OR p.status IN ('accepted','corroborated'))
           UNION ALL
           SELECT jsonb_build_object('id',NULL,'author_id',a.author_id,
               'institution',jsonb_build_object('id',i.id,'name',i.name,'ror',i.ror),
               'kind','other','title',NULL,'department',a.department,
               'research_group',a.research_group,'start_year',a.start_year,'start_month',NULL,
               'end_year',a.end_year,'end_month',NULL,'current_as_of',NULL,
               'status','accepted','revision',NULL,'evidence',a.evidence,'source','affiliation'),
             a.start_year, NULL, i.name, NULL
           FROM scholar_affiliations a JOIN scholar_institutions i ON i.id=a.institution_id
           WHERE a.author_id=$1 AND NOT EXISTS (SELECT FROM scholar_positions p
             WHERE p.author_id=a.author_id AND p.institution_id=a.institution_id
               AND p.start_year=a.start_year AND p.status='accepted')
         ) x ORDER BY x.start_year NULLS LAST, x.start_month NULLS FIRST, x.name, x.id"
    ))
    .bind(author.id)
    .bind(reader)
    .fetch_all(conn)
    .await?;
    Ok((identifiers, positions))
}

/// The open-ended position that started last. An accepted one wins a tie.
fn current(positions: &[Value]) -> Option<&Value> {
    positions
        .iter()
        .filter(|p| p["end_year"].is_null() && !p["current_as_of"].is_null())
        .max_by_key(|p| {
            (
                p["start_year"].as_i64().unwrap_or(0),
                p["start_month"].as_i64().unwrap_or(0),
                p["status"] == "accepted",
            )
        })
}

/// Count papers per year in ascending order. Undated papers have no year.
pub(super) fn publications(years: impl Iterator<Item = Option<i32>>) -> Value {
    let mut by_year = BTreeMap::new();
    let (mut confirmed, mut dated) = (0, 0);
    for year in years {
        confirmed += 1;
        if let Some(year) = year {
            dated += 1;
            *by_year.entry(year).or_insert(0) += 1;
        }
    }
    json!({
        "confirmed": confirmed,
        "dated": dated,
        "first_year": by_year.keys().next(),
        "last_year": by_year.keys().next_back(),
        "by_year": by_year.iter().map(|(year, count)| json!({"year":year,"count":count}))
            .collect::<Vec<_>>(),
    })
}

pub(super) fn assemble(
    author: Value,
    identifiers: Vec<Value>,
    positions: Vec<Value>,
    publications: Value,
    reported: Vec<Value>,
    sections: Vec<Value>,
    lineage: Value,
) -> Value {
    json!({
        "author": author,
        "identifiers": identifiers,
        "current": current(&positions),
        "positions": positions,
        "reported_institutions": reported,
        "publications": publications,
        "lineage": lineage,
        "sections": sections,
    })
}

/// Accepted and corroborated mentors and trainees for a private library. A
/// person who is not an author in that library is a name and nothing else.
pub(super) async fn trained(conn: &mut PgConnection, author: Uuid) -> Result<Value> {
    let mut summary = lineage::summary(conn, author, true).await?;
    let people = |summary: &Value| -> Vec<Uuid> {
        ["mentors", "trainees"]
            .iter()
            .flat_map(|side| summary[side].as_array().into_iter().flatten())
            .filter_map(|link| serde_json::from_value(link["person"]["id"].clone()).ok())
            .collect()
    };
    let visible: Vec<Uuid> = sqlx::query_scalar(
        "SELECT DISTINCT (a->>'id')::uuid FROM scholar_library_records r,
            jsonb_array_elements(r.authors) a WHERE (a->>'id')::uuid=ANY($1)",
    )
    .bind(people(&summary))
    .fetch_all(conn)
    .await?;
    for side in ["mentors", "trainees"] {
        for link in summary[side].as_array_mut().into_iter().flatten() {
            let id: Option<Uuid> = serde_json::from_value(link["person"]["id"].clone()).ok();
            if !id.is_some_and(|id| visible.contains(&id)) {
                link["person"] = json!({"name": link["person"]["name"]});
            }
        }
    }
    Ok(summary)
}

/// After a split, drop each support that ties a claim in one person's source
/// to a fact of the other. The next comparison weighs what is left.
pub(super) async fn detach_support(conn: &mut PgConnection, pair: &[Uuid]) -> Result<()> {
    sources::curator(conn).await?;
    sqlx::query(
        "DELETE FROM scholar_profile_support u
         USING scholar_profile_claims c, scholar_profile_snapshots n, scholar_profile_sources s
         WHERE c.id=u.claim_id AND n.id=c.snapshot_id AND s.id=n.source_id
           AND s.author_id=ANY($1) AND NOT (
               EXISTS (SELECT FROM scholar_positions p
                       WHERE p.id=u.position_id AND p.author_id=s.author_id)
            OR EXISTS (SELECT FROM scholar_person_ids x WHERE x.scheme=u.id_scheme
                       AND x.value=u.id_value AND x.author_id=s.author_id)
            OR EXISTS (SELECT FROM scholar_mentorships m WHERE m.id=u.mentorship_id
                       AND s.author_id IN (m.mentor_id,m.mentee_id)))",
    )
    .bind(pair)
    .execute(conn)
    .await?;
    Ok(())
}

/// Re-evaluate progress after a merge, a split or an undo moved facts.
pub(super) async fn refresh_progress(conn: &mut PgConnection, authors: &[Uuid]) -> Result<()> {
    for id in authors {
        let touched: bool = sqlx::query_scalar(
            "SELECT EXISTS (SELECT FROM scholar_profile_sections WHERE author_id=$1)
                 OR EXISTS (SELECT FROM scholar_profile_sources WHERE author_id=$1)",
        )
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
        match discovery::locked_author(conn, *id).await {
            Ok(author) if touched => sources::evaluate(conn, &author, None, false).await?,
            Ok(_) | Err(Error::NotFound) => {}
            Err(other) => return Err(other),
        }
    }
    Ok(())
}

/// The state of each part of a profile. A private reader gets no reasons.
pub(super) async fn progress(
    conn: &mut PgConnection,
    author: Uuid,
    reader: bool,
) -> Result<Vec<Value>> {
    let mut rows = sections::read(conn, author).await?;
    if reader {
        for row in &mut rows {
            *row = json!({"section":row["section"],"state":row["state"],
                          "checked_at":row["checked_at"]});
        }
    }
    Ok(rows)
}

async fn position(conn: &mut PgConnection, id: Uuid) -> Result<Value> {
    sqlx::query_scalar(&format!(
        "SELECT {POSITION} FROM scholar_positions p
         JOIN scholar_institutions i ON i.id=p.institution_id WHERE p.id=$1"
    ))
    .bind(id)
    .fetch_optional(conn)
    .await?
    .ok_or(Error::NotFound)
}

pub(super) async fn event(
    conn: &mut PgConnection,
    actor: &str,
    action: &str,
    author: Uuid,
    details: &Value,
) -> Result<()> {
    sqlx::query("INSERT INTO scholar_events(actor,action,entity_id,details) VALUES ($1,$2,$3,$4)")
        .bind(actor)
        .bind(action)
        .bind(author)
        .bind(Json(details))
        .execute(conn)
        .await?;
    Ok(())
}

impl Store {
    /// Read identifiers, the dated career and publication counts together.
    /// Institutions printed on papers are reported separately. They never
    /// become positions, because a byline does not establish employment dates.
    pub async fn profile(&self, id: Uuid) -> Result<Value> {
        let (mut tx, author, entries) = self
            .confirmed_snapshot::<trajectory::Entry>(id, trajectory::ENTRY_COLUMNS)
            .await?;
        // The lineage standing counts claims of current snapshots. Without this
        // the restricted database role sees none of them.
        sources::curator(&mut tx).await?;
        let (identifiers, positions) = facts(&mut tx, &author, false).await?;
        let mut sections = progress(&mut tx, id, false).await?;
        let known = works::summary(&mut tx, id).await?;
        let removed = removal::marker(&mut tx, id).await?;
        // Sole, lead, senior and contributing papers by reviewed position.
        let tiers: Value = sqlx::query_scalar(
            "SELECT jsonb_build_object(
                'A',count(*) FILTER (WHERE t.tier='A'),'B',count(*) FILTER (WHERE t.tier='B'),
                'C',count(*) FILTER (WHERE t.tier='C'),'D',count(*) FILTER (WHERE t.tier='D'),
                'unplaced',(SELECT count(*) FROM scholar_authorships a
                            WHERE a.author_id=$1 AND a.status='confirmed') - count(*))
             FROM scholar_author_tiers t WHERE t.author_id=$1",
        )
        .bind(id)
        .fetch_one(&mut *tx)
        .await?;
        let trained = lineage::summary(&mut tx, id, false).await?;
        let standing = lineage::standing(&mut tx, &author).await?;
        tx.commit().await?;
        if let Some(standing) = &standing {
            // A link decided from the other person's side shows at once.
            let (state, reason) = standing.state();
            for row in &mut sections {
                let settled = row["acknowledged"] == true && state == "blocked";
                if row["section"] == "lineage" && row["state"] != "stale" && !settled {
                    row["state"] = json!(state);
                    row["reason"] = json!(reason);
                }
            }
        }
        if let Some(known) = &known {
            // An authorship decided since the last run shows at once.
            let (state, reason) = sections::Listing::read(known).state();
            for row in &mut sections {
                if row["section"] == "publications" && row["state"] != "stale" {
                    row["state"] = json!(state);
                    row["reason"] = json!(reason);
                }
            }
        }
        // Institution name -> first year, last year and paper count.
        let mut seen: BTreeMap<String, (Option<i32>, Option<i32>, usize)> = BTreeMap::new();
        for entry in &entries {
            for name in trajectory::reported(&author, &entry.bylines, &entry.authors) {
                let slot = seen.entry(name).or_default();
                if let Some(year) = entry.paper.year {
                    slot.0 = Some(slot.0.map_or(year, |y| y.min(year)));
                    slot.1 = Some(slot.1.map_or(year, |y| y.max(year)));
                }
                slot.2 += 1;
            }
        }
        let mut reported: Vec<_> = seen.into_iter().collect();
        reported.sort_by(|(a, x), (b, y)| (x.0.is_none(), x.0, a).cmp(&(y.0.is_none(), y.0, b)));
        let reported = reported
            .into_iter()
            .map(|(name, (first, last, papers))| {
                json!({"name":name,"first_year":first,"last_year":last,"papers":papers})
            })
            .collect();
        let mut counts = publications(entries.iter().map(|e| e.paper.year));
        counts["known"] = json!(known);
        counts["tiers"] = tiers;
        let mut body = assemble(
            serde_json::to_value(&author).expect("author serializes"),
            identifiers,
            positions,
            counts,
            reported,
            sections,
            trained,
        );
        // Says why the profile is empty and why nothing can be recorded.
        body["removed"] = json!(removed);
        Ok(body)
    }

    /// Record a position the curator has verified. A retry with the same
    /// details returns the existing row. Different details are a conflict.
    pub async fn add_position(
        &self,
        author: Uuid,
        mut input: PositionInput,
        actor: &str,
    ) -> Result<Value> {
        input.normalize()?;
        let mut tx = self.pool.begin().await?;
        // Serialize with a merge before attaching facts to this person.
        let person = discovery::locked_author(&mut tx, author).await?;
        removal::open(&mut tx, author).await?;
        let institution =
            relations::institution(&mut tx, &input.institution, input.ror.as_deref()).await?;
        let inserted: Option<Uuid> = sqlx::query_scalar(
            "INSERT INTO scholar_positions(author_id,institution_id,kind,title,department,
                research_group,start_year,start_month,end_year,end_month,current_as_of,
                status,evidence,decided_at)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::date,'accepted',$12,now())
             ON CONFLICT (author_id,institution_id,kind,lower(coalesce(title,'')),
                          coalesce(start_year,0)) DO NOTHING RETURNING id",
        )
        .bind(author)
        .bind(institution)
        .bind(input.kind)
        .bind(&input.title)
        .bind(&input.department)
        .bind(&input.research_group)
        .bind(input.start_year)
        .bind(input.start_month)
        .bind(input.end_year)
        .bind(input.end_month)
        .bind(&input.current_as_of)
        .bind(&input.evidence)
        .fetch_optional(&mut *tx)
        .await?;
        let id = match inserted {
            Some(id) => id,
            None => {
                sqlx::query_scalar(
                    "SELECT id FROM scholar_positions WHERE author_id=$1 AND institution_id=$2
                   AND kind=$3 AND lower(coalesce(title,''))=lower(coalesce($4,''))
                   AND coalesce(start_year,0)=coalesce($5,0)",
                )
                .bind(author)
                .bind(institution)
                .bind(input.kind)
                .bind(&input.title)
                .bind(input.start_year)
                .fetch_one(&mut *tx)
                .await?
            }
        };
        let saved = position(&mut tx, id).await?;
        if inserted.is_none() {
            let same = saved["status"] == "accepted"
                && [
                    ("title", json!(input.title)),
                    ("department", json!(input.department)),
                    ("research_group", json!(input.research_group)),
                    ("start_month", json!(input.start_month)),
                    ("end_year", json!(input.end_year)),
                    ("end_month", json!(input.end_month)),
                    ("current_as_of", json!(input.current_as_of)),
                    ("evidence", json!(input.evidence)),
                ]
                .iter()
                .all(|(key, value)| saved[*key] == *value);
            if !same {
                return Err(Error::Conflict(
                    "position already recorded with different details or status".into(),
                ));
            }
        } else {
            event(&mut tx, actor, "position.added", author, &saved).await?;
            discovery::refresh(&mut tx, author, None).await?;
            sources::evaluate(&mut tx, &person, None, false).await?;
        }
        tx.commit().await?;
        Ok(saved)
    }

    /// Accept or reject a position at the revision the curator reviewed.
    pub async fn decide_position(
        &self,
        id: Uuid,
        mut decision: FactDecision,
        actor: &str,
    ) -> Result<Value> {
        if !matches!(decision.status, FactStatus::Accepted | FactStatus::Rejected) {
            return Err(Error::Invalid("decide accepted or rejected".into()));
        }
        clean(&mut decision.evidence, 8192, "evidence")?;
        let mut tx = self.pool.begin().await?;
        let author: Uuid =
            sqlx::query_scalar("SELECT author_id FROM scholar_positions WHERE id=$1")
                .bind(id)
                .fetch_optional(&mut *tx)
                .await?
                .ok_or(Error::NotFound)?;
        let person = discovery::locked_author(&mut tx, author).await?;
        removal::open(&mut tx, author).await?;
        let updated = sqlx::query(
            "UPDATE scholar_positions SET status=$3,evidence=$4,revision=revision+1,decided_at=now()
             WHERE id=$1 AND revision=$2 AND author_id=$5",
        )
        .bind(id)
        .bind(decision.expected_revision)
        .bind(decision.status)
        .bind(&decision.evidence)
        .bind(author)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        if updated == 0 {
            return Err(Error::Conflict(
                "position changed, review its current revision".into(),
            ));
        }
        let saved = position(&mut tx, id).await?;
        event(&mut tx, actor, "position.decided", author, &saved).await?;
        // An accepted position counts as a documented affiliation.
        discovery::refresh(&mut tx, author, None).await?;
        sources::evaluate(&mut tx, &person, None, false).await?;
        tx.commit().await?;
        Ok(saved)
    }

    /// Attach a verified identifier beyond ORCID and OpenAlex. An identifier
    /// that already names another person is a conflict, never a reassignment.
    pub async fn add_identifier(
        &self,
        author: Uuid,
        mut input: IdentifierInput,
        actor: &str,
    ) -> Result<Value> {
        clean(&mut input.evidence, 8192, "evidence")?;
        let value = identifier(input.scheme, &input.value)?;
        let mut tx = self.pool.begin().await?;
        let person = discovery::locked_author(&mut tx, author).await?;
        removal::open(&mut tx, author).await?;
        let inserted = sqlx::query(
            "INSERT INTO scholar_person_ids(author_id,scheme,value,status,evidence,decided_at)
             VALUES ($1,$2,$3,'accepted',$4,now()) ON CONFLICT DO NOTHING",
        )
        .bind(author)
        .bind(input.scheme)
        .bind(&value)
        .bind(&input.evidence)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        let saved: Value = sqlx::query_scalar(
            "SELECT to_jsonb(x) - 'created_at' - 'decided_at' FROM scholar_person_ids x
             WHERE scheme=$1 AND value=$2",
        )
        .bind(input.scheme)
        .bind(&value)
        .fetch_one(&mut *tx)
        .await?;
        if saved["author_id"] != json!(author) {
            return Err(Error::Conflict(
                "identifier already belongs to a different person".into(),
            ));
        }
        if inserted == 0 && (saved["status"] != "accepted" || saved["evidence"] != input.evidence) {
            return Err(Error::Conflict(
                "identifier already recorded with a different status or evidence".into(),
            ));
        }
        if inserted > 0 {
            event(&mut tx, actor, "identifier.added", author, &saved).await?;
            sources::evaluate(&mut tx, &person, None, false).await?;
        }
        tx.commit().await?;
        Ok(saved)
    }

    /// Accept or reject an identifier at the revision the curator reviewed.
    pub async fn decide_identifier(
        &self,
        scheme: IdentifierScheme,
        value: &str,
        mut decision: FactDecision,
        actor: &str,
    ) -> Result<Value> {
        if !matches!(decision.status, FactStatus::Accepted | FactStatus::Rejected) {
            return Err(Error::Invalid("decide accepted or rejected".into()));
        }
        clean(&mut decision.evidence, 8192, "evidence")?;
        let value = identifier(scheme, value)?;
        let mut tx = self.pool.begin().await?;
        let author: Uuid = sqlx::query_scalar(
            "SELECT author_id FROM scholar_person_ids WHERE scheme=$1 AND value=$2",
        )
        .bind(scheme)
        .bind(&value)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        let person = discovery::locked_author(&mut tx, author).await?;
        removal::open(&mut tx, author).await?;
        let saved: Option<Value> = sqlx::query_scalar(
            "UPDATE scholar_person_ids x SET status=$4,evidence=$5,revision=revision+1,
                decided_at=now()
             WHERE scheme=$1 AND value=$2 AND revision=$3 AND author_id=$6
             RETURNING to_jsonb(x) - 'created_at' - 'decided_at'",
        )
        .bind(scheme)
        .bind(&value)
        .bind(decision.expected_revision)
        .bind(decision.status)
        .bind(&decision.evidence)
        .bind(author)
        .fetch_optional(&mut *tx)
        .await?;
        let saved = saved.ok_or_else(|| {
            Error::Conflict("identifier changed, review its current revision".into())
        })?;
        event(&mut tx, actor, "identifier.decided", author, &saved).await?;
        sources::evaluate(&mut tx, &person, None, false).await?;
        tx.commit().await?;
        Ok(saved)
    }

    /// Accept the listed corroborated facts of one person together. Every
    /// fact must still be corroborated at the revision shown, or nothing changes.
    pub async fn accept_profile_facts(
        &self,
        author: Uuid,
        mut input: FactsAccepted,
        actor: &str,
    ) -> Result<Value> {
        clean(&mut input.evidence, 8192, "evidence")?;
        if input.positions.is_empty() && input.identifiers.is_empty() {
            return Err(Error::Invalid("list at least one fact".into()));
        }
        let stale =
            || Error::Conflict("a fact changed or is not corroborated, review again".into());
        let mut tx = self.pool.begin().await?;
        let person = discovery::locked_author(&mut tx, author).await?;
        removal::open(&mut tx, author).await?;
        for fact in &input.positions {
            let updated = sqlx::query(
                "UPDATE scholar_positions SET status='accepted',evidence=$4,
                    revision=revision+1,decided_at=now()
                 WHERE id=$1 AND author_id=$2 AND revision=$3 AND status='corroborated'",
            )
            .bind(fact.id)
            .bind(author)
            .bind(fact.expected_revision)
            .bind(&input.evidence)
            .execute(&mut *tx)
            .await?;
            if updated.rows_affected() == 0 {
                return Err(stale());
            }
        }
        for fact in &input.identifiers {
            let value = identifier(fact.scheme, &fact.value)?;
            let updated = sqlx::query(
                "UPDATE scholar_person_ids SET status='accepted',evidence=$5,
                    revision=revision+1,decided_at=now()
                 WHERE scheme=$1 AND value=$2 AND author_id=$3 AND revision=$4
                   AND status='corroborated'",
            )
            .bind(fact.scheme)
            .bind(&value)
            .bind(author)
            .bind(fact.expected_revision)
            .bind(&input.evidence)
            .execute(&mut *tx)
            .await?;
            if updated.rows_affected() == 0 {
                return Err(stale());
            }
        }
        event(&mut tx, actor, "profile.accepted", author, &json!(input)).await?;
        discovery::refresh(&mut tx, author, None).await?;
        sources::evaluate(&mut tx, &person, None, false).await?;
        tx.commit().await?;
        self.profile(author).await
    }

    /// Record that nothing more was found for a part of the profile. The part
    /// reads as current until the facts it was based on change.
    pub async fn acknowledge_section(
        &self,
        author: Uuid,
        section: &str,
        mut evidence: String,
        actor: &str,
    ) -> Result<Value> {
        clean(&mut evidence, 8192, "evidence")?;
        if !sections::COLLECTED.contains(&section) && section != "lineage" {
            return Err(Error::Invalid(
                "this part cannot be acknowledged yet".into(),
            ));
        }
        let mut tx = self.pool.begin().await?;
        let person = discovery::locked_author(&mut tx, author).await?;
        removal::open(&mut tx, author).await?;
        // Evaluate first so the acknowledgement covers the facts as they are.
        sources::evaluate(&mut tx, &person, None, false).await?;
        let updated = sqlx::query(
            "UPDATE scholar_profile_sections
             SET acknowledged_basis=basis,acknowledged_evidence=$3,updated_at=now()
             WHERE author_id=$1 AND section=$2 AND state IN ('empty','blocked')
               AND basis IS NOT NULL AND checked_at IS NOT NULL",
        )
        .bind(author)
        .bind(section)
        .bind(&evidence)
        .execute(&mut *tx)
        .await?;
        if updated.rows_affected() == 0 {
            return Err(Error::Conflict(
                "only an empty or blocked part with checked sources can be acknowledged".into(),
            ));
        }
        let details = json!({"section":section,"evidence":evidence});
        event(&mut tx, actor, "profile.acknowledged", author, &details).await?;
        sources::evaluate(&mut tx, &person, None, false).await?;
        tx.commit().await?;
        self.profile(author).await
    }

    /// The sources, quotes and comparisons behind each fact, for a curator.
    pub async fn profile_evidence(&self, author: Uuid) -> Result<Value> {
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
        sources::curator(&mut tx).await?;
        let report = sqlx::query_scalar(include_str!("profile/evidence.sql"))
            .bind(author)
            .fetch_one(&mut *tx)
            .await?;
        tx.commit().await?;
        Ok(report)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identifiers_reduce_urls_and_reject_other_formats() {
        use IdentifierScheme::*;
        let ok = |scheme, raw: &str| identifier(scheme, raw).unwrap();
        assert_eq!(ok(Wikidata, "https://www.wikidata.org/wiki/Q42"), "Q42");
        assert_eq!(ok(Isni, "0000 0002 1825 0097"), "0000000218250097");
        assert_eq!(ok(Mgp, " 12345 "), "12345");
        assert_eq!(
            ok(
                GoogleScholar,
                "https://scholar.google.com/citations?user=abcDEF123_-x&hl=en"
            ),
            "abcDEF123_-x"
        );
        assert_eq!(
            ok(Linkedin, "https://www.linkedin.com/in/Mira-Chen/"),
            "mira-chen"
        );
        for (scheme, raw) in [
            (Wikidata, "P31"),
            (Isni, "0000000218250098"),
            (Scopus, "0123"),
            (GoogleScholar, "short"),
            (Linkedin, "a b"),
        ] {
            assert!(identifier(scheme, raw).is_err(), "{raw}");
        }
    }

    #[test]
    fn position_dates_need_order_and_a_year_for_each_month() {
        let base = PositionInput {
            institution: "Example University".into(),
            ror: None,
            kind: PositionKind::Faculty,
            title: Some(" Professor ".into()),
            department: None,
            research_group: None,
            start_year: Some(2019),
            start_month: Some(9),
            end_year: None,
            end_month: None,
            current_as_of: Some("2026-11-30".into()),
            evidence: "Department page".into(),
        };
        let mut valid = base.clone();
        valid.normalize().unwrap();
        assert_eq!(valid.title.as_deref(), Some("Professor"));
        let invalid = [
            PositionInput {
                start_year: None,
                ..base.clone()
            },
            PositionInput {
                end_year: Some(2020),
                ..base.clone()
            },
            PositionInput {
                current_as_of: Some("2026-13-01".into()),
                ..base.clone()
            },
            PositionInput {
                end_year: Some(2019),
                end_month: Some(3),
                current_as_of: None,
                ..base.clone()
            },
            PositionInput {
                title: Some(" ".into()),
                ..base.clone()
            },
        ];
        for mut input in invalid {
            assert!(input.normalize().is_err(), "{input:?}");
        }
    }

    #[test]
    fn the_latest_open_position_is_current() {
        let positions = [
            json!({"start_year":2014,"end_year":2019,"current_as_of":null,"status":"accepted"}),
            json!({"start_year":2019,"end_year":null,"current_as_of":"2026-11-30","status":"reported"}),
            json!({"start_year":2010,"end_year":null,"current_as_of":"2026-11-30","status":"accepted"}),
            json!({"start_year":2021,"end_year":null,"current_as_of":null,"status":"accepted"}),
        ];
        assert_eq!(current(&positions).unwrap()["start_year"], 2019);
        assert!(current(&positions[..1]).is_none());
    }
}
