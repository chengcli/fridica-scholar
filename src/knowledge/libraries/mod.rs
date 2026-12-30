//! Independent users never enter the curator router, even for unknown paths.
//! A principal is derived exclusively from server configuration.
use super::{catalogue, ingest, Error, Filter, Match, PaperInput, Result, Store};
use axum::{
    extract::{DefaultBodyLimit, Extension, Path, Request, State},
    http::{header, HeaderValue, StatusCode},
    routing::{delete, get, post},
    Json, Router,
};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::Row;
use std::{collections::HashSet, sync::Arc};
use subtle::ConstantTimeEq;
use tower::ServiceExt;
use uuid::Uuid;

mod items;
mod sync;

type Tx = sqlx::Transaction<'static, sqlx::Postgres>;

#[derive(Debug, Clone, Copy)]
pub(super) struct Principal {
    account: Uuid,
    pub(super) library: Uuid,
    pub(super) write: bool,
}

impl Principal {
    fn writable(self) -> Result<()> {
        if self.write {
            Ok(())
        } else {
            Err(Error::Forbidden)
        }
    }

    pub(super) async fn begin(self, db: &Store) -> Result<Tx> {
        let mut tx = db.pool.begin().await?;
        sqlx::query(
            "SELECT set_config('scholar.library_id',$1,true),
                             set_config('scholar.scope','catalogue',true)",
        )
        .bind(self.library.to_string())
        .execute(&mut *tx)
        .await?;
        Ok(tx)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Account {
    id: Uuid,
    token: String,
    agent_token: Option<String>,
}

#[derive(Default, Clone)]
pub(super) struct Accounts(Arc<[([u8; 32], Principal)]>);

impl Accounts {
    pub(super) fn identify(&self, token: &[u8]) -> Option<Principal> {
        let hash = Sha256::digest(token);
        self.0
            .iter()
            .find(|(key, _)| bool::from(key.ct_eq(&hash)))
            .map(|(_, p)| *p)
    }
}

pub(super) async fn provision(
    db: &Store,
    config: &str,
    reserved: impl Fn(&[u8]) -> bool,
) -> Result<Accounts> {
    let mut entries: Vec<Account> = serde_json::from_str(config)
        .map_err(|_| Error::Invalid("invalid SCHOLAR_ACCOUNTS configuration".into()))?;
    entries.sort_by_key(|a| a.id);
    let mut ids = HashSet::new();
    let mut credentials = Vec::new();
    let mut tx = db.pool.begin().await?;
    for account in entries {
        if account.id.is_nil() || !ids.insert(account.id) {
            return Err(Error::Invalid(
                "expected distinct nonzero account UUIDs".into(),
            ));
        }
        sqlx::query("INSERT INTO scholar_accounts(id) VALUES ($1) ON CONFLICT DO NOTHING")
            .bind(account.id)
            .execute(&mut *tx)
            .await?;
        sqlx::query("INSERT INTO scholar_libraries(account_id) VALUES ($1) ON CONFLICT DO NOTHING")
            .bind(account.id)
            .execute(&mut *tx)
            .await?;
        let library = sqlx::query_scalar("SELECT id FROM scholar_libraries WHERE account_id=$1")
            .bind(account.id)
            .fetch_one(&mut *tx)
            .await?;
        for (write, token) in [(true, Some(account.token)), (false, account.agent_token)] {
            let Some(token) = token else { continue };
            let hash: [u8; 32] = Sha256::digest(token.as_bytes()).into();
            if !(24..=512).contains(&token.len())
                || !token.bytes().all(|c| c.is_ascii_graphic())
                || reserved(token.as_bytes())
                || credentials.iter().any(|(id, _)| *id == hash)
            {
                return Err(Error::Invalid(
                    "account credentials must be distinct, strong bearer tokens".into(),
                ));
            }
            credentials.push((
                hash,
                Principal {
                    account: account.id,
                    library,
                    write,
                },
            ));
        }
    }
    tx.commit().await?;
    Ok(Accounts(credentials.into()))
}

pub(super) fn dispatch(accounts: Accounts, personal: Router, trusted: Router) -> Router {
    if accounts.0.is_empty() {
        return trusted;
    }
    Router::new().fallback(move |mut req: Request| {
        let identity = req
            .headers()
            .get(header::AUTHORIZATION)
            .and_then(|v| v.as_bytes().strip_prefix(b"Bearer "))
            .and_then(|v| accounts.identify(v));
        let service = if let Some(principal) = identity {
            req.headers_mut().remove(header::AUTHORIZATION);
            req.extensions_mut().insert(principal);
            personal.clone()
        } else {
            trusted.clone()
        };
        async move {
            let mut response = service.oneshot(req).await.expect("infallible API router");
            response
                .headers_mut()
                .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
            response
        }
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Lookup {
    doi: String,
}

pub(super) async fn lookup(
    State(db): State<Store>,
    Json(input): Json<Lookup>,
) -> Result<Json<Value>> {
    db.catalogue_article(&input.doi).await.map(Json)
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Browse {
    text: Option<String>,
    issn: Option<String>,
    orcid: Option<String>,
    limit: Option<i64>,
    offset: i64,
}

pub(super) async fn browse(
    State(db): State<Store>,
    Json(mut input): Json<Browse>,
) -> Result<Json<Vec<Value>>> {
    let limit = input.limit.unwrap_or(50);
    if !(1..=100).contains(&limit) || input.offset < 0 {
        return Err(Error::Invalid(
            "expected limit 1..100 and nonnegative offset".into(),
        ));
    }
    if let Some(text) = &mut input.text {
        ingest::clean(text, 4096, "text")?;
    }
    let issn = input.issn.as_deref().map(catalogue::issn).transpose()?;
    let orcid = input
        .orcid
        .as_deref()
        .map(super::authors::orcid)
        .transpose()?;
    let rows=sqlx::query_scalar(
        "SELECT to_jsonb(c) FROM scholar_catalogue c
          WHERE ($1::text IS NULL OR to_tsvector('simple',concat_ws(' ',c.title,c.journal->>'title',c.doi))
                 @@ plainto_tsquery('simple',$1))
            AND ($2::text IS NULL OR c.journal->'issns' ? $2)
            AND ($3::text IS NULL OR EXISTS(SELECT FROM jsonb_array_elements(c.authors) a
                 WHERE a->>'orcid'=$3))
          ORDER BY c.year DESC NULLS LAST,c.title,c.id LIMIT $4 OFFSET $5")
        .bind(input.text).bind(issn).bind(orcid).bind(limit).bind(input.offset)
        .fetch_all(&db.pool).await?;
    Ok(Json(rows))
}

async fn health(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
) -> Result<Json<Value>> {
    // Metadata is immediately searchable. Report only live reservations
    // visible to this library, with no private queue-wide totals.
    let mut tx = p.begin(&db).await?;
    let pending: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM scholar_parse_slots s
        JOIN scholar_library_scopes l ON (l.article_id,l.reuse_scope)=(s.article_id,s.reuse_scope)
        WHERE l.library_id=$1 AND s.expires_at>clock_timestamp()",
    )
    .bind(p.library)
    .fetch_one(&mut *tx)
    .await?;
    Ok(Json(
        json!({"status":"ok","pending_jobs":pending,"library_id":p.library}),
    ))
}

pub(super) fn router(db: Store) -> Router {
    Router::new()
        .route("/v1/health", get(health))
        .route("/v1/catalogue/query", post(browse))
        .route(
            "/v1/library/me",
            get(|Extension(p): Extension<Principal>| async move {
                Json(json!({"account_id":p.account,"library_id":p.library,"write":p.write}))
            }),
        )
        .route("/v1/catalogue/lookup", post(lookup))
        .route("/v1/papers", post(sync::save))
        .route("/v1/papers/resolve-doi", post(sync::resolve_doi))
        .route("/v1/papers/query", post(items::query))
        .route(
            "/v1/papers/{id}",
            get(items::get_item)
                .patch(items::update)
                .delete(items::remove),
        )
        .route("/v1/library/sources/{id}", delete(items::detach))
        .route("/v1/inventory", get(items::inventory))
        .route("/v1/authors", get(items::authors))
        .route("/v1/authors/{id}/profile", get(items::profile))
        .route("/v1/papers/{id}/bylines", get(items::bylines))
        .route("/v1/papers/{id}/citations", get(items::citations))
        .route("/v1/events/{id}", get(items::history))
        .merge(super::semantic::library_router())
        .method_not_allowed_fallback(|| async { StatusCode::FORBIDDEN })
        .fallback(|| async { StatusCode::FORBIDDEN })
        .layer(DefaultBodyLimit::max(1024 * 1024))
        .with_state(db)
}
