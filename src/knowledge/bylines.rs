//! A source position identifies an observation. A separate, revisioned
//! decision may bind it to an already confirmed author of the paper.
use super::{ingest::clean, Contributor, Error, Result, Store};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::types::Json;
use uuid::Uuid;

#[derive(Debug, Serialize, Deserialize)]
pub struct BylineEntry {
    pub id: Uuid,
    pub paper_id: Uuid,
    pub source: String,
    pub position: i32,
    pub contributor: Contributor,
    pub revision: i64,
    pub author_id: Option<Uuid>,
    pub author_orcid: Option<String>,
    pub evidence: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BylineDecision {
    /// Require an explicit JSON null to clear an existing assignment.
    #[serde(deserialize_with = "Option::deserialize")]
    pub author_id: Option<Uuid>,
    pub expected_revision: i64,
    pub evidence: String,
}

impl Store {
    /// Return each source's ordered byline, including duplicate names.
    pub async fn bylines(&self, paper: Uuid) -> Result<Vec<BylineEntry>> {
        let Json(entries) = sqlx::query_scalar::<_, Json<Vec<BylineEntry>>>(
            "SELECT coalesce((
                 SELECT jsonb_agg(to_jsonb(b) || jsonb_build_object('author_orcid',a.orcid)
                                  ORDER BY b.source,b.position)
                 FROM scholar_byline_entries b LEFT JOIN scholar_authors a ON a.id=b.author_id
                 WHERE b.paper_id=p.id AND b.retired_at IS NULL
             ),'[]') FROM scholar_papers p WHERE p.id=$1",
        )
        .bind(paper)
        .fetch_optional(&self.pool)
        .await?
        .ok_or(Error::NotFound)?;
        Ok(entries)
    }

    /// No name matching or authorship creation is allowed here. Serialize
    /// with paper imports, authorship corrections and identifier edits.
    pub async fn link_byline(
        &self,
        id: Uuid,
        mut decision: BylineDecision,
        actor: &str,
    ) -> Result<BylineEntry> {
        clean(&mut decision.evidence, 8192, "byline evidence")?;
        if decision.expected_revision < 0 {
            return Err(Error::Invalid("invalid byline revision".into()));
        }
        let mut tx = self.pool.begin().await?;
        let paper: Uuid = sqlx::query_scalar(
            "SELECT p.id FROM scholar_papers p JOIN scholar_byline_entries b ON b.paper_id=p.id
             WHERE b.id=$1 FOR NO KEY UPDATE OF p",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        let Json(mut entry) = sqlx::query_scalar::<_, Json<BylineEntry>>(
            "SELECT to_jsonb(b) || jsonb_build_object('author_orcid',a.orcid)
             FROM scholar_byline_entries b LEFT JOIN scholar_authors a ON a.id=b.author_id
             WHERE b.id=$1 AND b.retired_at IS NULL FOR UPDATE OF b",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or_else(|| Error::Conflict("byline changed, reload the paper".into()))?;
        if entry.author_id == decision.author_id
            && entry.evidence.as_ref() == Some(&decision.evidence)
        {
            tx.commit().await?;
            return Ok(entry);
        }
        if entry.revision != decision.expected_revision {
            return Err(Error::Conflict(
                "byline revision changed, reload the paper".into(),
            ));
        }
        let previous = entry.author_id;
        entry.author_orcid = if let Some(author) = decision.author_id {
            let (orcid, compatible): (Option<String>, bool) = sqlx::query_as(
                "SELECT a.orcid,scholar_byline_matches(b,a.orcid,a.openalex_id)
                 FROM scholar_authors a JOIN scholar_authorships l ON l.author_id=a.id
                 JOIN scholar_byline_entries b ON b.paper_id=l.paper_id
                 WHERE a.id=$1 AND a.redirect_to IS NULL AND b.id=$2 AND l.status='confirmed'
                 FOR SHARE OF a",
            )
            .bind(author)
            .bind(id)
            .fetch_optional(&mut *tx)
            .await?
            .ok_or_else(|| Error::Conflict("confirm this author on the paper first".into()))?;
            if !compatible {
                return Err(Error::Conflict(
                    "verify the source identifiers on this profile first".into(),
                ));
            }
            orcid
        } else {
            None
        };
        entry.author_id = decision.author_id;
        entry.evidence = Some(decision.evidence);
        entry.revision += 1;
        sqlx::query(
            "UPDATE scholar_byline_entries SET author_id=$2, revision=$3, evidence=$4 WHERE id=$1",
        )
        .bind(id)
        .bind(entry.author_id)
        .bind(entry.revision)
        .bind(&entry.evidence)
        .execute(&mut *tx)
        .await
        .map_err(|err| {
            if err.as_database_error().and_then(|e| e.constraint())
                == Some("scholar_active_contributor")
            {
                Error::Conflict("author already linked to another position in this byline".into())
            } else {
                err.into()
            }
        })?;
        sqlx::query(
            "INSERT INTO scholar_events(actor,action,entity_id,details) VALUES ($1,'byline.changed',$2,$3)",
        ).bind(actor).bind(paper)
            .bind(json!({"entry_id":id, "source":entry.source, "position":entry.position,
                "previous_author_id":previous,"author_id":entry.author_id,
                "revision":entry.revision,"evidence":entry.evidence}))
            .execute(&mut *tx).await?;
        tx.commit().await?;
        Ok(entry)
    }
}
