use super::{ingest::clean, Error, Result, Store};
use regex::Regex;
use serde::{Deserialize, Serialize};
use sqlx::{types::Json, PgConnection};
use std::sync::LazyLock;
use uuid::Uuid;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CitationInput {
    pub cited: Uuid,
    pub evidence: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct Citation {
    pub citing: Uuid,
    pub cited: Uuid,
    pub evidence: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
#[serde(deny_unknown_fields)]
pub struct AffiliationInput {
    pub institution: String,
    pub ror: Option<String>,
    pub department: Option<String>,
    pub research_group: Option<String>,
    pub start_year: i32,
    pub end_year: Option<i32>,
    pub evidence: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, sqlx::FromRow)]
pub struct Affiliation {
    pub author_id: Uuid,
    pub institution_id: Uuid,
    #[serde(flatten)]
    #[sqlx(flatten)]
    pub details: AffiliationInput,
}

/// Accept a bare ROR ID or its URL. The identifier decides institution identity.
pub(super) fn normalize_ror(ror: &mut String) -> Result<()> {
    static ID: LazyLock<Regex> =
        LazyLock::new(|| Regex::new("^0[0-9a-hjkmnp-tv-z]{6}[0-9]{2}$").unwrap());
    clean(ror, 128, "ROR")?;
    *ror = ror
        .strip_prefix("https://ror.org/")
        .unwrap_or(ror)
        .to_ascii_lowercase();
    if !ID.is_match(ror) {
        return Err(Error::Invalid("invalid ROR identifier".into()));
    }
    Ok(())
}

/// Reuse the institution with this name and ROR ID, or create it. A name never
/// merges with a different ROR ID.
pub(super) async fn institution(
    conn: &mut PgConnection,
    name: &str,
    ror: Option<&str>,
) -> Result<Uuid> {
    sqlx::query(
        "INSERT INTO scholar_institutions(id,name,ror) VALUES ($1,$2,$3)
         ON CONFLICT DO NOTHING",
    )
    .bind(Uuid::new_v4())
    .bind(name)
    .bind(ror)
    .execute(&mut *conn)
    .await?;
    sqlx::query_scalar(
        "SELECT id FROM scholar_institutions WHERE name=$1 AND ror IS NOT DISTINCT FROM $2",
    )
    .bind(name)
    .bind(ror)
    .fetch_optional(conn)
    .await?
    .ok_or_else(|| Error::Conflict("ROR belongs to a different institution".into()))
}

fn relation_error(error: sqlx::Error) -> Error {
    if error
        .as_database_error()
        .is_some_and(|e| e.is_foreign_key_violation())
    {
        Error::NotFound
    } else {
        Error::Database(error)
    }
}

impl AffiliationInput {
    fn normalize(&mut self) -> Result<()> {
        clean(&mut self.institution, 512, "institution")?;
        clean(&mut self.evidence, 8192, "evidence")?;
        if let Some(department) = &mut self.department {
            clean(department, 512, "department")?;
        }
        if let Some(group) = &mut self.research_group {
            clean(group, 512, "research group")?;
        }
        if let Some(ror) = &mut self.ror {
            normalize_ror(ror)?;
        }
        if !(1..=9999).contains(&self.start_year)
            || self
                .end_year
                .is_some_and(|y| !(self.start_year..=9999).contains(&y))
        {
            return Err(Error::Invalid("invalid affiliation years".into()));
        }
        Ok(())
    }
}

impl Store {
    /// Return outgoing references and incoming citations, preserving direction.
    pub async fn citations(&self, paper: Uuid) -> Result<Vec<Citation>> {
        Ok(sqlx::query_as(
            "SELECT * FROM scholar_citations WHERE citing=$1 OR cited=$1 ORDER BY citing,cited",
        )
        .bind(paper)
        .fetch_all(&self.pool)
        .await?)
    }

    pub async fn add_citation(
        &self,
        citing: Uuid,
        mut input: CitationInput,
        actor: &str,
    ) -> Result<Citation> {
        if citing == input.cited {
            return Err(Error::Invalid("a paper cannot cite itself".into()));
        }
        clean(&mut input.evidence, 8192, "evidence")?;
        let mut tx = self.pool.begin().await?;
        let inserted = sqlx::query(
            "INSERT INTO scholar_citations(citing,cited,evidence)
             VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
        )
        .bind(citing)
        .bind(input.cited)
        .bind(&input.evidence)
        .execute(&mut *tx)
        .await
        .map_err(relation_error)?
        .rows_affected();
        let citation: Citation =
            sqlx::query_as("SELECT * FROM scholar_citations WHERE citing=$1 AND cited=$2")
                .bind(citing)
                .bind(input.cited)
                .fetch_one(&mut *tx)
                .await?;
        if citation.evidence != input.evidence {
            return Err(Error::Conflict(
                "citation already has different evidence".into(),
            ));
        }
        if inserted > 0 {
            sqlx::query(
                "INSERT INTO scholar_events(actor,action,entity_id,details)
                 VALUES ($1,'citation.added',$2,$3)",
            )
            .bind(actor)
            .bind(citing)
            .bind(Json(&citation))
            .execute(&mut *tx)
            .await?;
        }
        tx.commit().await?;
        Ok(citation)
    }

    pub async fn affiliations(&self, author: Uuid) -> Result<Vec<Affiliation>> {
        Ok(sqlx::query_as(
            "SELECT * FROM scholar_affiliation_records WHERE author_id=$1
             ORDER BY start_year DESC,institution,institution_id",
        )
        .bind(author)
        .fetch_all(&self.pool)
        .await?)
    }

    pub async fn add_affiliation(
        &self,
        author: Uuid,
        mut input: AffiliationInput,
        actor: &str,
    ) -> Result<Affiliation> {
        input.normalize()?;
        let mut tx = self.pool.begin().await?;
        // The FK alone also accepts a retired profile. Serialize with a merge
        // before inserting any facts or refreshing its suggestions.
        super::discovery::locked_author(&mut tx, author).await?;
        let institution = institution(&mut tx, &input.institution, input.ror.as_deref()).await?;
        let inserted = sqlx::query(
            "INSERT INTO scholar_affiliations(author_id,institution_id,start_year,end_year,
                                              department,research_group,evidence)
             VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING",
        )
        .bind(author)
        .bind(institution)
        .bind(input.start_year)
        .bind(input.end_year)
        .bind(&input.department)
        .bind(&input.research_group)
        .bind(&input.evidence)
        .execute(&mut *tx)
        .await
        .map_err(relation_error)?
        .rows_affected();
        let affiliation: Affiliation = sqlx::query_as(
            "SELECT * FROM scholar_affiliation_records
             WHERE author_id=$1 AND institution_id=$2 AND start_year=$3",
        )
        .bind(author)
        .bind(institution)
        .bind(input.start_year)
        .fetch_one(&mut *tx)
        .await?;
        if affiliation.details != input {
            return Err(Error::Conflict(
                "affiliation already has different details".into(),
            ));
        }
        if inserted > 0 {
            sqlx::query(
                "INSERT INTO scholar_events(actor,action,entity_id,details)
                 VALUES ($1,'affiliation.added',$2,$3)",
            )
            .bind(actor)
            .bind(author)
            .bind(Json(&affiliation))
            .execute(&mut *tx)
            .await?;
            super::discovery::refresh(&mut tx, author, None).await?;
        }
        tx.commit().await?;
        Ok(affiliation)
    }
}
