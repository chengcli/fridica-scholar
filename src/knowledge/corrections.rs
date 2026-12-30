//! Curator decisions are re-planned from the database at commit time.
//! No client-provided snapshot authorizes overwriting an assignment.
use super::{discovery, ingest::clean, Error, Result, Store};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::{types::Json, PgConnection};
use uuid::Uuid;

mod plan;
use plan::State;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AffiliationKey {
    pub institution_id: Uuid,
    pub start_year: i32,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "lowercase", deny_unknown_fields)]
pub enum CorrectionRequest {
    Merge {
        source: Uuid,
        target: Uuid,
    },
    Split {
        source: Uuid,
        target: Uuid,
        #[serde(default)]
        paper_ids: Vec<Uuid>,
        #[serde(default)]
        affiliations: Vec<AffiliationKey>,
        /// Research profile facts to move with the papers: position UUIDs,
        /// identifiers as scheme and value, source UUIDs and mentorship UUIDs.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        positions: Vec<Uuid>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        identifiers: Vec<(String, String)>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        sources: Vec<Uuid>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        mentorships: Vec<Uuid>,
    },
    Undo {
        correction_id: Uuid,
    },
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CorrectionDecision {
    pub request: CorrectionRequest,
    pub token: String,
    pub evidence: String,
}

fn conflict(message: &str) -> Error {
    Error::Conflict(message.into())
}

struct Plan {
    pair: [Uuid; 2],
    before: State,
    after: State,
    token: String,
}

async fn snapshot(conn: &mut PgConnection, pair: &[Uuid; 2]) -> Result<State> {
    let Json(state) =
        sqlx::query_scalar::<_, Json<State>>(include_str!("corrections/snapshot.sql"))
            .bind(pair.as_slice())
            .fetch_one(conn)
            .await?;
    if state.profiles.len() != 2 {
        return Err(Error::NotFound);
    }
    Ok(state)
}

// Check both profiles, including assignments held before the merge.
async fn validate_positions(conn: &mut PgConnection, state: &State) -> Result<()> {
    for profile in &state.profiles {
        let ids: Vec<_> = state
            .positions
            .iter()
            .filter(|p| p.author_id == Some(profile.id))
            .map(|p| p.id)
            .collect();
        if !ids.is_empty()
            && sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM scholar_byline_entries b
             WHERE b.id=ANY($1) AND NOT scholar_byline_matches(b,$2,$3))",
            )
            .bind(&ids)
            .bind(&profile.orcid)
            .bind(&profile.openalex_id)
            .fetch_one(&mut *conn)
            .await?
        {
            return Err(conflict(
                "source position conflicts with the proposed person's identifiers",
            ));
        }
    }
    Ok(())
}

async fn plan(conn: &mut PgConnection, request: &CorrectionRequest, lock: bool) -> Result<Plan> {
    if lock {
        discovery::lock_identities(conn).await?;
        sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('scholar:catalogue:curate',0))")
            .execute(&mut *conn)
            .await?;
    }
    let mut undo = None;
    let pair = match request {
        CorrectionRequest::Merge { source, target }
        | CorrectionRequest::Split { source, target, .. } => [*source, *target],
        CorrectionRequest::Undo { correction_id } => {
            let (source, target, reversible, Json(prior), Json(applied)) =
                sqlx::query_as::<_, (Uuid, Uuid, bool, Json<State>, Json<State>)>(
                    "SELECT source,target, undo_of IS NULL AND NOT EXISTS
                        (SELECT FROM scholar_identity_corrections WHERE undo_of=$1),
                     before_state, after_state FROM scholar_identity_corrections WHERE id=$1",
                )
                .bind(correction_id)
                .fetch_optional(&mut *conn)
                .await?
                .ok_or(Error::NotFound)?;
            if !reversible {
                return Err(conflict("this correction cannot be undone again"));
            }
            undo = Some((prior, applied));
            [source, target]
        }
    };
    if pair[0] == pair[1] || pair.iter().any(Uuid::is_nil) {
        return Err(Error::Invalid("select two distinct person UUIDs".into()));
    }
    // A correction would move facts into a removed profile or out of it.
    let removed: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT FROM scholar_profile_removals WHERE author_id=ANY($1))",
    )
    .bind(pair.as_slice())
    .fetch_one(&mut *conn)
    .await?;
    if removed {
        return Err(conflict(
            "one of the profiles was removed, restore it before a correction",
        ));
    }
    if lock {
        // Match the paper-before-profile ordering used by source edits.
        sqlx::query(
            "SELECT id FROM scholar_papers WHERE id IN
            (SELECT paper_id FROM scholar_authorships WHERE author_id=ANY($1))
            ORDER BY id FOR NO KEY UPDATE",
        )
        .bind(pair.as_slice())
        .execute(&mut *conn)
        .await?;
        sqlx::query("SELECT id FROM scholar_authors WHERE id=ANY($1) ORDER BY id FOR UPDATE")
            .bind(pair.as_slice())
            .execute(&mut *conn)
            .await?;
    }
    let before = snapshot(conn, &pair).await?;
    let mut after = if let Some((prior, applied)) = undo {
        if before != applied {
            return Err(conflict(
                "later edits prevent safely reversing this correction",
            ));
        }
        prior
    } else {
        before.project(request)?
    };
    after.advance(&before)?;
    validate_positions(conn, &after).await?;
    let mut digest = Sha256::new();
    serde_json::to_writer(&mut digest, &(request, &before, &after))
        .map_err(|_| Error::Invalid("cannot serialize identity preview".into()))?;
    let token = format!("{:x}", digest.finalize());
    Ok(Plan {
        pair,
        before,
        after,
        token,
    })
}

async fn audit(conn: &mut PgConnection, id: Uuid) -> Result<Value> {
    sqlx::query_scalar(
        "SELECT to_jsonb(c) || jsonb_build_object('undone_by',
        (SELECT id FROM scholar_identity_corrections WHERE undo_of=c.id))
        FROM scholar_identity_corrections c WHERE c.id=$1",
    )
    .bind(id)
    .fetch_optional(conn)
    .await?
    .ok_or(Error::NotFound)
}

impl Store {
    /// Return the direct redirect and the ultimate active person without
    /// silently treating a write to an old UUID as a write to its successor.
    pub async fn author_identity(&self, id: Uuid) -> Result<Value> {
        sqlx::query_scalar(
            "WITH RECURSIVE chain AS (
                SELECT id,redirect_to FROM scholar_authors WHERE id=$1
                UNION
                SELECT a.id,a.redirect_to FROM scholar_authors a JOIN chain c ON a.id=c.redirect_to
             ) SELECT jsonb_build_object('id',$1::uuid,'redirect_to',s.redirect_to,
                                         'canonical_id',t.id)
               FROM chain s,chain t WHERE s.id=$1 AND t.redirect_to IS NULL",
        )
        .bind(id)
        .fetch_optional(&self.pool)
        .await?
        .ok_or(Error::NotFound)
    }

    pub async fn correction(&self, id: Uuid) -> Result<Value> {
        audit(&mut *self.pool.acquire().await?, id).await
    }

    pub async fn preview_correction(&self, request: CorrectionRequest) -> Result<Value> {
        let mut tx = self.pool.begin().await?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            .execute(&mut *tx)
            .await?;
        let p = plan(&mut tx, &request, false).await?;
        tx.commit().await?;
        Ok(json!({"request":request,"token":p.token,"before":p.before,"after":p.after}))
    }

    pub async fn apply_correction(
        &self,
        mut decision: CorrectionDecision,
        actor: &str,
    ) -> Result<Value> {
        clean(&mut decision.evidence, 8192, "correction evidence")?;
        let mut tx = self.pool.begin().await?;
        let p = plan(&mut tx, &decision.request, true).await?;
        if decision.token != p.token {
            return Err(conflict("identity records changed, review a new preview"));
        }
        let split = matches!(decision.request, CorrectionRequest::Split { .. });
        persist(&mut tx, &p, split).await?;
        if snapshot(&mut tx, &p.pair).await? != p.after {
            return Err(conflict("database no longer matches the reviewed change"));
        }
        let undo = match decision.request {
            CorrectionRequest::Undo { correction_id } => Some(correction_id),
            _ => None,
        };
        let id: Uuid = sqlx::query_scalar(
            "INSERT INTO scholar_identity_corrections
                (source,target,undo_of,actor,evidence,request,before_state,after_state)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id",
        )
        .bind(p.pair[0])
        .bind(p.pair[1])
        .bind(undo)
        .bind(actor)
        .bind(&decision.evidence)
        .bind(Json(&decision.request))
        .bind(Json(&p.before))
        .bind(Json(&p.after))
        .fetch_one(&mut *tx)
        .await?;
        // Keep detailed evidence in the curator-only ledger.
        sqlx::query(
            "INSERT INTO scholar_events(actor,entity_id,action,details)
             SELECT $1,entity,'identity.corrected',jsonb_build_object('correction_id',$2::uuid)
             FROM unnest($3::uuid[]) entity",
        )
        .bind(actor)
        .bind(id)
        .bind(p.affected())
        .execute(&mut *tx)
        .await?;
        let result = audit(&mut tx, id).await?;
        tx.commit().await?;
        Ok(result)
    }
}

impl Plan {
    fn affected(&self) -> Vec<Uuid> {
        let mut ids = self.pair.to_vec();
        for (old, new) in self.before.editions.iter().zip(&self.after.editions) {
            if old != new {
                ids.push(new.article_id);
            }
        }
        for link in &self.after.decisions {
            let previous = self
                .before
                .decisions
                .binary_search_by_key(&(link.paper_id, link.author_id), |l| {
                    (l.paper_id, l.author_id)
                });
            if !previous.is_ok_and(|i| self.before.decisions[i] == *link) {
                ids.push(link.paper_id);
            }
        }
        ids.sort_unstable();
        ids.dedup();
        ids
    }
}

// Confirm the destination before moving positions. Revoking a source first
// would fire scholar_revoke_byline and discard the assignment evidence.
const WRITE_LINKS: &str = "
    INSERT INTO scholar_authorships AS old(paper_id,author_id,status,revision,evidence,score,source)
    SELECT paper_id,author_id,status,revision,evidence,score,source
    FROM jsonb_populate_recordset(NULL::scholar_authorships,$1)
    WHERE (status='confirmed')=$2
    ON CONFLICT (paper_id,author_id) DO UPDATE SET status=excluded.status,
        revision=excluded.revision,evidence=excluded.evidence,score=excluded.score,source=excluded.source
    WHERE old.revision<>excluded.revision";

async fn persist(conn: &mut PgConnection, p: &Plan, split: bool) -> Result<()> {
    let state = &p.after;
    let ids = p.pair.as_slice();
    // Clear both unique keys before a transfer in either direction. All
    // changes become visible together, including the correction record.
    sqlx::query("UPDATE scholar_authors SET orcid=NULL,openalex_id=NULL WHERE id=ANY($1)")
        .bind(ids)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE scholar_authors a SET aliases=t.aliases,orcid=t.orcid,openalex_id=t.openalex_id,
         redirect_to=t.redirect_to,revision=t.revision
         FROM jsonb_populate_recordset(NULL::scholar_authors,$1) t WHERE a.id=t.id",
    )
    .bind(Json(&state.profiles))
    .execute(&mut *conn)
    .await?;
    sqlx::query(WRITE_LINKS)
        .bind(Json(&state.decisions))
        .bind(true)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE scholar_byline_entries b SET author_id=t.author_id,revision=t.revision
         FROM jsonb_populate_recordset(NULL::scholar_byline_entries,$1) t
         WHERE b.id=t.id AND b.retired_at IS NULL AND b.author_id IS DISTINCT FROM t.author_id",
    )
    .bind(Json(&state.positions))
    .execute(&mut *conn)
    .await?;
    sqlx::query(WRITE_LINKS)
        .bind(Json(&state.decisions))
        .bind(false)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "WITH moved AS (
          UPDATE scholar_article_authors a SET author_id=t.author_id
          FROM jsonb_populate_recordset(NULL::scholar_article_authors,$1) t
          WHERE a.article_id=t.article_id AND a.ordinal=t.ordinal AND a.author_id<>t.author_id
          RETURNING a.article_id
         ) UPDATE scholar_articles SET revision=revision+1
           WHERE id IN (SELECT article_id FROM moved)",
    )
    .bind(Json(&state.editions))
    .execute(&mut *conn)
    .await?;
    if state.affiliations != p.before.affiliations {
        sqlx::query("DELETE FROM scholar_affiliations WHERE author_id=ANY($1)")
            .bind(ids)
            .execute(&mut *conn)
            .await?;
        sqlx::query(
            "INSERT INTO scholar_affiliations
            SELECT * FROM jsonb_populate_recordset(NULL::scholar_affiliations,$1)",
        )
        .bind(Json(&state.affiliations))
        .execute(&mut *conn)
        .await?;
    }
    sqlx::query(
        "UPDATE scholar_positions p SET author_id=t.author_id,revision=t.revision
         FROM jsonb_to_recordset($1) AS t(key uuid,author_id uuid,revision bigint)
         WHERE p.id=t.key AND p.author_id<>t.author_id",
    )
    .bind(Json(&state.career))
    .execute(&mut *conn)
    .await?;
    sqlx::query(
        "UPDATE scholar_person_ids x SET author_id=t.author_id,revision=t.revision
         FROM jsonb_to_recordset($1) AS t(key jsonb,author_id uuid,revision bigint)
         WHERE x.scheme=t.key->>0 AND x.value=t.key->>1 AND x.author_id<>t.author_id",
    )
    .bind(Json(&state.identifiers))
    .execute(&mut *conn)
    .await?;
    sqlx::query(
        "UPDATE scholar_profile_sources s SET author_id=t.author_id,revision=t.revision
         FROM jsonb_to_recordset($1) AS t(key uuid,author_id uuid,revision bigint)
         WHERE s.id=t.key AND s.author_id<>t.author_id",
    )
    .bind(Json(&state.sources))
    .execute(&mut *conn)
    .await?;
    sqlx::query(
        "UPDATE scholar_corpus_gaps g SET author_id=t.author_id
         FROM jsonb_to_recordset($1) AS t(key uuid,author_id uuid)
         WHERE g.id=t.key AND g.author_id<>t.author_id",
    )
    .bind(Json(&state.gaps))
    .execute(&mut *conn)
    .await?;
    sqlx::query(
        "UPDATE scholar_mentorships m SET mentor_id=t.mentor_id,mentee_id=t.mentee_id,
            position_id=t.position_id,revision=t.revision
         FROM jsonb_to_recordset($1)
            AS t(key uuid,mentor_id uuid,mentee_id uuid,position_id uuid,revision bigint)
         WHERE m.id=t.key AND (m.mentor_id,m.mentee_id,m.position_id)
            IS DISTINCT FROM (t.mentor_id,t.mentee_id,t.position_id)",
    )
    .bind(Json(&state.lineage))
    .execute(&mut *conn)
    .await?;
    if split {
        // A quote in one person's source no longer backs the other's fact.
        super::profile::detach_support(conn, ids).await?;
    }
    // Progress is derived. Recompute it for whoever still has a profile.
    super::profile::refresh_progress(conn, ids).await?;
    if state.hints != p.before.hints {
        sqlx::query("DELETE FROM scholar_discovery_hints WHERE author_id=ANY($1)")
            .bind(ids)
            .execute(&mut *conn)
            .await?;
        sqlx::query(
            "INSERT INTO scholar_discovery_hints
             SELECT h.* FROM jsonb_populate_recordset(NULL::scholar_discovery_hints,$1) h
             WHERE NOT EXISTS(SELECT FROM scholar_authors a
                              WHERE a.openalex_id=h.openalex_id AND a.id<>h.author_id)",
        )
        .bind(Json(&state.hints))
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}
