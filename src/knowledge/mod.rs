//! Persistent library shared by authenticated clients. External library keys
//! identify copies, while papers and people have stable Scholar IDs.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{postgres::PgPoolOptions, types::Json, PgPool};
use uuid::Uuid;

mod authors;
mod bylines;
mod candidates;
mod catalogue;
mod corrections;
mod integrity;
mod libraries;
pub use catalogue::{ArticleInput, JournalInput};
pub use corrections::{AffiliationKey, CorrectionDecision, CorrectionRequest};
pub use integrity::{IntegrityDigest, IntegrityFinding, IntegrityReport};
mod crossref;
mod discovery;
mod scans;
pub use scans::ScanOptions;
mod doi_agent;
mod evolution;
mod openalex;
pub mod paragraphs;
mod profile;
mod trajectory;
use discovery::matching_contributor;
pub use discovery::{Discovery, DiscoveryReport, Provider, Suggestion};
pub use evolution::{Evolution, EvolutionFilter, Inventory};
pub use trajectory::Trajectory;
mod http;
mod ingest;
mod relations;
mod semantic;
pub use authors::{Author, AuthorInput, AuthorUpdate, Decision, Link, Status};
pub use bylines::{BylineDecision, BylineEntry};
pub use candidates::{BylineCandidate, BylineComparison, BylineOutcome};
pub use http::{router, serve, Access};
pub use ingest::publication_doi;
pub use profile::{
    ClaimInput, FactDecision, FactStatus, FactsAccepted, GapInput, IdentifierInput,
    IdentifierScheme, MentorKind, MentorshipInput, Origin, PositionInput, PositionKind,
    ProfileRunOptions, RemovalInput, ReviewedIdentifier, ReviewedPosition, SnapshotInput,
    SourceDecision, SourceInput, SourceVerdict,
};
pub use relations::{Affiliation, AffiliationInput, Citation, CitationInput};
pub use semantic::validate_attributes;

#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("{0}")]
    Invalid(String),
    #[error("{0}")]
    Provider(&'static str),
    #[error("{0}")]
    Conflict(String),
    #[error("membership changed without a new item version, confirm before replacing collections and tags")]
    MembershipConflict(i64),
    #[error("record not found")]
    NotFound,
    #[error("not authorized for this action")]
    Forbidden,
    #[error("database operation failed")]
    Database(#[from] sqlx::Error),
    #[error("database migration failed")]
    Migration(#[from] sqlx::migrate::MigrateError),
}

pub type Result<T> = std::result::Result<T, Error>;

#[derive(Clone)]
pub struct Store {
    pool: PgPool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExternalItem {
    pub manager: String,
    pub library: String,
    pub key: String,
    pub version: i64,
    pub modified_at: Option<String>,
    /// Only supplied on a confirmed retry. Never part of the stored snapshot.
    #[serde(skip_serializing)]
    pub expected_revision: Option<i64>,
    #[serde(default)]
    pub collections: Vec<String>,
    #[serde(default)]
    pub tags: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Contributor {
    pub name: String,
    pub orcid: Option<String>,
    pub openalex_id: Option<String>,
    #[serde(default)]
    pub affiliations: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PaperInput {
    pub title: String,
    pub year: Option<i32>,
    pub journal: Option<String>,
    pub doi: Option<String>,
    pub bibcode: Option<String>,
    pub arxiv_id: Option<String>,
    pub openalex_id: Option<String>,
    /// Omit to preserve a source's previous byline. An empty array clears it.
    pub contributors: Option<Vec<Contributor>>,
    pub topics: Option<Vec<String>>,
    pub external: Option<ExternalItem>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Paper {
    pub id: Uuid,
    pub title: String,
    pub year: Option<i32>,
    pub journal: Option<String>,
    pub doi: Option<String>,
    pub bibcode: Option<String>,
    pub arxiv_id: Option<String>,
    pub openalex_id: Option<String>,
    #[serde(default)]
    pub contributors: Vec<Contributor>,
    #[serde(default)]
    pub topics: Vec<String>,
    pub authors: Vec<Link>,
    pub external_items: Vec<ExternalItem>,
    pub versions: Vec<Version>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Version {
    pub kind: String,
    pub identifier: String,
}

#[derive(Clone, Copy, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Match {
    #[default]
    All,
    Any,
}

#[derive(Default, Debug, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Filter {
    pub author_ids: Vec<Uuid>,
    #[serde(rename = "match")]
    pub mode: Match,
    pub manager: Option<String>,
    pub library: Option<String>,
    pub collection: Option<String>,
    pub tag: Option<String>,
    pub year_from: Option<i32>,
    pub year_to: Option<i32>,
    pub text: Option<String>,
    pub limit: Option<i64>,
    pub offset: i64,
}

impl Store {
    pub fn from_pool(pool: PgPool) -> Self {
        Self { pool }
    }

    pub async fn connect(url: &str) -> Result<Self> {
        let pool = PgPoolOptions::new()
            .max_connections(10)
            .connect(url)
            .await?;
        Ok(Self::from_pool(pool))
    }

    /// SQLx serializes concurrent schema upgrades using PostgreSQL advisory locks.
    pub async fn migrate(&self) -> Result<()> {
        sqlx::migrate!("./migrations").run(&self.pool).await?;
        Ok(())
    }

    /// Check the embedded schema without running any DDL as a restricted role.
    pub async fn check_schema(&self) -> Result<()> {
        let versions: Vec<(i64, Vec<u8>)> = sqlx::query_as(
            "SELECT version, checksum FROM _sqlx_migrations WHERE success ORDER BY version",
        )
        .fetch_all(&self.pool)
        .await?;
        if !sqlx::migrate!("./migrations")
            .iter()
            .map(|m| (m.version, m.checksum.as_ref()))
            .eq(versions.iter().map(|(v, hash)| (*v, hash.as_slice())))
        {
            return Err(Error::Invalid(
                "run db migrate with the matching schema owner first".into(),
            ));
        }
        Ok(())
    }

    pub async fn import(&self, input: PaperInput, actor: &str) -> Result<Paper> {
        let id = ingest::ingest(self, input, actor).await?;
        self.paper(id).await
    }

    pub async fn paper(&self, id: Uuid) -> Result<Paper> {
        sqlx::query_scalar::<_, Json<Paper>>(
            "SELECT to_jsonb(r) FROM scholar_records r WHERE r.id=$1",
        )
        .bind(id)
        .fetch_optional(&self.pool)
        .await?
        .map(|v| v.0)
        .ok_or(Error::NotFound)
    }

    /// Collection, tag and library must match the *same* local copy of a paper.
    pub async fn papers(&self, mut filter: Filter) -> Result<Vec<Paper>> {
        let limit = filter.limit.unwrap_or(100);
        if !(1..=500).contains(&limit) || filter.offset < 0 || filter.author_ids.len() > 100 {
            return Err(Error::Invalid(
                "expected limit 1..500, nonnegative offset and at most 100 authors".into(),
            ));
        }
        if filter
            .year_from
            .zip(filter.year_to)
            .is_some_and(|(lo, hi)| lo > hi)
        {
            return Err(Error::Invalid("year_from must not exceed year_to".into()));
        }
        filter.author_ids.sort_unstable();
        filter.author_ids.dedup();
        let rows = sqlx::query_scalar::<_, Json<Paper>>(
            r#"
            SELECT to_jsonb(r) FROM scholar_records r
            WHERE ($1::integer IS NULL OR r.year >= $1)
              AND ($2::integer IS NULL OR r.year <= $2)
              AND (cardinality($3::uuid[]) = 0 OR
                (SELECT count(*) FROM scholar_authorships a
                 WHERE a.paper_id=r.id AND a.author_id=ANY($3) AND a.status='confirmed')
                >= CASE WHEN $4 THEN cardinality($3) ELSE 1 END)
              AND (($5::text IS NULL AND $6::text IS NULL AND $7::text IS NULL AND $8::text IS NULL)
                OR EXISTS (SELECT 1 FROM scholar_external_items i WHERE i.paper_id=r.id
                  AND ($5 IS NULL OR i.manager=$5) AND ($6 IS NULL OR i.library=$6)
                  AND ($7 IS NULL OR i.collections @> ARRAY[$7])
                  AND ($8 IS NULL OR i.tags @> ARRAY[$8])))
              AND ($9::text IS NULL OR EXISTS (SELECT 1 FROM scholar_index ix
                   WHERE ix.paper_id=r.id AND ix.document @@ plainto_tsquery('simple',$9)))
            ORDER BY r.year DESC NULLS LAST, r.title, r.id LIMIT $10 OFFSET $11
        "#,
        )
        .bind(filter.year_from)
        .bind(filter.year_to)
        .bind(filter.author_ids)
        .bind(matches!(filter.mode, Match::All))
        .bind(filter.manager)
        .bind(filter.library)
        .bind(filter.collection)
        .bind(filter.tag)
        .bind(filter.text)
        .bind(limit)
        .bind(filter.offset)
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.into_iter().map(|r| r.0).collect())
    }

    pub async fn history(&self, id: Uuid) -> Result<Vec<Value>> {
        let rows = sqlx::query_scalar(
            "SELECT to_jsonb(e) FROM scholar_events e WHERE entity_id=$1 ORDER BY id",
        )
        .bind(id)
        .fetch_all(&self.pool)
        .await?;
        Ok(rows)
    }

    /// Commit an index update and its acknowledgement together. A crash rolls
    /// both back. Multiple workers can safely process disjoint batches.
    pub async fn index_pending(&self) -> Result<u64> {
        let result = sqlx::query(
            r#"
            WITH pending AS (
                SELECT paper_id FROM scholar_jobs WHERE completed_at IS NULL
                ORDER BY requested_at LIMIT 100 FOR UPDATE SKIP LOCKED
            ), indexed AS (
                INSERT INTO scholar_index(paper_id,document)
                SELECT p.id, to_tsvector('simple',concat_ws(' ',p.title,p.journal,
                    (SELECT string_agg(value,' ') FROM scholar_paper_ids WHERE paper_id=p.id)))
                FROM scholar_papers p JOIN pending ON pending.paper_id=p.id
                ON CONFLICT(paper_id) DO UPDATE SET document=excluded.document
                RETURNING paper_id
            )
            UPDATE scholar_jobs SET completed_at=now() WHERE paper_id IN (SELECT paper_id FROM indexed)
        "#,
        )
        .execute(&self.pool)
        .await?;
        Ok(result.rows_affected())
    }

    async fn health(&self) -> Result<Value> {
        let pending: i64 =
            sqlx::query_scalar("SELECT count(*) FROM scholar_jobs WHERE completed_at IS NULL")
                .fetch_one(&self.pool)
                .await?;
        Ok(json!({"status":"ok","pending_jobs":pending}))
    }
}
