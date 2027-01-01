//! Who trained whom. A mentorship links two profiles. A source states it from
//! either side as a claim that names the other person. An identifier finds
//! that person. A name alone supports a link that already exists and never
//! creates one. Co-authorship during the training years is shown as a
//! candidate on read and is never saved.
use super::super::{authors, discovery, ingest::clean, openalex, Author, Error, Result, Store};
use super::{
    compare::Origin, event, identifier, removal, sources, FactDecision, FactStatus,
    IdentifierScheme, PositionKind,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{types::Json, PgConnection};
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

/// A lineage read follows at most this many generations each way.
const MAX_DEPTH: u8 = 4;
/// One generation lists at most this many links.
const MAX_LINKS: i64 = 500;

#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize, sqlx::Type,
)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub enum MentorKind {
    DoctoralAdvisor,
    DoctoralCoadvisor,
    MastersAdvisor,
    UndergraduateAdvisor,
    PostdoctoralMentor,
}

impl MentorKind {
    /// The mentee's training stage this kind belongs to.
    pub(super) fn training(self) -> PositionKind {
        match self {
            Self::DoctoralAdvisor | Self::DoctoralCoadvisor => PositionKind::Doctoral,
            Self::MastersAdvisor => PositionKind::Masters,
            Self::UndergraduateAdvisor => PositionKind::Undergraduate,
            Self::PostdoctoralMentor => PositionKind::Postdoctoral,
        }
    }
}

/// The same mapping for a mentorship row `m`.
const TRAINING: &str = "CASE m.kind WHEN 'postdoctoral_mentor' THEN 'postdoctoral'
    WHEN 'masters_advisor' THEN 'masters' WHEN 'undergraduate_advisor' THEN 'undergraduate'
    ELSE 'doctoral' END";

/// A curator records who mentored the person named in the request path.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MentorshipInput {
    pub mentor: Uuid,
    pub kind: MentorKind,
    /// The mentee's training position, when they hold several of this kind.
    pub position_id: Option<Uuid>,
    pub evidence: String,
}

/// The other person in a lineage claim, as the source names them.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Named {
    pub name: String,
    pub kind: MentorKind,
    /// The year the degree or the stay ended, when the source gives one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub year: Option<i32>,
    /// Identifiers the source itself gives for that person.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub ids: BTreeMap<String, String>,
}

impl Named {
    /// Normalize the name and the identifiers. An identifier that is not
    /// well formed is dropped. A claim without a usable name is refused.
    pub(super) fn check(&mut self) -> bool {
        self.name = self.name.split_whitespace().collect::<Vec<_>>().join(" ");
        for (scheme, raw) in std::mem::take(&mut self.ids) {
            let value = match scheme.as_str() {
                "orcid" => authors::orcid(&raw).ok(),
                "openalex" => openalex::id(&raw, 'A').ok(),
                other => serde_json::from_value::<IdentifierScheme>(json!(other))
                    .ok()
                    .and_then(|scheme| identifier(scheme, &raw).ok()),
            };
            if let Some(value) = value {
                self.ids.insert(scheme, value);
            }
        }
        !self.name.is_empty()
            && self.name.len() <= 256
            && self.name.chars().any(char::is_alphabetic)
            && self.year.is_none_or(|y| (1000..=9999).contains(&y))
    }
}

/// One current lineage claim on a bound source.
#[derive(Debug, Clone)]
struct Said {
    claim: Uuid,
    /// The person the source is about.
    owner: Uuid,
    origin: Origin,
    /// True when the claim names the owner's mentor.
    mentor: bool,
    named: Named,
}

/// Mentor, mentee and kind.
type Key = (Uuid, Uuid, MentorKind);

#[derive(Debug, Clone, sqlx::FromRow)]
struct Edge {
    id: Uuid,
    mentor_id: Uuid,
    mentee_id: Uuid,
    kind: MentorKind,
    status: FactStatus,
    revision: i64,
    evidence: Option<String>,
}

impl Edge {
    fn key(&self) -> Key {
        (self.mentor_id, self.mentee_id, self.kind)
    }

    fn decided(&self) -> bool {
        matches!(self.status, FactStatus::Accepted | FactStatus::Rejected)
    }
}

/// The claims behind one link. Everything one person wrote about themselves
/// is one voice. So is everything of one other origin.
#[derive(Debug, Default, PartialEq)]
struct Backing {
    claims: BTreeSet<Uuid>,
    voices: BTreeSet<(Origin, Option<Uuid>)>,
    /// A claim found the other person by an identifier. Without one, a link
    /// nobody decided rests on a name and is withdrawn.
    anchored: bool,
}

impl Backing {
    /// An institution's record stands alone. Otherwise two voices are needed.
    fn status(&self) -> FactStatus {
        if self.voices.len() >= 2 || self.voices.iter().any(|v| v.0 == Origin::Institution) {
            FactStatus::Corroborated
        } else {
            FactStatus::Reported
        }
    }

    fn stated_by(&self, mentor: Uuid) -> String {
        // A fixed order, so the same voices always read the same.
        let voices: BTreeSet<(u8, &str)> = self
            .voices
            .iter()
            .map(|(origin, owner)| match (origin, owner) {
                (Origin::Own, Some(owner)) if *owner == mentor => (1, "the mentor"),
                (Origin::Own, _) => (0, "the mentee"),
                (Origin::Institution, _) => (2, "an institution"),
                (Origin::ThirdParty, _) => (3, "a third party"),
                (Origin::Publication, _) => (4, "a publication"),
                (Origin::Registry, _) => (5, "a registry"),
            })
            .collect();
        let voices: Vec<&str> = voices.into_iter().map(|v| v.1).collect();
        format!("Stated by {}", voices.join(" and "))
    }
}

/// Whether a claim's wording can mean this person. A different ORCID or
/// OpenAlex ID rules the person out, whatever the name.
fn names(person: &Author, named: &Named) -> bool {
    let differs = |held: &Option<String>, scheme: &str| matches!((held, named.ids.get(scheme)), (Some(a), Some(b)) if a != b);
    let key = discovery::name_key(&named.name);
    !differs(&person.orcid, "orcid")
        && !differs(&person.openalex_id, "openalex")
        && std::iter::once(&person.name)
            .chain(&person.aliases)
            .any(|name| discovery::name_key(name) == key)
}

/// Sort the claims that involve one person into the links they support.
/// `mine` are that person's identifiers. `holders` says who holds each
/// identifier a claim gives. `people` are the profiles already linked to
/// the person. Returns the links and the person's claims that find nobody.
fn sort(
    me: &Author,
    mine: &BTreeSet<(String, String)>,
    edges: &[Edge],
    people: &BTreeMap<Uuid, Author>,
    holders: &BTreeMap<(String, String), BTreeSet<Uuid>>,
    said: Vec<Said>,
) -> (BTreeMap<Key, Backing>, Vec<Said>) {
    let mut links: BTreeMap<Key, Backing> = BTreeMap::new();
    let mut unnamed = Vec::new();
    for s in said {
        let kind = s.named.kind;
        let (key, anchored) = if s.owner == me.id {
            let by_id: BTreeSet<Uuid> = s
                .named
                .ids
                .iter()
                .filter_map(|(scheme, value)| holders.get(&(scheme.clone(), value.clone())))
                .flatten()
                .copied()
                .collect();
            let other = match by_id.len() {
                1 => by_id.first().copied(),
                // A name finds only someone already linked this way.
                0 => {
                    let mut fits = edges
                        .iter()
                        .filter(|e| e.kind == kind && e.status != FactStatus::Rejected)
                        .filter_map(|e| match s.mentor {
                            true if e.mentee_id == me.id => Some(e.mentor_id),
                            false if e.mentor_id == me.id => Some(e.mentee_id),
                            _ => None,
                        })
                        .filter(|id| people.get(id).is_some_and(|p| names(p, &s.named)));
                    match (fits.next(), fits.next()) {
                        (Some(only), None) => Some(only),
                        _ => None,
                    }
                }
                // Identifiers of two people describe nobody.
                _ => None,
            };
            match other {
                Some(other) if other == me.id => continue,
                Some(other) if s.mentor => ((other, me.id, kind), by_id.len() == 1),
                Some(other) => ((me.id, other, kind), by_id.len() == 1),
                None => {
                    unnamed.push(s);
                    continue;
                }
            }
        } else {
            // Another person's source. It counts when it gives one of this
            // person's identifiers, or names them on a link that exists.
            let key = if s.mentor {
                (me.id, s.owner, kind)
            } else {
                (s.owner, me.id, kind)
            };
            let stated = s
                .named
                .ids
                .iter()
                .any(|(scheme, value)| mine.contains(&(scheme.clone(), value.clone())));
            let linked = edges
                .iter()
                .any(|e| e.key() == key && e.status != FactStatus::Rejected);
            if !(stated || (linked && names(me, &s.named))) {
                continue;
            }
            (key, stated)
        };
        let backing = links.entry(key).or_default();
        backing.anchored |= anchored;
        backing.claims.insert(s.claim);
        backing
            .voices
            .insert((s.origin, (s.origin == Origin::Own).then_some(s.owner)));
    }
    (links, unnamed)
}

struct Gathered {
    edges: Vec<Edge>,
    links: BTreeMap<Key, Backing>,
    unnamed: Vec<Said>,
}

/// One writer at a time decides what the lineage says. Taken after the
/// profile locks.
async fn lock(conn: &mut PgConnection) -> Result<()> {
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('scholar:lineage',0))")
        .execute(conn)
        .await?;
    Ok(())
}

async fn edges_of(conn: &mut PgConnection, author: Uuid) -> Result<Vec<Edge>> {
    Ok(sqlx::query_as(
        "SELECT id,mentor_id,mentee_id,kind,status,revision,evidence FROM scholar_mentorships
         WHERE mentor_id=$1 OR mentee_id=$1 ORDER BY id",
    )
    .bind(author)
    .fetch_all(conn)
    .await?)
}

/// Read every current claim that involves this person and sort it.
async fn gather(conn: &mut PgConnection, author: &Author) -> Result<Gathered> {
    let edges = edges_of(conn, author.id).await?;
    let partners: Vec<Uuid> = edges
        .iter()
        .map(|e| {
            if e.mentor_id == author.id {
                e.mentee_id
            } else {
                e.mentor_id
            }
        })
        .collect();
    let mut mine: BTreeSet<(String, String)> = sqlx::query_as(
        "SELECT scheme,value FROM scholar_person_ids WHERE author_id=$1 AND status='accepted'",
    )
    .bind(author.id)
    .fetch_all(&mut *conn)
    .await?
    .into_iter()
    .collect();
    for (scheme, value) in [("orcid", &author.orcid), ("openalex", &author.openalex_id)] {
        if let Some(value) = value {
            mine.insert((scheme.to_owned(), value.clone()));
        }
    }
    let patterns: Vec<Value> = mine
        .iter()
        .map(|(scheme, value)| json!({ scheme: value }))
        .collect();
    let rows: Vec<(Uuid, Uuid, String, Json<Value>, Origin)> = sqlx::query_as(&format!(
        "SELECT c.id,s.author_id,c.predicate,c.value,c.origin
         FROM scholar_profile_claims c
         JOIN scholar_profile_snapshots n ON n.id=c.snapshot_id
         JOIN scholar_profile_sources s ON s.id=n.source_id AND s.binding IN {}
         JOIN scholar_authors a ON a.id=s.author_id AND a.redirect_to IS NULL
         WHERE c.predicate IN ('mentor','trainee')
           AND NOT EXISTS (SELECT FROM scholar_profile_snapshots m WHERE m.source_id=n.source_id
               AND (m.retrieved_at > n.retrieved_at
                    OR (m.retrieved_at = n.retrieved_at AND m.id < n.id)))
           AND (s.author_id=$1 OR s.author_id=ANY($2) OR c.value->'ids' @> ANY($3::jsonb[]))
         ORDER BY c.id",
        sources::BOUND
    ))
    .bind(author.id)
    .bind(&partners)
    .bind(&patterns)
    .fetch_all(&mut *conn)
    .await?;
    let said: Vec<Said> = rows
        .into_iter()
        .filter_map(|(claim, owner, predicate, value, origin)| {
            Some(Said {
                claim,
                owner,
                origin,
                mentor: predicate == "mentor",
                named: serde_json::from_value(value.0).ok()?,
            })
        })
        .collect();

    let people: BTreeMap<Uuid, Author> = sqlx::query_scalar::<_, Json<Author>>(
        "SELECT to_jsonb(a) FROM scholar_authors a WHERE id=ANY($1) AND redirect_to IS NULL",
    )
    .bind(&partners)
    .fetch_all(&mut *conn)
    .await?
    .into_iter()
    .map(|a| (a.0.id, a.0))
    .collect();
    let given: BTreeSet<(&String, &String)> = said
        .iter()
        .filter(|s| s.owner == author.id)
        .flat_map(|s| &s.named.ids)
        .collect();
    let (schemes, values): (Vec<&String>, Vec<&String>) = given.into_iter().unzip();
    let held: Vec<(String, String, Uuid)> = sqlx::query_as(
        "WITH given AS (SELECT * FROM unnest($1::text[],$2::text[]) g(scheme,value))
         SELECT g.scheme,g.value,a.id FROM given g JOIN scholar_authors a
            ON a.redirect_to IS NULL AND ((g.scheme='orcid' AND a.orcid=g.value)
                OR (g.scheme='openalex' AND a.openalex_id=g.value))
         -- A statement does not link a removed profile again.
         WHERE NOT EXISTS (SELECT FROM scholar_profile_removals r WHERE r.author_id=a.id)
         UNION
         SELECT g.scheme,g.value,a.id FROM given g
         JOIN scholar_person_ids p ON p.scheme=g.scheme AND p.value=g.value
            AND p.status='accepted'
         JOIN scholar_authors a ON a.id=p.author_id AND a.redirect_to IS NULL",
    )
    .bind(&schemes)
    .bind(&values)
    .fetch_all(&mut *conn)
    .await?;
    let mut holders: BTreeMap<(String, String), BTreeSet<Uuid>> = BTreeMap::new();
    for (scheme, value, id) in held {
        holders.entry((scheme, value)).or_default().insert(id);
    }
    let (links, unnamed) = sort(author, &mine, &edges, &people, &holders, said);
    Ok(Gathered {
        edges,
        links,
        unnamed,
    })
}

/// Whether `find` is `start` or one of its academic ancestors, ignoring one
/// link and every rejected one.
async fn ancestor(conn: &mut PgConnection, start: Uuid, find: Uuid, skip: Uuid) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "WITH RECURSIVE up(id) AS (
            SELECT $1::uuid
            UNION
            SELECT m.mentor_id FROM scholar_mentorships m JOIN up ON m.mentee_id=up.id
            WHERE m.status<>'rejected' AND m.id<>$3)
         SELECT EXISTS (SELECT FROM up WHERE id=$2)",
    )
    .bind(start)
    .bind(find)
    .bind(skip)
    .fetch_one(conn)
    .await?)
}

const LOOP: &str = "the mentee is recorded as an academic ancestor of the mentor";

/// Both people see the change in their history.
async fn note(
    conn: &mut PgConnection,
    actor: &str,
    action: &str,
    key: Key,
    id: Uuid,
) -> Result<()> {
    let saved: Value = sqlx::query_scalar(
        "SELECT to_jsonb(m) - 'created_at' - 'decided_at' FROM scholar_mentorships m WHERE id=$1",
    )
    .bind(id)
    .fetch_optional(&mut *conn)
    .await?
    .unwrap_or_else(|| json!({"id":id,"mentor_id":key.0,"mentee_id":key.1,"kind":key.2}));
    for person in [key.1, key.0] {
        event(conn, actor, action, person, &saved).await?;
    }
    Ok(())
}

/// Bring this person's links in line with what the current claims say.
/// Decided links stay. A link nobody decided follows its claims, and
/// disappears with the last of them.
pub(super) async fn reconcile(
    conn: &mut PgConnection,
    author: &Author,
    actor: &str,
) -> Result<Value> {
    lock(conn).await?;
    let found = gather(conn, author).await?;
    let mut fresh = BTreeSet::new();
    for (key, backing) in &found.links {
        if !backing.anchored || found.edges.iter().any(|e| e.key() == *key) {
            continue;
        }
        let evidence = backing.stated_by(key.0);
        let edge: Edge = sqlx::query_as(
            "INSERT INTO scholar_mentorships(mentor_id,mentee_id,kind,status,evidence)
             VALUES ($1,$2,$3,'reported',$4)
             RETURNING id,mentor_id,mentee_id,kind,status,revision,evidence",
        )
        .bind(key.0)
        .bind(key.1)
        .bind(key.2)
        .bind(&evidence)
        .fetch_one(&mut *conn)
        .await?;
        fresh.insert(edge.id);
    }
    // A new link lets the other person's sources that only print a name
    // count as well. Read once more with the new links in place.
    let Gathered {
        edges,
        links,
        unnamed,
    } = if fresh.is_empty() {
        found
    } else {
        gather(conn, author).await?
    };
    let mut kept = Vec::new();
    for edge in edges {
        let backing = links
            .get(&edge.key())
            .filter(|b| edge.decided() || b.anchored);
        let Some(backing) = backing else {
            if !edge.decided() {
                // Nobody decided this link and no current source states it.
                sqlx::query("DELETE FROM scholar_mentorships WHERE id=$1")
                    .bind(edge.id)
                    .execute(&mut *conn)
                    .await?;
                note(conn, actor, "mentorship.withdrawn", edge.key(), edge.id).await?;
            }
            continue;
        };
        if !edge.decided() {
            let said = backing.stated_by(edge.mentor_id);
            let (status, evidence) =
                if ancestor(conn, edge.mentor_id, edge.mentee_id, edge.id).await? {
                    (FactStatus::Conflicting, format!("{said}, but {LOOP}"))
                } else {
                    (backing.status(), said)
                };
            let new = fresh.contains(&edge.id);
            if new || status != edge.status || Some(&evidence) != edge.evidence.as_ref() {
                sqlx::query(
                    "UPDATE scholar_mentorships SET status=$2,evidence=$3,revision=revision+$4
                     WHERE id=$1",
                )
                .bind(edge.id)
                .bind(status)
                .bind(&evidence)
                .bind(i64::from(!new))
                .execute(&mut *conn)
                .await?;
                let action = if new {
                    "mentorship.reported"
                } else {
                    "mentorship.updated"
                };
                note(conn, actor, action, edge.key(), edge.id).await?;
            }
        }
        kept.push((edge, backing));
    }
    let ids: Vec<Uuid> = kept.iter().map(|(e, _)| e.id).collect();
    sqlx::query("DELETE FROM scholar_profile_support WHERE mentorship_id=ANY($1)")
        .bind(&ids)
        .execute(&mut *conn)
        .await?;
    for (edge, backing) in &kept {
        sqlx::query(
            "INSERT INTO scholar_profile_support(claim_id,mentorship_id,role)
             SELECT c,$2,'support' FROM unnest($1::uuid[]) c ON CONFLICT DO NOTHING",
        )
        .bind(backing.claims.iter().collect::<Vec<_>>())
        .bind(edge.id)
        .execute(&mut *conn)
        .await?;
    }
    Ok(json!({
        "links": kept.len(),
        "new": fresh.len(),
        "unnamed": unnamed.len(),
    }))
}

/// What the lineage part of the progress needs to know.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub(super) struct Standing {
    /// Links with this person that no curator decided.
    pub waiting: usize,
    /// Mentors a source names who match no profile.
    pub unnamed: usize,
    /// The person holds a doctoral position.
    pub doctoral: bool,
    /// A doctoral advisor is accepted.
    pub advisor: bool,
    /// Every link and its revision, so a change is noticed.
    pub links: Vec<(Uuid, i64)>,
}

impl Standing {
    pub fn state(&self) -> (&'static str, Option<String>) {
        if self.waiting > 0 {
            let reason = format!("{} awaiting a decision", self.waiting);
            ("review", Some(reason))
        } else if self.unnamed > 0 {
            let reason = format!("{} named mentors match no profile", self.unnamed);
            ("blocked", Some(reason))
        } else if self.doctoral && !self.advisor {
            ("blocked", Some("no doctoral advisor is accepted".into()))
        } else {
            ("current", None)
        }
    }
}

/// None when no source and no position says anything about training.
pub(super) async fn standing(conn: &mut PgConnection, author: &Author) -> Result<Option<Standing>> {
    let Gathered { edges, unnamed, .. } = gather(conn, author).await?;
    let doctoral: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT FROM scholar_positions
                        WHERE author_id=$1 AND kind='doctoral' AND status<>'rejected')",
    )
    .bind(author.id)
    .fetch_one(conn)
    .await?;
    let live: Vec<&Edge> = edges
        .iter()
        .filter(|e| e.status != FactStatus::Rejected)
        .collect();
    let unnamed = unnamed.iter().filter(|s| s.mentor).count();
    if live.is_empty() && unnamed == 0 && !doctoral {
        return Ok(None);
    }
    Ok(Some(Standing {
        waiting: live.iter().filter(|e| !e.decided()).count(),
        unnamed,
        doctoral,
        advisor: live.iter().any(|e| {
            e.mentee_id == author.id
                && e.status == FactStatus::Accepted
                && e.kind.training() == PositionKind::Doctoral
        }),
        links: edges.iter().map(|e| (e.id, e.revision)).collect(),
    }))
}

/// One generation of links for several people. `up` reads their mentors.
/// A reader of a private library gets accepted and corroborated links
/// without evidence, revisions or sources.
async fn generation(
    conn: &mut PgConnection,
    people: &[Uuid],
    up: bool,
    reader: bool,
) -> Result<Vec<(Uuid, Value)>> {
    let (from, to) = if up {
        ("mentee_id", "mentor_id")
    } else {
        ("mentor_id", "mentee_id")
    };
    Ok(sqlx::query_as(&format!(
        "SELECT m.{from}, jsonb_build_object('id',m.id,'kind',m.kind,'status',m.status,
            'person',jsonb_build_object('id',a.id,'name',a.name,'orcid',a.orcid,
                'indexed',EXISTS (SELECT FROM scholar_authorships w
                                  WHERE w.author_id=a.id AND w.status='confirmed')),
            'training',CASE WHEN tp.id IS NULL THEN NULL ELSE jsonb_build_object(
                'position_id',tp.id,'institution',ti.name,'start_year',tp.start_year,
                'end_year',tp.end_year,'status',tp.status) END)
            || CASE WHEN $2 THEN '{{}}'::jsonb ELSE jsonb_build_object(
                'revision',m.revision,'evidence',m.evidence,
                'sources',(SELECT coalesce(jsonb_agg(DISTINCT jsonb_build_object(
                        'kind',s.kind,'origin',c.origin,
                        'about',CASE WHEN s.author_id=m.mentor_id THEN 'mentor' ELSE 'mentee' END)),
                        '[]')
                    FROM scholar_profile_support u
                    JOIN scholar_profile_claims c ON c.id=u.claim_id
                    JOIN scholar_profile_snapshots n ON n.id=c.snapshot_id
                    JOIN scholar_profile_sources s ON s.id=n.source_id
                    WHERE u.mentorship_id=m.id),
                -- Null when either side has no dated position to compare.
                'overlaps',CASE WHEN tp.id IS NULL OR coalesce(tp.start_year,tp.end_year) IS NULL
                    THEN NULL ELSE (SELECT bool_or(coalesce(q.start_year,0) <=
                            coalesce(tp.end_year,tp.start_year)
                        AND coalesce(q.end_year,9999) >= coalesce(tp.start_year,tp.end_year))
                      FROM scholar_positions q WHERE q.author_id=m.mentor_id
                        AND q.status<>'rejected' AND q.institution_id=tp.institution_id
                        AND coalesce(q.start_year,q.end_year) IS NOT NULL) END) END
         FROM scholar_mentorships m
         JOIN scholar_authors a ON a.id=m.{to} AND a.redirect_to IS NULL
         LEFT JOIN LATERAL (
             SELECT (array_agg(p.id))[1] AS id FROM scholar_positions p
             WHERE p.author_id=m.mentee_id AND p.status<>'rejected'
               AND (NOT $2 OR p.status IN ('accepted','corroborated'))
               AND CASE WHEN m.position_id IS NOT NULL THEN p.id=m.position_id
                        ELSE p.kind={TRAINING} END
             HAVING count(*)=1) anchor ON true
         LEFT JOIN scholar_positions tp ON tp.id=anchor.id
         LEFT JOIN scholar_institutions ti ON ti.id=tp.institution_id
         WHERE m.{from}=ANY($1) AND m.status<>'rejected'
           AND (NOT $2 OR m.status IN ('accepted','corroborated'))
         ORDER BY tp.end_year NULLS LAST, tp.start_year NULLS LAST, a.name, m.id
         LIMIT $3"
    ))
    .bind(people)
    .bind(reader)
    .bind(MAX_LINKS)
    .fetch_all(conn)
    .await?)
}

/// Follow links from one person for `depth` generations and nest them.
async fn tree(
    conn: &mut PgConnection,
    root: Uuid,
    up: bool,
    depth: u8,
    reader: bool,
) -> Result<Vec<Value>> {
    let mut by: BTreeMap<Uuid, Vec<Value>> = BTreeMap::new();
    let mut seen = BTreeSet::from([root]);
    let mut frontier = vec![root];
    for _ in 0..depth {
        if frontier.is_empty() {
            break;
        }
        let rows = generation(conn, &frontier, up, reader).await?;
        frontier.clear();
        for (from, link) in rows {
            let person: Option<Uuid> = serde_json::from_value(link["person"]["id"].clone()).ok();
            if let Some(person) = person {
                if seen.insert(person) {
                    frontier.push(person);
                }
            }
            by.entry(from).or_default().push(link);
        }
    }
    fn nest(
        of: Uuid,
        by: &BTreeMap<Uuid, Vec<Value>>,
        key: &str,
        left: u8,
        path: &mut Vec<Uuid>,
    ) -> Vec<Value> {
        let mut out = Vec::new();
        for link in by.get(&of).into_iter().flatten() {
            let mut link = link.clone();
            let person: Option<Uuid> = serde_json::from_value(link["person"]["id"].clone()).ok();
            if let Some(person) = person.filter(|p| left > 1 && !path.contains(p)) {
                path.push(person);
                link[key] = json!(nest(person, by, key, left - 1, path));
                path.pop();
            }
            out.push(link);
        }
        out
    }
    let key = if up { "mentors" } else { "trainees" };
    Ok(nest(root, &by, key, depth, &mut vec![root]))
}

/// The people who trained this person and the people they trained, one
/// generation each way, for the profile.
pub(super) async fn summary(conn: &mut PgConnection, author: Uuid, reader: bool) -> Result<Value> {
    Ok(json!({
        "mentors": tree(conn, author, true, 1, reader).await?,
        "trainees": tree(conn, author, false, 1, reader).await?,
    }))
}

/// Co-authors who could have supervised a training stage: confirmed
/// co-authors of the person's lead-author papers from those years who held
/// a faculty or research post at the same institution. Never saved.
async fn probable(conn: &mut PgConnection, author: Uuid) -> Result<Vec<Value>> {
    Ok(sqlx::query_scalar(
        "WITH training AS (
            SELECT p.id,p.kind,p.institution_id,i.name AS institution,
                coalesce(p.start_year,p.end_year-k.span) AS first,
                coalesce(p.end_year,p.start_year+k.span) AS last
            FROM scholar_positions p JOIN scholar_institutions i ON i.id=p.institution_id,
            LATERAL (SELECT CASE p.kind WHEN 'doctoral' THEN 7 ELSE 4 END AS span) k
            WHERE p.author_id=$1 AND p.status<>'rejected'
              AND p.kind IN ('undergraduate','masters','doctoral','postdoctoral')
              AND coalesce(p.start_year,p.end_year) IS NOT NULL
         ), lead AS (
            SELECT t.paper_id,w.year FROM scholar_author_tiers t
            JOIN scholar_papers w ON w.id=t.paper_id
            WHERE t.author_id=$1 AND t.tier IN ('A','B') AND w.year IS NOT NULL
         ), pairs AS (
            SELECT tr.id,tr.kind,tr.institution,tr.first,tr.last,c.author_id AS mentor,
                count(DISTINCT l.paper_id) AS papers,
                count(DISTINCT l.paper_id) FILTER (WHERE s.tier='C') AS senior
            FROM training tr
            JOIN lead l ON l.year BETWEEN tr.first AND tr.last+1
            JOIN scholar_authorships c ON c.paper_id=l.paper_id AND c.status='confirmed'
                AND c.author_id<>$1
            LEFT JOIN scholar_author_tiers s ON s.paper_id=l.paper_id AND s.author_id=c.author_id
            WHERE EXISTS (SELECT FROM scholar_positions q
                WHERE q.author_id=c.author_id AND q.institution_id=tr.institution_id
                  AND q.status<>'rejected' AND q.kind IN ('faculty','research_staff','emeritus')
                  AND coalesce(q.start_year,0) <= tr.last AND coalesce(q.end_year,9999) >= tr.first)
              -- A link of this stage between the two, decided or not, says more.
              AND NOT EXISTS (SELECT FROM scholar_mentorships m
                WHERE m.mentee_id=$1 AND m.mentor_id=c.author_id AND tr.kind=CASE m.kind
                    WHEN 'postdoctoral_mentor' THEN 'postdoctoral'
                    WHEN 'masters_advisor' THEN 'masters'
                    WHEN 'undergraduate_advisor' THEN 'undergraduate' ELSE 'doctoral' END)
            GROUP BY tr.id,tr.kind,tr.institution,tr.first,tr.last,c.author_id
         )
         SELECT jsonb_build_object('status','inferred','training',jsonb_build_object(
                'position_id',x.id,'kind',x.kind,'institution',x.institution,
                'first_year',x.first,'last_year',x.last),
            'person',jsonb_build_object('id',a.id,'name',a.name,'orcid',a.orcid),
            'papers',x.papers,'senior_author',x.senior,
            'basis','co-authored lead-author papers during the training years')
         FROM pairs x JOIN scholar_authors a ON a.id=x.mentor AND a.redirect_to IS NULL
         ORDER BY x.first,x.id,x.papers DESC,x.senior DESC,a.name,a.id LIMIT 50",
    )
    .bind(author)
    .fetch_all(conn)
    .await?)
}

impl Store {
    /// Mentors, trainees and academic siblings of one person, with the
    /// evidence standing of every link. Named people who match no profile
    /// and co-authors who may have supervised are listed apart. Nothing in
    /// those two lists is a recorded fact.
    pub async fn lineage(&self, id: Uuid, depth: Option<u8>) -> Result<Value> {
        let depth = depth.unwrap_or(2);
        if !(1..=MAX_DEPTH).contains(&depth) {
            return Err(Error::Invalid("depth is between 1 and 4".into()));
        }
        let mut tx = self.pool.begin().await?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            .execute(&mut *tx)
            .await?;
        // Sources of a link and named people come from claims of current snapshots.
        sources::curator(&mut tx).await?;
        let author: Author = sqlx::query_scalar::<_, Json<Author>>(
            "SELECT to_jsonb(a) FROM scholar_authors a WHERE id=$1 AND redirect_to IS NULL",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?
        .0;
        let training: Vec<Value> = sqlx::query_scalar(
            "SELECT jsonb_build_object('position_id',p.id,'kind',p.kind,'institution',i.name,
                'start_year',p.start_year,'end_year',p.end_year,'status',p.status)
             FROM scholar_positions p JOIN scholar_institutions i ON i.id=p.institution_id
             WHERE p.author_id=$1 AND p.status<>'rejected'
               AND p.kind IN ('undergraduate','masters','doctoral','postdoctoral')
             ORDER BY p.start_year NULLS LAST,p.end_year NULLS LAST,p.id",
        )
        .bind(id)
        .fetch_all(&mut *tx)
        .await?;
        let mentors = tree(&mut tx, id, true, depth, false).await?;
        let trainees = tree(&mut tx, id, false, depth, false).await?;
        // Other people trained by the same mentor in the same way.
        let siblings: Vec<Value> = sqlx::query_scalar(
            "SELECT jsonb_build_object('person',jsonb_build_object('id',a.id,'name',a.name,
                    'orcid',a.orcid),'kind',o.kind,'status',o.status,
                'through',jsonb_build_object('id',t.id,'name',t.name))
             FROM scholar_mentorships m
             JOIN scholar_mentorships o ON o.mentor_id=m.mentor_id AND o.mentee_id<>m.mentee_id
                AND o.status<>'rejected'
             JOIN scholar_authors a ON a.id=o.mentee_id AND a.redirect_to IS NULL
             JOIN scholar_authors t ON t.id=m.mentor_id AND t.redirect_to IS NULL
             WHERE m.mentee_id=$1 AND m.status<>'rejected'
             ORDER BY t.name,a.name,o.id LIMIT $2",
        )
        .bind(id)
        .bind(MAX_LINKS)
        .fetch_all(&mut *tx)
        .await?;
        let Gathered { unnamed, .. } = gather(&mut tx, &author).await?;
        let mut named = Vec::new();
        for said in unnamed.iter().take(100) {
            let candidates: Vec<Value> = sqlx::query_scalar(
                "SELECT jsonb_build_object('id',a.id,'name',a.name,'orcid',a.orcid)
                 FROM scholar_authors a WHERE a.redirect_to IS NULL AND a.id<>$2
                   AND EXISTS (SELECT FROM unnest(array_append(a.aliases,a.name)) n
                       WHERE lower(regexp_replace(btrim(replace(n,'.','')),'\\s+',' ','g'))=$1)
                 ORDER BY a.name,a.id LIMIT 5",
            )
            .bind(discovery::name_key(&said.named.name))
            .bind(id)
            .fetch_all(&mut *tx)
            .await?;
            named.push(json!({
                "relation": if said.mentor { "mentor" } else { "trainee" },
                "name": said.named.name, "kind": said.named.kind, "year": said.named.year,
                "ids": said.named.ids, "origin": said.origin, "claim": said.claim,
                // People with this name. A curator decides whether one is meant.
                "candidates": candidates,
            }));
        }
        let probable = probable(&mut tx, id).await?;
        tx.commit().await?;
        Ok(json!({
            "author_id": id, "depth": depth, "training": training, "mentors": mentors,
            "trainees": trainees, "siblings": siblings, "named": named, "probable": probable,
        }))
    }

    /// Record with evidence who mentored a person. The link is accepted.
    /// Repeating the same request is safe.
    pub async fn add_mentorship(
        &self,
        mentee: Uuid,
        mut input: MentorshipInput,
        actor: &str,
    ) -> Result<Value> {
        clean(&mut input.evidence, 8192, "evidence")?;
        if input.mentor == mentee {
            return Err(Error::Invalid("a person cannot mentor themselves".into()));
        }
        let mut tx = self.pool.begin().await?;
        // Lock both profiles in one order, so two requests cannot wait on each other.
        let mut people = BTreeMap::new();
        for id in BTreeSet::from([mentee, input.mentor]) {
            people.insert(id, discovery::locked_author(&mut tx, id).await?);
            removal::open(&mut tx, id).await?;
        }
        lock(&mut tx).await?;
        if let Some(position) = input.position_id {
            let fits: bool = sqlx::query_scalar(
                "SELECT EXISTS (SELECT FROM scholar_positions
                    WHERE id=$1 AND author_id=$2 AND kind=$3 AND status<>'rejected')",
            )
            .bind(position)
            .bind(mentee)
            .bind(input.kind.training())
            .fetch_one(&mut *tx)
            .await?;
            if !fits {
                return Err(Error::Invalid(
                    "the position is not a training stage of this kind held by the mentee".into(),
                ));
            }
        }
        let key = (input.mentor, mentee, input.kind);
        let held = edges_of(&mut tx, mentee)
            .await?
            .into_iter()
            .find(|e| e.key() == key);
        let id = match held {
            Some(edge) if edge.status == FactStatus::Accepted => edge.id,
            Some(_) => {
                return Err(Error::Conflict(
                    "this mentorship is already recorded, decide it at its revision".into(),
                ))
            }
            None => {
                if ancestor(&mut tx, input.mentor, mentee, Uuid::nil()).await? {
                    return Err(Error::Conflict(format!("{LOOP}, reject that link first")));
                }
                let id: Uuid = sqlx::query_scalar(
                    "INSERT INTO scholar_mentorships
                        (mentor_id,mentee_id,kind,position_id,status,evidence,decided_at)
                     VALUES ($1,$2,$3,$4,'accepted',$5,now()) RETURNING id",
                )
                .bind(input.mentor)
                .bind(mentee)
                .bind(input.kind)
                .bind(input.position_id)
                .bind(&input.evidence)
                .fetch_one(&mut *tx)
                .await?;
                note(&mut tx, actor, "mentorship.added", key, id).await?;
                // Claims that only name the other person now have a link to support.
                for person in people.values() {
                    reconcile(&mut tx, person, actor).await?;
                    sources::evaluate(&mut tx, person, None, false).await?;
                }
                id
            }
        };
        let saved = mentorship(&mut tx, id).await?;
        tx.commit().await?;
        Ok(saved)
    }

    /// Accept or reject a link at the revision the curator read.
    pub async fn decide_mentorship(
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
        let (mentor, mentee, kind): (Uuid, Uuid, MentorKind) =
            sqlx::query_as("SELECT mentor_id,mentee_id,kind FROM scholar_mentorships WHERE id=$1")
                .bind(id)
                .fetch_optional(&mut *tx)
                .await?
                .ok_or(Error::NotFound)?;
        let mut people = Vec::new();
        for person in BTreeSet::from([mentor, mentee]) {
            people.push(discovery::locked_author(&mut tx, person).await?);
            removal::open(&mut tx, person).await?;
        }
        lock(&mut tx).await?;
        if decision.status == FactStatus::Accepted && ancestor(&mut tx, mentor, mentee, id).await? {
            return Err(Error::Conflict(format!("{LOOP}, reject that link first")));
        }
        let updated = sqlx::query(
            "UPDATE scholar_mentorships SET status=$3,evidence=$4,revision=revision+1,
                decided_at=now()
             WHERE id=$1 AND revision=$2 AND mentor_id=$5 AND mentee_id=$6",
        )
        .bind(id)
        .bind(decision.expected_revision)
        .bind(decision.status)
        .bind(&decision.evidence)
        .bind(mentor)
        .bind(mentee)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        if updated == 0 {
            return Err(Error::Conflict(
                "mentorship changed, review its current revision".into(),
            ));
        }
        note(
            &mut tx,
            actor,
            "mentorship.decided",
            (mentor, mentee, kind),
            id,
        )
        .await?;
        for person in &people {
            sources::evaluate(&mut tx, person, None, false).await?;
        }
        let saved = mentorship(&mut tx, id).await?;
        tx.commit().await?;
        Ok(saved)
    }
}

async fn mentorship(conn: &mut PgConnection, id: Uuid) -> Result<Value> {
    sqlx::query_scalar(
        "SELECT to_jsonb(m) - 'created_at' - 'decided_at' FROM scholar_mentorships m WHERE id=$1",
    )
    .bind(id)
    .fetch_optional(conn)
    .await?
    .ok_or(Error::NotFound)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn id(n: u128) -> Uuid {
        Uuid::from_u128(n)
    }

    fn person(n: u128, name: &str, orcid: Option<&str>) -> Author {
        serde_json::from_value(json!({
            "id": id(n), "name": name, "orcid": orcid, "openalex_id": null,
            "aliases": [], "revision": 1,
        }))
        .unwrap()
    }

    fn said(n: u128, owner: u128, origin: Origin, mentor: bool, name: &str) -> Said {
        Said {
            claim: id(n),
            owner: id(owner),
            origin,
            mentor,
            named: Named {
                name: name.into(),
                kind: MentorKind::DoctoralAdvisor,
                year: None,
                ids: BTreeMap::new(),
            },
        }
    }

    fn with(mut s: Said, scheme: &str, value: &str) -> Said {
        s.named.ids.insert(scheme.into(), value.into());
        s
    }

    fn edge(n: u128, mentor: u128, mentee: u128, status: FactStatus) -> Edge {
        Edge {
            id: id(n),
            mentor_id: id(mentor),
            mentee_id: id(mentee),
            kind: MentorKind::DoctoralAdvisor,
            status,
            revision: 1,
            evidence: None,
        }
    }

    const MIRA: &str = "0000-0002-1825-0097";
    const RUTH: &str = "0000-0001-5109-3700";

    #[test]
    fn a_claim_is_cleaned_and_a_malformed_identifier_is_dropped() {
        let mut named: Named = serde_json::from_value(json!({
            "name": "  Ruth   Okafor ", "kind": "doctoral_advisor", "year": 2011,
            "ids": {"orcid": format!("https://orcid.org/{RUTH}"), "wikidata": "42",
                    "mgp": "12345", "homepage": "x"},
        }))
        .unwrap();
        assert!(named.check());
        assert_eq!(named.name, "Ruth Okafor");
        assert_eq!(
            named.ids,
            BTreeMap::from([
                ("mgp".into(), "12345".into()),
                ("orcid".into(), RUTH.into())
            ])
        );
        for bad in [
            json!({"name": " ", "kind": "doctoral_advisor"}),
            json!({"name": "2011", "kind": "doctoral_advisor"}),
            json!({"name": "Ruth Okafor", "kind": "doctoral_advisor", "year": 11}),
        ] {
            let mut named: Named = serde_json::from_value(bad).unwrap();
            assert!(!named.check());
        }
        // An unknown kind of mentoring is no claim.
        assert!(serde_json::from_value::<Named>(json!({"name":"R","kind":"friend"})).is_err());
    }

    #[test]
    fn an_identifier_finds_a_person_and_a_name_alone_creates_nothing() {
        let mira = person(1, "Mira Chen", Some(MIRA));
        let mine = BTreeSet::from([("orcid".to_owned(), MIRA.to_owned())]);
        let holders = BTreeMap::from([(
            ("orcid".to_owned(), RUTH.to_owned()),
            BTreeSet::from([id(2)]),
        )]);
        let none = BTreeMap::new();

        // Her CV names an advisor without an identifier. Nobody is linked.
        let cv = said(10, 1, Origin::Own, true, "Ruth Okafor");
        let (links, unnamed) = sort(&mira, &mine, &[], &none, &holders, vec![cv.clone()]);
        assert!(links.is_empty());
        assert_eq!(unnamed.len(), 1);

        // With the advisor's ORCID the same statement is a reported link.
        let page = with(cv.clone(), "orcid", RUTH);
        let (links, unnamed) = sort(&mira, &mine, &[], &none, &holders, vec![page.clone()]);
        let key = (id(2), id(1), MentorKind::DoctoralAdvisor);
        assert!(unnamed.is_empty());
        assert_eq!(links[&key].status(), FactStatus::Reported);
        assert_eq!(links[&key].stated_by(id(2)), "Stated by the mentee");

        // Two of her own sources are one voice. The advisor's page is a second.
        let again = with(said(11, 1, Origin::Own, true, "R. Okafor"), "orcid", RUTH);
        let (links, _) = sort(
            &mira,
            &mine,
            &[],
            &none,
            &holders,
            vec![page.clone(), again],
        );
        assert_eq!(links[&key].status(), FactStatus::Reported);
        assert_eq!(links[&key].claims.len(), 2);
        let students = with(said(12, 2, Origin::Own, false, "M. Chen"), "orcid", MIRA);
        let both = vec![page.clone(), students];
        let (links, _) = sort(&mira, &mine, &[], &none, &holders, both);
        assert_eq!(links[&key].status(), FactStatus::Corroborated);
        assert_eq!(
            links[&key].stated_by(id(2)),
            "Stated by the mentee and the mentor"
        );

        // A thesis record held by the institution stands alone.
        let thesis = with(
            said(13, 1, Origin::Institution, true, "Okafor, Ruth"),
            "orcid",
            RUTH,
        );
        let (links, _) = sort(&mira, &mine, &[], &none, &holders, vec![thesis]);
        assert_eq!(links[&key].status(), FactStatus::Corroborated);

        // Identifiers of two people describe nobody.
        let mut holders = holders;
        holders.insert(("mgp".into(), "7".into()), BTreeSet::from([id(3)]));
        let mixed = with(page.clone(), "mgp", "7");
        let (links, unnamed) = sort(&mira, &mine, &[], &none, &holders, vec![mixed]);
        assert!(links.is_empty() && unnamed.len() == 1);
        // A source cannot make a person their own advisor.
        let own = with(cv, "orcid", MIRA);
        let holders = BTreeMap::from([(
            ("orcid".to_owned(), MIRA.to_owned()),
            BTreeSet::from([id(1)]),
        )]);
        let (links, unnamed) = sort(&mira, &mine, &[], &none, &holders, vec![own]);
        assert!(links.is_empty() && unnamed.is_empty());
    }

    #[test]
    fn a_name_supports_only_a_link_that_exists_and_a_different_orcid_rules_it_out() {
        let mira = person(1, "Mira Chen", Some(MIRA));
        let mine = BTreeSet::from([("orcid".to_owned(), MIRA.to_owned())]);
        let ruth = person(2, "Ruth Okafor", Some(RUTH));
        let people = BTreeMap::from([(id(2), ruth)]);
        let holders = BTreeMap::new();
        let edges = [edge(20, 2, 1, FactStatus::Accepted)];
        let key = (id(2), id(1), MentorKind::DoctoralAdvisor);

        // A curator linked the two. Both name-only statements now support it.
        let cv = said(10, 1, Origin::Own, true, "Okafor, Ruth");
        let students = said(11, 2, Origin::Own, false, "Mira Chen");
        let all = vec![cv.clone(), students.clone()];
        let (links, unnamed) = sort(&mira, &mine, &edges, &people, &holders, all);
        assert!(unnamed.is_empty());
        assert_eq!(links[&key].claims, BTreeSet::from([id(10), id(11)]));

        // The same wording for another kind of mentoring links nobody.
        let mut postdoc = cv.clone();
        postdoc.named.kind = MentorKind::PostdoctoralMentor;
        let (links, unnamed) = sort(&mira, &mine, &edges, &people, &holders, vec![postdoc]);
        assert!(links.is_empty() && unnamed.len() == 1);

        // A namesake with another ORCID is another person.
        let other = with(cv, "orcid", "0000-0002-9079-593X");
        let (links, unnamed) = sort(&mira, &mine, &edges, &people, &holders, vec![other]);
        assert!(links.is_empty() && unnamed.len() == 1);
        let stranger = with(students, "orcid", "0000-0002-9079-593X");
        let (links, _) = sort(&mira, &mine, &edges, &people, &holders, vec![stranger]);
        assert!(links.is_empty());
        // A page about someone unrelated that happens to list her name is ignored.
        let unrelated = said(12, 3, Origin::Own, false, "Mira Chen");
        let (links, _) = sort(&mira, &mine, &edges, &people, &holders, vec![unrelated]);
        assert!(links.is_empty());
    }

    #[test]
    fn progress_waits_for_decisions_then_for_an_accepted_doctoral_advisor() {
        let state = |s: Standing| s.state().0;
        let base = Standing {
            doctoral: true,
            ..Standing::default()
        };
        assert_eq!(state(base.clone()), "blocked");
        assert_eq!(
            state(Standing {
                waiting: 1,
                ..base.clone()
            }),
            "review"
        );
        assert_eq!(
            state(Standing {
                unnamed: 2,
                advisor: true,
                ..base.clone()
            }),
            "blocked"
        );
        assert_eq!(
            state(Standing {
                advisor: true,
                ..base
            }),
            "current"
        );
        assert_eq!(state(Standing::default()), "current");
    }
}
