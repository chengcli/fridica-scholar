//! A content credential is limited to one manager library and one role.
//! Metadata tokens, PDF bytes and model paths never enter this protocol.
use super::{Error, Result, Store};
use axum::{
    extract::{DefaultBodyLimit, Extension, Path, Request, State},
    http::{header, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{delete, get, post, put},
    Json, Router,
};
use base64::{engine::general_purpose::STANDARD, Engine};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::Row;
use std::{collections::HashSet, sync::Arc};
use subtle::ConstantTimeEq;
use uuid::Uuid;

mod article;
mod attributes;
mod corpus;
mod jobs;
mod processing;
mod search;
mod upload;
pub use article::validate_attributes;
use jobs::{profile_id, validate_vector, vector_enabled};

type Tx<'a> = sqlx::Transaction<'a, sqlx::Postgres>;
pub(super) type Grants = Arc<[Grant]>;

fn invalid(message: &str) -> Error {
    Error::Invalid(message.into())
}

fn conflict() -> Error {
    Error::Conflict("stale or incompatible article, upload or lease".into())
}

fn digest(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

#[derive(Clone, Copy, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
enum Role {
    Curator,
    Reader,
    Worker,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Credential {
    manager: String,
    library: String,
    role: Role,
    token: String,
}

#[derive(Clone)]
pub(super) struct Grant {
    manager: String,
    library: String,
    role: Role,
    scope: String,
    identity: String,
}

pub(super) fn reserved(grants: &Grants, token: &[u8]) -> bool {
    let id = digest(token);
    grants
        .iter()
        .any(|grant| bool::from(grant.identity.as_bytes().ct_eq(id.as_bytes())))
}

pub(super) fn grants(config: &str, reserved: impl Fn(&[u8]) -> bool) -> Result<Grants> {
    let entries: Vec<Credential> = serde_json::from_str(config)
        .map_err(|_| invalid("invalid SCHOLAR_CONTENT_GRANTS configuration"))?;
    let mut identities = HashSet::new();
    let mut grants = vec![];
    for Credential {
        manager,
        library,
        role,
        token,
    } in entries
    {
        let identity = digest(token.as_bytes());
        if [&manager, &library]
            .iter()
            .any(|s| s.trim().is_empty() || s.contains('\0'))
            || !(24..=512).contains(&token.len())
            || !token.bytes().all(|c| c.is_ascii_graphic())
            || reserved(token.as_bytes())
            || !identities.insert(identity.clone())
        {
            return Err(invalid(
                "content grants require a library and distinct, strong bearer tokens",
            ));
        }
        let scope = if manager == "scholar" && library == "catalogue" {
            if role != Role::Worker {
                return Err(invalid("only a worker can process catalogue content"));
            }
            "catalogue".into()
        } else {
            digest(format!("{manager}\0{library}").as_bytes())
        };
        grants.push(Grant {
            manager,
            library,
            role,
            scope,
            identity,
        });
    }
    Ok(grants.into())
}

impl Grant {
    fn require(&self, role: Role) -> Result<()> {
        if self.role == role {
            Ok(())
        } else {
            Err(Error::Forbidden)
        }
    }

    fn reader(&self) -> Result<()> {
        if self.role == Role::Worker {
            Err(Error::Forbidden)
        } else {
            Ok(())
        }
    }

    async fn begin(&self, db: &Store) -> Result<Tx<'static>> {
        let mut tx = db.pool.begin().await?;
        sqlx::query("SELECT set_config('scholar.scope', $1, true)")
            .bind(&self.scope)
            .execute(&mut *tx)
            .await?;
        if self.scope == "catalogue" {
            self.require(Role::Worker)?;
            sqlx::query("SELECT set_config('scholar.content_worker','on',true)")
                .execute(&mut *tx)
                .await?;
        }
        Ok(tx)
    }
}

async fn authorize(State(grants): State<Grants>, mut req: Request, next: Next) -> Response {
    let credential = req.headers_mut().remove(header::AUTHORIZATION);
    let grant = credential
        .as_ref()
        .and_then(|h| h.as_bytes().strip_prefix(b"Bearer "))
        .map(digest)
        .and_then(|id| {
            grants
                .iter()
                .find(|g| bool::from(g.identity.as_bytes().ct_eq(id.as_bytes())))
        });
    let Some(grant) = grant else {
        return (
            StatusCode::UNAUTHORIZED,
            [(header::WWW_AUTHENTICATE, "Bearer")],
            Json(json!({"error":"content token required"})),
        )
            .into_response();
    };
    req.extensions_mut().insert(grant.clone());
    let mut response = next.run(req).await;
    response.headers_mut().insert(
        header::CACHE_CONTROL,
        header::HeaderValue::from_static("no-store"),
    );
    response
}

pub(super) fn library_router() -> Router<Store> {
    Router::new()
        .route("/v1/library/content/plan", post(processing::plan))
        .route("/v1/library/content/items/{id}", get(processing::current))
        .route("/v1/library/content/uploads", post(processing::reserve))
        .route(
            "/v1/library/content/uploads/{id}/{page}/{part}",
            put(processing::part),
        )
        .route(
            "/v1/library/content/uploads/{id}/finish",
            post(processing::finish),
        )
        .route(
            "/v1/library/content/articles/{id}/status",
            get(processing::status),
        )
        .route(
            "/v1/library/content/articles/{id}/{page}",
            get(processing::read),
        )
        .route("/v1/library/content/search", post(search::library_search))
}

pub(super) fn router(db: Store, grants: Grants) -> Router {
    if grants.is_empty() {
        return Router::new();
    }
    Router::new()
        .route("/v1/content/uploads", post(upload::reserve))
        .route("/v1/content/uploads/{id}/{page}/{part}", put(upload::part))
        .route("/v1/content/uploads/{id}/finish", post(upload::finish))
        .route("/v1/content/articles/{id}", delete(upload::remove))
        .route("/v1/content/articles/{id}/status", get(upload::status))
        .route("/v1/content/articles/{id}/{page}", get(upload::read))
        .route("/v1/content/claim", post(jobs::claim))
        .route("/v1/content/jobs/{lease}/{page}", get(jobs::read))
        .route("/v1/content/jobs/{lease}/vectors", put(jobs::batch))
        .route("/v1/content/jobs/{lease}/finish", post(jobs::finish))
        .route("/v1/search/semantic", post(search::search))
        .route("/v1/content/authors/{id}/corpus", get(corpus::manifest))
        .route(
            "/v1/content/authors/{id}/corpus/passages",
            get(corpus::read),
        )
        .layer(DefaultBodyLimit::max(1024 * 1024))
        .layer(middleware::from_fn_with_state(grants, authorize))
        .with_state(db)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn grants_never_reuse_metadata_or_peer_tokens() {
        let token = "x".repeat(32);
        let credential =
            json!({"role":"reader","manager":"zotero","library":"groups/1","token":token});
        let config = json!([credential]).to_string();
        assert!(grants(&config, |v| v == token.as_bytes()).is_err());
        assert!(grants(&json!([credential, credential]).to_string(), |_| false).is_err());
        let grant = grants(&config, |_| false).unwrap();
        grant[0].reader().unwrap();
        assert!(grant[0].require(Role::Worker).is_err());
        assert!(grant[0].require(Role::Curator).is_err());
    }
}
