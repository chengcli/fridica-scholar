//! Removing a profile deletes what was collected about a person's career:
//! sources with their texts and claims, positions, identifiers, mentorships,
//! listed works and progress. A marker then refuses every way of building it
//! again until a curator lifts it. Confirmed authorships describe the papers
//! and stay, and so does the person's ORCID.
use super::super::{discovery, ingest::clean, Error, Result, Store};
use super::event;
use serde_json::{json, Value};
use sqlx::PgConnection;
use uuid::Uuid;

/// A curator removes a profile or lifts the marker, with the reason.
#[derive(Debug, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RemovalInput {
    pub removed: bool,
    pub evidence: String,
}

/// Refuse to collect or record anything for a removed profile.
pub(super) async fn open(conn: &mut PgConnection, author: Uuid) -> Result<()> {
    let removed: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT FROM scholar_profile_removals WHERE author_id=$1)",
    )
    .bind(author)
    .fetch_one(conn)
    .await?;
    if removed {
        return Err(Error::Conflict(
            "this profile was removed, restore it before recording anything".into(),
        ));
    }
    Ok(())
}

/// When the profile was removed. The reason is in the person's history.
pub(super) async fn marker(conn: &mut PgConnection, author: Uuid) -> Result<Option<Value>> {
    Ok(sqlx::query_scalar(
        "SELECT jsonb_build_object(
            'removed_at',to_char(removed_at AT TIME ZONE 'UTC','YYYY-MM-DD'))
         FROM scholar_profile_removals WHERE author_id=$1",
    )
    .bind(author)
    .fetch_optional(conn)
    .await?)
}

/// Everything the profile work saved under this person. Tables that hang
/// off a source or a position follow by their foreign keys.
const DELETE: [&str; 8] = [
    "DELETE FROM scholar_profile_runs WHERE author_id=$1",
    "DELETE FROM scholar_profile_sources WHERE author_id=$1",
    "DELETE FROM scholar_mentorships WHERE mentor_id=$1 OR mentee_id=$1",
    "DELETE FROM scholar_positions WHERE author_id=$1",
    "DELETE FROM scholar_person_ids WHERE author_id=$1",
    "DELETE FROM scholar_corpus_gaps WHERE author_id=$1",
    "DELETE FROM scholar_profile_sections WHERE author_id=$1",
    // The history keeps that something happened and no longer what it said.
    // A mentorship is also in the other person's history.
    "UPDATE scholar_events SET details='{\"removed\":true}'
     WHERE (entity_id=$1 AND action NOT IN ('profile.removed','profile.restored')
            AND split_part(action,'.',1) IN
                ('position','identifier','source','profile','corpus','mentorship'))
        OR (action LIKE 'mentorship.%'
            AND $1::text IN (details->>'mentor_id',details->>'mentee_id'))",
];

impl Store {
    /// Remove a person's profile, or lift the marker so it can be built
    /// again. Lifting restores nothing. Repeating either request is safe.
    pub async fn set_profile_removal(
        &self,
        author: Uuid,
        mut input: RemovalInput,
        actor: &str,
    ) -> Result<Value> {
        clean(&mut input.evidence, 8192, "evidence")?;
        let mut tx = self.pool.begin().await?;
        // A worker locks its run before the profile. Keep that order.
        sqlx::query("SELECT id FROM scholar_profile_runs WHERE author_id=$1 FOR UPDATE")
            .bind(author)
            .execute(&mut *tx)
            .await?;
        let person = discovery::locked_author(&mut tx, author).await?;
        let standing = marker(&mut tx, author).await?;
        if input.removed && standing.is_none() {
            // The same order as a comparison: the profile, then the lineage.
            sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('scholar:lineage',0))")
                .execute(&mut *tx)
                .await?;
            let mut deleted = Vec::new();
            for statement in DELETE {
                let rows = sqlx::query(statement)
                    .bind(author)
                    .execute(&mut *tx)
                    .await?
                    .rows_affected();
                deleted.push(rows);
            }
            sqlx::query(
                "INSERT INTO scholar_profile_removals(author_id,evidence,actor) VALUES ($1,$2,$3)",
            )
            .bind(author)
            .bind(&input.evidence)
            .bind(actor)
            .execute(&mut *tx)
            .await?;
            let details = json!({
                "evidence": input.evidence, "sources": deleted[1], "mentorships": deleted[2],
                "positions": deleted[3], "identifiers": deleted[4],
            });
            event(&mut tx, actor, "profile.removed", author, &details).await?;
            // An accepted position counted as a documented affiliation.
            discovery::refresh(&mut tx, person.id, None).await?;
        } else if !input.removed && standing.is_some() {
            sqlx::query("DELETE FROM scholar_profile_removals WHERE author_id=$1")
                .bind(author)
                .execute(&mut *tx)
                .await?;
            let details = json!({"evidence": input.evidence});
            event(&mut tx, actor, "profile.restored", author, &details).await?;
        }
        let standing = marker(&mut tx, author).await?;
        tx.commit().await?;
        Ok(json!({"author_id": author, "removed": standing}))
    }
}
