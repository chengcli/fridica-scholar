//! Sources, snapshots and claims, and the step that turns claims into facts.
//! A source supports nothing until it is bound to the person. A claim whose
//! quote is not in the stored snapshot is discarded and counted.
use super::compare::{self, Candidate, End, Fact, Origin, Seen, Stated};
use super::lineage::{self, Named};
use super::sections::{self, Held, Inputs};
use super::{event, identifier, FactStatus, IdentifierScheme, PositionKind};
use crate::knowledge::{discovery, relations, Author, Error, Result};
use chrono::NaiveDate;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::{types::Json, PgConnection};
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

/// What one statement says about a role or a presence at an institution.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Role {
    pub institution: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ror: Option<String>,
    /// Other registry identifiers of the institution, by scheme.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub ids: BTreeMap<String, String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub country: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<PositionKind>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub department: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub start_year: Option<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub start_month: Option<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub end_year: Option<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub end_month: Option<i32>,
    /// The source lists the role as current.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub ongoing: bool,
    /// The source files the role under education (true) or employment
    /// (false). It matters when the kind is `other`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub studied: Option<bool>,
    /// Years of presence. Only a presence claim uses them.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub years: Vec<i32>,
}

impl Role {
    fn check(&mut self, presence: bool) -> bool {
        let text = |v: &mut Option<String>| {
            *v = v
                .take()
                .map(|s| s.split_whitespace().collect::<Vec<_>>().join(" "));
            v.as_ref().is_none_or(|s| !s.is_empty() && s.len() <= 512)
        };
        self.institution = self
            .institution
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        if let Some(ror) = &mut self.ror {
            if relations::normalize_ror(ror).is_err() {
                self.ror = None;
            }
        }
        self.country = self
            .country
            .take()
            .map(|c| c.trim().to_ascii_uppercase())
            .filter(|c| c.len() == 2 && c.bytes().all(|b| b.is_ascii_uppercase()));
        let year = |y: i32| (1000..=9999).contains(&y);
        let month =
            |m: Option<i32>, y: Option<i32>| m.is_none_or(|m| y.is_some() && (1..=12).contains(&m));
        let ordered = self.start_year.zip(self.end_year).is_none_or(|(s, e)| {
            e > s || (e == s && self.end_month.unwrap_or(12) >= self.start_month.unwrap_or(1))
        });
        !self.institution.is_empty()
            && self.institution.len() <= 512
            && text(&mut self.title)
            && text(&mut self.department)
            && self.start_year.is_none_or(year)
            && self.end_year.is_none_or(year)
            && month(self.start_month, self.start_year)
            && month(self.end_month, self.end_year)
            && ordered
            && !(self.ongoing && self.end_year.is_some())
            && if presence {
                self.years.sort_unstable();
                self.years.dedup();
                self.kind.is_none() && !self.years.is_empty() && self.years.iter().all(|y| year(*y))
            } else {
                self.kind.is_some() && self.years.is_empty()
            }
    }
}

/// One statement an adapter or an agent extracted from a retrieval.
#[derive(Debug, Clone)]
pub(super) struct Draft {
    pub predicate: &'static str,
    pub value: Value,
    pub quote: String,
    pub location: Option<String>,
    pub origin: Origin,
    /// Whether each attribute was observed, contextual or inferred.
    pub labels: Value,
}

/// One retrieval of one source with everything extracted from it.
#[derive(Debug, Clone)]
pub(super) struct Record {
    pub kind: &'static str,
    pub locator: String,
    pub origin: Origin,
    pub access: &'static str,
    /// How the retrieval itself ties the source to the person, with evidence.
    pub binding: Option<(&'static str, String)>,
    pub body: String,
    pub extractor: String,
    pub claims: Vec<Draft>,
}

fn sha(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

/// Curator work may read snapshot text. Private readers never set this.
pub(super) async fn curator(conn: &mut PgConnection) -> Result<()> {
    sqlx::query("SELECT set_config('scholar.profile_curator','on',true)")
        .execute(conn)
        .await?;
    Ok(())
}

/// Save one retrieval. An unchanged body refreshes the earlier snapshot, so a
/// retried step adds no duplicate claim. Returns saved and discarded counts.
pub(super) async fn save(
    conn: &mut PgConnection,
    author: Uuid,
    record: Record,
) -> Result<(usize, usize)> {
    if record.body.is_empty() || record.body.len() > 1_048_576 || record.locator.len() > 2048 {
        return Err(Error::Invalid("source text is empty or too large".into()));
    }
    let (binding, evidence) = record
        .binding
        .as_ref()
        .map_or(("unbound", None), |(how, why)| (*how, Some(why.as_str())));
    let source: Uuid = sqlx::query_scalar(
        "INSERT INTO scholar_profile_sources AS s
            (author_id,kind,locator,origin,access,binding,binding_evidence,state,checked_at)
         VALUES ($1,$2,$3,$4,$5,$6,$7,'collected',now())
         ON CONFLICT (author_id,locator) DO UPDATE SET state='collected',checked_at=now(),
            binding=CASE WHEN s.binding='unbound' THEN excluded.binding ELSE s.binding END,
            binding_evidence=CASE WHEN s.binding='unbound' THEN excluded.binding_evidence
                                  ELSE s.binding_evidence END,
            revision=s.revision + (s.binding='unbound' AND excluded.binding<>'unbound')::int
         RETURNING id",
    )
    .bind(author)
    .bind(record.kind)
    .bind(&record.locator)
    .bind(record.origin)
    .bind(record.access)
    .bind(binding)
    .bind(evidence)
    .fetch_one(&mut *conn)
    .await?;
    let snapshot: Uuid = sqlx::query_scalar(
        "INSERT INTO scholar_profile_snapshots(source_id,method,sha256,body)
         VALUES ($1,$2,$3,$4)
         ON CONFLICT (source_id,sha256) DO UPDATE SET retrieved_at=now() RETURNING id",
    )
    .bind(source)
    .bind(record.access)
    .bind(sha(record.body.as_bytes()))
    .bind(&record.body)
    .fetch_one(&mut *conn)
    .await?;
    let (mut saved, mut discarded) = (0, 0);
    let mut current = Vec::new();
    for mut draft in record.claims {
        let valid = !draft.quote.trim().is_empty()
            && draft.quote.len() <= 4096
            && record.body.contains(&draft.quote)
            && match draft.predicate {
                "position" | "presence" => serde_json::from_value::<Role>(draft.value.clone())
                    .is_ok_and(|mut role| {
                        let ok = role.check(draft.predicate == "presence");
                        draft.value = json!(role);
                        ok
                    }),
                "identifier" => normalized(&draft.value).is_some_and(|(scheme, value)| {
                    draft.value = json!({"scheme":scheme,"value":value});
                    true
                }),
                "link" => draft.value["url"]
                    .as_str()
                    .is_some_and(|url| url.starts_with("https://") || url.starts_with("http://")),
                "mentor" | "trainee" => serde_json::from_value::<Named>(draft.value.clone())
                    .is_ok_and(|mut named| {
                        let ok = named.check();
                        draft.value = json!(named);
                        ok
                    }),
                _ => false,
            };
        if !valid {
            discarded += 1;
            continue;
        }
        let digest = sha(
            json!([draft.predicate, draft.value, draft.quote, draft.origin])
                .to_string()
                .as_bytes(),
        );
        sqlx::query(
            "INSERT INTO scholar_profile_claims
                (snapshot_id,predicate,value,quote,location,extractor,origin,digest,labels)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT (snapshot_id,digest) DO NOTHING",
        )
        .bind(snapshot)
        .bind(draft.predicate)
        .bind(Json(&draft.value))
        .bind(&draft.quote)
        .bind(&draft.location)
        .bind(&record.extractor)
        .bind(draft.origin)
        .bind(&digest)
        .bind(Json(&draft.labels))
        .execute(&mut *conn)
        .await?;
        current.push(digest);
        saved += 1;
        // A page listed on a record the person controls is reachable through
        // an identifier chain. It still has to be collected.
        if draft.predicate == "link" && binding == "identifier" && draft.origin == Origin::Own {
            let url = draft.value["url"].as_str().unwrap_or_default();
            let host = url
                .split('/')
                .nth(2)
                .unwrap_or_default()
                .to_ascii_lowercase();
            let (kind, access) = if host.ends_with("linkedin.com") {
                ("linkedin", "assisted")
            } else if host.starts_with("scholar.google.") {
                ("google_scholar", "assisted")
            } else {
                ("page", "agent")
            };
            sqlx::query(
                "INSERT INTO scholar_profile_sources
                    (author_id,kind,locator,origin,access,binding,binding_evidence)
                 VALUES ($1,$2,$3,'self',$4,'identifier',$5)
                 ON CONFLICT (author_id,locator) DO NOTHING",
            )
            .bind(author)
            .bind(kind)
            .bind(url)
            .bind(access)
            .bind(format!("Listed on {}", record.locator))
            .execute(&mut *conn)
            .await?;
        }
    }
    // The same text read again by a newer version of its extractor may say
    // something else. What that extractor no longer states is withdrawn.
    sqlx::query(
        "DELETE FROM scholar_profile_claims WHERE snapshot_id=$1
            AND split_part(extractor,'/',1)=split_part($2,'/',1) AND digest<>ALL($3)",
    )
    .bind(snapshot)
    .bind(&record.extractor)
    .bind(&current)
    .execute(&mut *conn)
    .await?;
    Ok((saved, discarded))
}

fn normalized(value: &Value) -> Option<(IdentifierScheme, String)> {
    let scheme: IdentifierScheme = serde_json::from_value(value["scheme"].clone()).ok()?;
    let value = identifier(scheme, value["value"].as_str()?).ok()?;
    Some((scheme, value))
}

/// A registry record for one institution, as ROR publishes it.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub(super) struct Organization {
    pub ror: String,
    pub name: String,
    pub aliases: Vec<String>,
    pub country: Option<String>,
    pub kinds: Vec<String>,
    pub parent_ror: Option<String>,
    pub ids: BTreeMap<String, String>,
}

/// Save a registry record and return the institution. The ROR decides
/// identity. An existing row keeps its name and gains the registry's as an alias.
pub(super) async fn adopt(
    conn: &mut PgConnection,
    org: &Organization,
    queried: Option<&str>,
) -> Result<Uuid> {
    sqlx::query(
        "INSERT INTO scholar_institutions(id,name,ror) VALUES ($1,$2,$3)
         ON CONFLICT (ror) DO NOTHING",
    )
    .bind(Uuid::new_v4())
    .bind(&org.name)
    .bind(&org.ror)
    .execute(&mut *conn)
    .await?;
    let id: Uuid = sqlx::query_scalar("SELECT id FROM scholar_institutions WHERE ror=$1")
        .bind(&org.ror)
        .fetch_one(&mut *conn)
        .await?;
    let mut aliases: BTreeSet<&str> = org.aliases.iter().map(String::as_str).collect();
    aliases.insert(&org.name);
    aliases.extend(queried);
    sqlx::query(
        "INSERT INTO scholar_institution_details AS d
            (institution_id,aliases,country,kinds,parent_ror)
         VALUES ($1,$2,$3,$4,$5)
         ON CONFLICT (institution_id) DO UPDATE SET
            aliases=(SELECT array_agg(DISTINCT a ORDER BY a)
                     FROM unnest(d.aliases || excluded.aliases) a),
            country=coalesce(excluded.country,d.country),
            kinds=CASE WHEN excluded.kinds='{}' THEN d.kinds ELSE excluded.kinds END,
            parent_ror=coalesce(excluded.parent_ror,d.parent_ror), checked_at=now()",
    )
    .bind(id)
    .bind(aliases.into_iter().collect::<Vec<_>>())
    .bind(&org.country)
    .bind(&org.kinds)
    .bind(&org.parent_ror)
    .execute(&mut *conn)
    .await?;
    for (scheme, value) in &org.ids {
        sqlx::query(
            "INSERT INTO scholar_institution_ids(institution_id,scheme,value)
             VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
        )
        .bind(id)
        .bind(scheme)
        .bind(value)
        .execute(&mut *conn)
        .await?;
    }
    Ok(id)
}

/// Resolve an institution from what is already saved. A ROR or another
/// registry identifier decides. A bare name matches only one registry-verified
/// institution, ignoring case and punctuation. Two matches resolve to nothing.
async fn known(conn: &mut PgConnection, role: &Role) -> Result<Option<Uuid>> {
    if let Some(ror) = &role.ror {
        let org = Organization {
            ror: ror.clone(),
            name: role.institution.clone(),
            country: role.country.clone(),
            ..Organization::default()
        };
        return Ok(Some(adopt(conn, &org, None).await?));
    }
    for (scheme, value) in &role.ids {
        let found: Option<Uuid> = sqlx::query_scalar(
            "SELECT institution_id FROM scholar_institution_ids WHERE scheme=$1 AND value=$2",
        )
        .bind(scheme)
        .bind(value)
        .fetch_optional(&mut *conn)
        .await?;
        if found.is_some() {
            return Ok(found);
        }
    }
    let matches: Vec<Uuid> = sqlx::query_scalar(
        "SELECT i.id FROM scholar_institutions i
         LEFT JOIN scholar_institution_details d ON d.institution_id=i.id
         CROSS JOIN LATERAL (SELECT btrim(regexp_replace(lower($1),'[^[:alnum:]]+',' ','g')) k) q
         WHERE i.ror IS NOT NULL AND q.k <> ''
           AND (btrim(regexp_replace(lower(i.name),'[^[:alnum:]]+',' ','g'))=q.k
            OR EXISTS (SELECT FROM unnest(d.aliases) a
                       WHERE btrim(regexp_replace(lower(a),'[^[:alnum:]]+',' ','g'))=q.k))
           AND ($2::text IS NULL OR d.country IS NULL OR d.country=$2)
         LIMIT 2",
    )
    .bind(&role.institution)
    .bind(&role.country)
    .fetch_all(conn)
    .await?;
    Ok(match matches.as_slice() {
        [only] => Some(*only),
        _ => None,
    })
}

pub(super) const BOUND: &str = "('identifier','fingerprint','curator')";

/// Resolve the institutions named by this person's current claims. Returns
/// the names, with a country when stated, that need a registry lookup.
/// With `provisional`, unresolved names become institutions without a ROR.
pub(super) async fn resolve(
    conn: &mut PgConnection,
    author: Uuid,
    provisional: bool,
) -> Result<Vec<(String, Option<String>)>> {
    let pending: Vec<(Uuid, Json<Role>)> = sqlx::query_as(&format!(
        "SELECT c.id,c.value FROM scholar_profile_claims c
         JOIN scholar_profile_snapshots n ON n.id=c.snapshot_id
         JOIN scholar_profile_sources s ON s.id=n.source_id
         WHERE s.author_id=$1 AND s.binding IN {BOUND} AND c.institution_id IS NULL
           AND c.predicate IN ('position','presence')
           AND n.retrieved_at=(SELECT max(retrieved_at) FROM scholar_profile_snapshots
                               WHERE source_id=s.id)
         ORDER BY c.id"
    ))
    .bind(author)
    .fetch_all(&mut *conn)
    .await?;
    // One lookup per name. A stated country narrows it.
    let mut missing: BTreeMap<String, Option<String>> = BTreeMap::new();
    for (claim, Json(role)) in pending {
        let found = match known(conn, &role).await? {
            Some(id) => Some(id),
            None if provisional => {
                Some(relations::institution(conn, &role.institution, None).await?)
            }
            None => None,
        };
        match found {
            Some(id) => {
                sqlx::query("UPDATE scholar_profile_claims SET institution_id=$2 WHERE id=$1")
                    .bind(claim)
                    .bind(id)
                    .execute(&mut *conn)
                    .await?;
            }
            None => {
                let country = missing.entry(role.institution).or_default();
                *country = country.take().or(role.country);
            }
        }
    }
    Ok(missing.into_iter().collect())
}

#[derive(sqlx::FromRow)]
struct Row {
    id: Uuid,
    predicate: String,
    value: Json<Value>,
    origin: Origin,
    institution_id: Option<Uuid>,
    seen_on: String,
    first_seen: i64,
}

#[derive(sqlx::FromRow)]
struct Saved {
    id: Uuid,
    revision: i64,
    institution_id: Uuid,
    kind: PositionKind,
    title: Option<String>,
    department: Option<String>,
    start_year: Option<i32>,
    start_month: Option<i32>,
    end_year: Option<i32>,
    end_month: Option<i32>,
    current_as_of: Option<String>,
    status: FactStatus,
    decided_at: Option<i64>,
}

fn day(text: &str) -> NaiveDate {
    NaiveDate::parse_from_str(text, "%Y-%m-%d").expect("a date formatted by PostgreSQL")
}

async fn positions(conn: &mut PgConnection, author: Uuid) -> Result<Vec<Saved>> {
    Ok(sqlx::query_as(
        "SELECT id,revision,institution_id,kind,title,department,start_year,start_month,
            end_year,end_month,to_char(current_as_of,'YYYY-MM-DD') AS current_as_of,status,
            (extract(epoch FROM decided_at)*1000000)::bigint AS decided_at
         FROM scholar_positions WHERE author_id=$1 ORDER BY id",
    )
    .bind(author)
    .fetch_all(conn)
    .await?)
}

/// Re-evaluate the progress of the parts that depend on saved facts.
pub(super) async fn evaluate(
    conn: &mut PgConnection,
    author: &Author,
    foreign: Option<usize>,
    checked: bool,
) -> Result<()> {
    let identifiers: Vec<(String, String, FactStatus)> = sqlx::query_as(
        "SELECT scheme,value,status FROM scholar_person_ids
         WHERE author_id=$1 AND status<>'rejected' ORDER BY scheme,value",
    )
    .bind(author.id)
    .fetch_all(&mut *conn)
    .await?;
    let sources: Vec<(Uuid, String, String)> = sqlx::query_as(
        "SELECT id,binding,state FROM scholar_profile_sources WHERE author_id=$1 ORDER BY id",
    )
    .bind(author.id)
    .fetch_all(&mut *conn)
    .await?;
    // A decision or a manual fact re-evaluates without a new comparison. The
    // count of identifiers that name someone else is kept from the last one.
    let (kept, before): (Option<i64>, bool) = sqlx::query_as(
        "SELECT (SELECT (detail->>'foreign')::bigint FROM scholar_profile_sections
                 WHERE author_id=$1 AND section='identity'),
                EXISTS (SELECT FROM scholar_profile_sections
                        WHERE author_id=$1 AND checked_at IS NOT NULL)",
    )
    .bind(author.id)
    .fetch_one(&mut *conn)
    .await?;
    let today: String = sqlx::query_scalar("SELECT to_char(current_date,'YYYY-MM-DD')")
        .fetch_one(&mut *conn)
        .await?;
    let listed = super::works::summary(conn, author.id).await?;
    let inputs = Inputs {
        lineage: lineage::standing(conn, author).await?,
        works: listed.as_ref().map(sections::Listing::read),
        anchor: author.orcid.is_some() || identifiers.iter().any(|i| i.2 == FactStatus::Accepted),
        identifiers,
        foreign: foreign.unwrap_or(kept.unwrap_or(0) as usize),
        sources,
        positions: positions(conn, author.id)
            .await?
            .into_iter()
            .map(|p| Held {
                id: p.id,
                revision: p.revision,
                kind: p.kind,
                status: p.status,
                start_year: p.start_year,
                end_year: p.end_year,
                current_as_of: p.current_as_of.as_deref().map(day),
            })
            .collect(),
    };
    let rows = sections::evaluate(&inputs, day(&today), checked || before);
    sections::save(conn, author.id, &rows, checked).await
}

fn stated(row: &Row, role: &Role, institution: Uuid) -> Stated {
    Stated {
        claim: row.id,
        origin: row.origin,
        first_seen: row.first_seen,
        institution,
        kind: role.kind.unwrap_or(PositionKind::Other),
        studied: role.studied,
        title: role.title.clone(),
        department: role.department.clone(),
        start: role.start_year.map(|y| (y, role.start_month)),
        end: match (role.end_year, role.ongoing) {
            (Some(year), _) => End::Ended(year, role.end_month),
            (None, true) => End::Ongoing(day(&row.seen_on)),
            _ => End::Unknown,
        },
    }
}

/// Compare the current claims of this person's bound sources and bring the
/// saved facts in line. Decided facts keep their values. Returns a summary.
pub(super) async fn reconcile(
    conn: &mut PgConnection,
    author: &Author,
    actor: &str,
    checked: bool,
) -> Result<Value> {
    let rows: Vec<Row> = sqlx::query_as(&format!(
        "WITH latest AS (
            SELECT DISTINCT ON (s.id) s.id AS source_id,n.id AS snapshot_id,n.retrieved_at
            FROM scholar_profile_sources s
            JOIN scholar_profile_snapshots n ON n.source_id=s.id
            WHERE s.author_id=$1 AND s.binding IN {BOUND}
            ORDER BY s.id,n.retrieved_at DESC,n.id)
         SELECT c.id,c.predicate,c.value,c.origin,c.institution_id,
            to_char(l.retrieved_at AT TIME ZONE 'UTC','YYYY-MM-DD') AS seen_on,
            (SELECT (extract(epoch FROM min(o.created_at))*1000000)::bigint
             FROM scholar_profile_claims o
             JOIN scholar_profile_snapshots m ON m.id=o.snapshot_id
             WHERE m.source_id=l.source_id AND o.digest=c.digest) AS first_seen
         FROM latest l JOIN scholar_profile_claims c ON c.snapshot_id=l.snapshot_id
         ORDER BY c.id"
    ))
    .bind(author.id)
    .fetch_all(&mut *conn)
    .await?;

    let (mut roles, mut seen, mut unresolved) = (Vec::new(), Vec::new(), 0);
    // Scheme and value -> claims and their origins.
    let mut named: BTreeMap<(IdentifierScheme, String), Vec<(Uuid, Origin)>> = BTreeMap::new();
    for row in &rows {
        match row.predicate.as_str() {
            "position" | "presence" => {
                let role: Role = serde_json::from_value(row.value.0.clone())
                    .map_err(|_| Error::Invalid("saved claim has an unknown shape".into()))?;
                let Some(institution) = row.institution_id else {
                    unresolved += 1;
                    continue;
                };
                if row.predicate == "presence" {
                    seen.push(Seen {
                        claim: row.id,
                        origin: row.origin,
                        institution,
                        years: role.years.clone(),
                    });
                } else {
                    roles.push(stated(row, &role, institution));
                }
            }
            "identifier" => {
                if let Some(key) = normalized(&row.value.0) {
                    named.entry(key).or_default().push((row.id, row.origin));
                }
            }
            _ => {}
        }
    }

    let saved = positions(conn, author.id).await?;
    let facts: Vec<Fact> = saved
        .iter()
        .map(|p| Fact {
            id: p.id,
            institution: p.institution_id,
            kind: p.kind,
            title: p.title.clone(),
            start_year: p.start_year,
            end_year: p.end_year,
            current_as_of: p.current_as_of.as_deref().map(day),
            status: p.status,
            decided_at: p.decided_at,
        })
        .collect();
    let places: Vec<Uuid> = facts
        .iter()
        .map(|f| f.institution)
        .chain(roles.iter().map(|r| r.institution))
        .collect();
    let provisional: BTreeSet<Uuid> =
        sqlx::query_scalar("SELECT id FROM scholar_institutions WHERE id=ANY($1) AND ror IS NULL")
            .bind(&places)
            .fetch_all(&mut *conn)
            .await?
            .into_iter()
            .collect();
    let outcome = compare::compare(&facts, &roles, &seen, &provisional);

    sqlx::query(
        "DELETE FROM scholar_profile_support u USING scholar_profile_claims c,
            scholar_profile_snapshots n, scholar_profile_sources s
         WHERE u.claim_id=c.id AND c.snapshot_id=n.id AND n.source_id=s.id AND s.author_id=$1",
    )
    .bind(author.id)
    .execute(&mut *conn)
    .await?;
    let mut changed = json!({"added":0,"updated":0,"withdrawn":0,"reopened":0});
    let mut bump = |key: &str| changed[key] = json!(changed[key].as_i64().unwrap_or(0) + 1);
    for id in &outcome.orphaned {
        // Nobody decided this row and no current source states it any more.
        sqlx::query(
            "DELETE FROM scholar_positions WHERE id=$1 AND author_id=$2
             AND status IN ('reported','corroborated','conflicting')",
        )
        .bind(id)
        .bind(author.id)
        .execute(&mut *conn)
        .await?;
        event(
            conn,
            actor,
            "position.withdrawn",
            author.id,
            &json!({"id":id}),
        )
        .await?;
        bump("withdrawn");
    }
    let mut reopened = false;
    for candidate in &outcome.candidates {
        let id = apply(conn, author.id, actor, candidate, &saved, &mut bump).await?;
        reopened |= candidate.decided && candidate.status == FactStatus::Conflicting;
        for (claims, role) in [
            (&candidate.support, "support"),
            (&candidate.contradiction, "contradiction"),
        ] {
            sqlx::query(
                "INSERT INTO scholar_profile_support(claim_id,position_id,role)
                 SELECT c,$2,$3 FROM unnest($1::uuid[]) c ON CONFLICT DO NOTHING",
            )
            .bind(claims.iter().collect::<Vec<_>>())
            .bind(id)
            .bind(role)
            .execute(&mut *conn)
            .await?;
        }
    }

    // Identifiers. One value names one person. A value that already names
    // someone else is reported and never moved.
    let mut foreign = 0;
    let mut kept = Vec::new();
    for ((scheme, value), claims) in &named {
        let origins: BTreeSet<Origin> = claims.iter().map(|c| c.1).collect();
        let status = if origins.len() >= 2 || origins.contains(&Origin::Institution) {
            FactStatus::Corroborated
        } else {
            FactStatus::Reported
        };
        let owner: Option<(Uuid, FactStatus)> = sqlx::query_as(
            "SELECT author_id,status FROM scholar_person_ids WHERE scheme=$1 AND value=$2",
        )
        .bind(scheme)
        .bind(value)
        .fetch_optional(&mut *conn)
        .await?;
        match owner {
            Some((other, _)) if other != author.id => {
                foreign += 1;
                continue;
            }
            Some((_, FactStatus::Accepted | FactStatus::Rejected)) => {}
            Some((_, old)) if old == status => {}
            Some(_) => {
                sqlx::query(
                    "UPDATE scholar_person_ids SET status=$3,revision=revision+1
                     WHERE scheme=$1 AND value=$2",
                )
                .bind(scheme)
                .bind(value)
                .bind(status)
                .execute(&mut *conn)
                .await?;
            }
            None => {
                sqlx::query(
                    "INSERT INTO scholar_person_ids(author_id,scheme,value,status)
                     VALUES ($1,$2,$3,$4)",
                )
                .bind(author.id)
                .bind(scheme)
                .bind(value)
                .bind(status)
                .execute(&mut *conn)
                .await?;
                let details = json!({"scheme":scheme,"value":value,"status":status});
                event(conn, actor, "identifier.reported", author.id, &details).await?;
            }
        }
        kept.push(format!(
            "{}:{value}",
            json!(scheme).as_str().unwrap_or_default()
        ));
        sqlx::query(
            "INSERT INTO scholar_profile_support(claim_id,id_scheme,id_value,role)
             SELECT c,$2,$3,'support' FROM unnest($1::uuid[]) c ON CONFLICT DO NOTHING",
        )
        .bind(claims.iter().map(|c| c.0).collect::<Vec<_>>())
        .bind(scheme)
        .bind(value)
        .execute(&mut *conn)
        .await?;
    }
    sqlx::query(
        "DELETE FROM scholar_person_ids WHERE author_id=$1
         AND status IN ('reported','corroborated','conflicting')
         AND NOT (scheme || ':' || value = ANY($2))",
    )
    .bind(author.id)
    .bind(&kept)
    .execute(&mut *conn)
    .await?;

    if reopened {
        // A reopened position no longer counts as a documented affiliation.
        discovery::refresh(conn, author.id, None).await?;
    }
    let trained = lineage::reconcile(conn, author, actor).await?;
    evaluate(conn, author, Some(foreign), checked).await?;
    let count = |status: FactStatus| {
        outcome
            .candidates
            .iter()
            .filter(|c| c.status == status)
            .count()
    };
    Ok(json!({
        "claims": rows.len(),
        "unresolved": unresolved,
        "unplaced": outcome.unplaced.len(),
        "positions": {
            "reported": count(FactStatus::Reported),
            "corroborated": count(FactStatus::Corroborated),
            "conflicting": count(FactStatus::Conflicting),
            "accepted": count(FactStatus::Accepted),
            "rejected": count(FactStatus::Rejected),
        },
        "identifiers": {"kept": kept.len(), "foreign": foreign},
        "lineage": trained,
        "changed": changed,
    }))
}

async fn apply(
    conn: &mut PgConnection,
    author: Uuid,
    actor: &str,
    candidate: &Candidate,
    saved: &[Saved],
    bump: &mut impl FnMut(&str),
) -> Result<Uuid> {
    let (end_year, end_month, seen_on) = match candidate.end {
        End::Ended(year, month) => (Some(year), month, None),
        End::Ongoing(day) => (None, None, Some(day.format("%Y-%m-%d").to_string())),
        End::Unknown => (None, None, None),
    };
    let Some(id) = candidate.fact else {
        let id: Uuid = sqlx::query_scalar(
            "INSERT INTO scholar_positions(author_id,institution_id,kind,title,department,
                start_year,start_month,end_year,end_month,current_as_of,status)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::date,$11) RETURNING id",
        )
        .bind(author)
        .bind(candidate.institution)
        .bind(candidate.kind)
        .bind(&candidate.title)
        .bind(&candidate.department)
        .bind(candidate.start.map(|d| d.0))
        .bind(candidate.start.and_then(|d| d.1))
        .bind(end_year)
        .bind(end_month)
        .bind(&seen_on)
        .bind(candidate.status)
        .fetch_one(&mut *conn)
        .await
        .map_err(|err| match err.as_database_error() {
            Some(db) if db.is_unique_violation() => {
                Error::Conflict("two sources describe one position differently".into())
            }
            _ => err.into(),
        })?;
        let details = json!({"id":id,"status":candidate.status});
        event(conn, actor, "position.reported", author, &details).await?;
        bump("added");
        return Ok(id);
    };
    let old = saved
        .iter()
        .find(|p| p.id == id)
        .expect("a loaded position");
    if candidate.decided {
        if candidate.status != old.status {
            sqlx::query("UPDATE scholar_positions SET status=$2,revision=revision+1 WHERE id=$1")
                .bind(id)
                .bind(candidate.status)
                .execute(&mut *conn)
                .await?;
            let details = json!({"id":id,"status":candidate.status,
                "claims":candidate.contradiction});
            event(conn, actor, "position.reopened", author, &details).await?;
            bump("reopened");
        }
    } else {
        let same = (old.kind, &old.title, &old.department, old.status)
            == (
                candidate.kind,
                &candidate.title,
                &candidate.department,
                candidate.status,
            )
            && (old.start_year, old.start_month)
                == (
                    candidate.start.map(|d| d.0),
                    candidate.start.and_then(|d| d.1),
                )
            && (old.end_year, old.end_month) == (end_year, end_month)
            && old.current_as_of.is_some() == seen_on.is_some();
        if !same {
            sqlx::query(
                "UPDATE scholar_positions SET kind=$2,title=$3,department=$4,start_year=$5,
                    start_month=$6,end_year=$7,end_month=$8,current_as_of=$9::date,status=$10,
                    revision=revision+1 WHERE id=$1",
            )
            .bind(id)
            .bind(candidate.kind)
            .bind(&candidate.title)
            .bind(&candidate.department)
            .bind(candidate.start.map(|d| d.0))
            .bind(candidate.start.and_then(|d| d.1))
            .bind(end_year)
            .bind(end_month)
            .bind(&seen_on)
            .bind(candidate.status)
            .execute(&mut *conn)
            .await
            .map_err(|err| match err.as_database_error() {
                Some(db) if db.is_unique_violation() => {
                    Error::Conflict("two sources describe one position differently".into())
                }
                _ => err.into(),
            })?;
            let details = json!({"id":id,"status":candidate.status});
            event(conn, actor, "position.compared", author, &details).await?;
            bump("updated");
        }
    }
    // The day an open role was last seen moves forward without a new revision,
    // so a review in progress stays valid.
    if let Some(day) = candidate.last_seen {
        sqlx::query(
            "UPDATE scholar_positions SET current_as_of=$2::date
             WHERE id=$1 AND end_year IS NULL AND current_as_of < $2::date",
        )
        .bind(id)
        .bind(day.format("%Y-%m-%d").to_string())
        .execute(&mut *conn)
        .await?;
    }
    Ok(id)
}
