//! All routes, including health and history, require a bearer credential.
use super::{
    Affiliation, AffiliationInput, Author, AuthorInput, AuthorUpdate, BylineDecision, BylineEntry,
    Citation, CitationInput, CorrectionDecision, CorrectionRequest, Decision, Discovery,
    DiscoveryReport, Error, EvolutionFilter, FactDecision, Filter, IdentifierInput, Link, Paper,
    PaperInput, PositionInput, Result, Status, Store,
};
use axum::{
    extract::{DefaultBodyLimit, Extension, Path, Query, Request, State},
    http::{header, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post, put},
    Json, Router,
};
use serde_json::json;
use std::{sync::Arc, time::Duration};
use subtle::ConstantTimeEq;
use uuid::Uuid;

impl IntoResponse for Error {
    fn into_response(self) -> Response {
        let status = match self {
            Error::Provider(_) => StatusCode::BAD_GATEWAY,
            Error::Invalid(_) => StatusCode::BAD_REQUEST,
            Error::Conflict(_) => StatusCode::CONFLICT,
            Error::MembershipConflict(revision) => {
                return (
                    StatusCode::CONFLICT,
                    Json(json!({
                        "error": self.to_string(), "membership_revision": revision
                    })),
                )
                    .into_response();
            }
            Error::NotFound => StatusCode::NOT_FOUND,
            Error::Forbidden => StatusCode::FORBIDDEN,
            Error::Database(_) | Error::Migration(_) => StatusCode::INTERNAL_SERVER_ERROR,
        };
        (status, Json(json!({"error": self.to_string()}))).into_response()
    }
}

#[derive(Clone)]
pub struct Access {
    curator: Arc<str>,
    agent: Option<Arc<str>>,
    grants: super::semantic::Grants,
    accounts: super::libraries::Accounts,
}

impl Access {
    pub fn new(curator: String, agent: Option<String>) -> Result<Self> {
        if std::iter::once(&curator)
            .chain(agent.iter())
            .any(|s| !(24..=512).contains(&s.len()) || !s.bytes().all(|c| c.is_ascii_graphic()))
            || agent.as_ref() == Some(&curator)
        {
            return Err(Error::Invalid(
                "use distinct bearer tokens of 24 to 512 printable ASCII characters without spaces"
                    .into(),
            ));
        }
        Ok(Self {
            curator: curator.into(),
            agent: agent.map(Into::into),
            grants: Default::default(),
            accounts: Default::default(),
        })
    }

    /// Provision one stable personal library per configured account.
    pub async fn with_accounts(mut self, db: &Store, config: &str) -> Result<Self> {
        self.accounts = super::libraries::provision(db, config, |token| {
            self.identify(token).is_some() || super::semantic::reserved(&self.grants, token)
        })
        .await?;
        Ok(self)
    }

    /// Enable separate, library-scoped bearer credentials for article routes.
    pub fn with_content_grants(mut self, config: &str) -> Result<Self> {
        self.grants = super::semantic::grants(config, |token| {
            self.identify(token).is_some() || self.accounts.identify(token).is_some()
        })?;
        Ok(self)
    }

    fn identify(&self, token: &[u8]) -> Option<Role> {
        if bool::from(self.curator.as_bytes().ct_eq(token)) {
            Some(Role::Curator)
        } else if self
            .agent
            .as_ref()
            .is_some_and(|v| bool::from(v.as_bytes().ct_eq(token)))
        {
            Some(Role::Agent)
        } else {
            None
        }
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Role {
    Curator,
    Agent,
}
impl Role {
    fn curator(self) -> Result<()> {
        if self == Self::Curator {
            Ok(())
        } else {
            Err(Error::Forbidden)
        }
    }
    fn actor(self) -> &'static str {
        match self {
            Self::Curator => "curator",
            Self::Agent => "agent",
        }
    }
}

async fn authenticate(State(access): State<Access>, mut request: Request, next: Next) -> Response {
    let role = request
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|value| value.as_bytes().strip_prefix(b"Bearer "))
        .and_then(|token| access.identify(token));
    let Some(role) = role else {
        return (
            StatusCode::UNAUTHORIZED,
            [(header::WWW_AUTHENTICATE, "Bearer")],
            Json(json!({"error":"valid bearer token required"})),
        )
            .into_response();
    };
    request.headers_mut().remove(header::AUTHORIZATION);
    request.extensions_mut().insert(role);
    let mut response = next.run(request).await;
    response.headers_mut().insert(
        header::CACHE_CONTROL,
        header::HeaderValue::from_static("no-store"),
    );
    response
}

async fn create_author(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Json(input): Json<AuthorInput>,
) -> Result<Json<Author>> {
    role.curator()?;
    db.create_author(input, role.actor()).await.map(Json)
}

async fn update_author(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
    Json(input): Json<AuthorUpdate>,
) -> Result<Json<Author>> {
    role.curator()?;
    db.update_author(id, input, role.actor()).await.map(Json)
}

async fn author_identity(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.author_identity(id).await.map(Json)
}

async fn preview_correction(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Json(request): Json<CorrectionRequest>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.preview_correction(request).await.map(Json)
}

async fn apply_correction(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Json(decision): Json<CorrectionDecision>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.apply_correction(decision, role.actor()).await.map(Json)
}

async fn correction(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.correction(id).await.map(Json)
}

async fn import(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Json(input): Json<PaperInput>,
) -> Result<Json<Paper>> {
    role.curator()?;
    db.import(input, role.actor()).await.map(Json)
}

async fn resolve_doi(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Json(input): Json<PaperInput>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    super::ingest::resolve_doi(&db, input).await.map(Json)
}

async fn add_affiliation(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(input): Json<AffiliationInput>,
) -> Result<Json<Affiliation>> {
    role.curator()?;
    db.add_affiliation(author, input, role.actor())
        .await
        .map(Json)
}

async fn add_position(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(input): Json<PositionInput>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.add_position(author, input, role.actor()).await.map(Json)
}

async fn decide_position(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
    Json(decision): Json<FactDecision>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.decide_position(id, decision, role.actor())
        .await
        .map(Json)
}

async fn add_identifier(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(input): Json<IdentifierInput>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.add_identifier(author, input, role.actor())
        .await
        .map(Json)
}

async fn decide_identifier(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path((scheme, value)): Path<(super::IdentifierScheme, String)>,
    Json(decision): Json<FactDecision>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.decide_identifier(scheme, &value, decision, role.actor())
        .await
        .map(Json)
}

async fn accept_profile_facts(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(input): Json<super::FactsAccepted>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.accept_profile_facts(author, input, role.actor())
        .await
        .map(Json)
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Acknowledged {
    evidence: String,
}
async fn acknowledge_section(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path((author, section)): Path<(Uuid, String)>,
    Json(input): Json<Acknowledged>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.acknowledge_section(author, &section, input.evidence, role.actor())
        .await
        .map(Json)
}

async fn profile_evidence(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.profile_evidence(author).await.map(Json)
}

async fn start_profile_run(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(options): Json<super::ProfileRunOptions>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.start_profile_run(author, options).await.map(Json)
}
async fn profile_queue(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.profile_queue().await.map(Json)
}
async fn profile_run(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.profile_run(id).await.map(Json)
}
/// A companion holding the agent credential may register sources and submit
/// what it read. The service decides what the text is allowed to support.
async fn add_profile_source(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(input): Json<super::SourceInput>,
) -> Result<Json<serde_json::Value>> {
    db.add_profile_source(author, input, role.actor())
        .await
        .map(Json)
}
async fn profile_sources(
    State(db): State<Store>,
    Path(author): Path<Uuid>,
) -> Result<Json<serde_json::Value>> {
    db.profile_sources(author).await.map(Json)
}
async fn known_works(
    State(db): State<Store>,
    Path(author): Path<Uuid>,
) -> Result<Json<serde_json::Value>> {
    db.known_works(author).await.map(Json)
}
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Generations {
    depth: Option<u8>,
}
async fn lineage(
    State(db): State<Store>,
    Path(author): Path<Uuid>,
    Query(page): Query<Generations>,
) -> Result<Json<serde_json::Value>> {
    db.lineage(author, page.depth).await.map(Json)
}
async fn set_profile_removal(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(input): Json<super::RemovalInput>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.set_profile_removal(author, input, role.actor())
        .await
        .map(Json)
}

async fn add_mentorship(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(mentee): Path<Uuid>,
    Json(input): Json<super::MentorshipInput>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.add_mentorship(mentee, input, role.actor())
        .await
        .map(Json)
}
async fn decide_mentorship(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
    Json(decision): Json<super::FactDecision>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.decide_mentorship(id, decision, role.actor())
        .await
        .map(Json)
}
async fn mark_corpus_gap(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path((author, paper)): Path<(Uuid, Uuid)>,
    Json(input): Json<super::GapInput>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.mark_corpus_gap(author, paper, input, role.actor())
        .await
        .map(Json)
}
async fn import_known_work(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path((author, work)): Path<(Uuid, Uuid)>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.import_known_work(author, work, role.actor())
        .await
        .map(Json)
}
async fn submit_profile_snapshot(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(source): Path<Uuid>,
    Json(input): Json<super::SnapshotInput>,
) -> Result<Json<serde_json::Value>> {
    db.submit_profile_snapshot(source, input, role.actor())
        .await
        .map(Json)
}
async fn decide_profile_source(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(source): Path<Uuid>,
    Json(decision): Json<super::SourceDecision>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.decide_profile_source(source, decision, role.actor())
        .await
        .map(Json)
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields, rename_all = "snake_case")]
enum RunAction {
    Step(i32),
    Cancel,
}
async fn change_profile_run(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
    Json(action): Json<RunAction>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    match action {
        RunAction::Step(step) => db
            .advance_profile_run(id, step, role.actor())
            .await
            .map(Json),
        RunAction::Cancel => db.cancel_profile_run(id).await.map(Json),
    }
}

async fn add_citation(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(paper): Path<Uuid>,
    Json(input): Json<CitationInput>,
) -> Result<Json<Citation>> {
    role.curator()?;
    db.add_citation(paper, input, role.actor()).await.map(Json)
}

async fn start_scan(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(options): Json<super::ScanOptions>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.start_scan(author, options).await.map(Json)
}
async fn scan(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    db.scan(id).await.map(Json)
}
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields, rename_all = "snake_case")]
enum ScanAction {
    Step(usize),
    Cancel,
}
async fn change_scan(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(id): Path<Uuid>,
    Json(action): Json<ScanAction>,
) -> Result<Json<serde_json::Value>> {
    role.curator()?;
    match action {
        ScanAction::Step(step) => db.advance_scan(id, step).await.map(Json),
        ScanAction::Cancel => db.cancel_scan(id).await.map(Json),
    }
}
async fn discover(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(author): Path<Uuid>,
    Json(request): Json<Discovery>,
) -> Result<Json<DiscoveryReport>> {
    role.curator()?;
    db.discover(author, request).await.map(Json)
}

async fn link_byline(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path(entry): Path<Uuid>,
    Json(decision): Json<BylineDecision>,
) -> Result<Json<BylineEntry>> {
    role.curator()?;
    db.link_byline(entry, decision, role.actor())
        .await
        .map(Json)
}

async fn decide(
    State(db): State<Store>,
    Extension(role): Extension<Role>,
    Path((paper, author)): Path<(Uuid, Uuid)>,
    Json(decision): Json<Decision>,
) -> Result<Json<Link>> {
    if decision.status != Status::Suggested {
        role.curator()?;
    }
    db.decide(paper, author, decision, role.actor())
        .await
        .map(Json)
}

pub fn router(db: Store, access: Access) -> Router {
    let content = super::semantic::router(db.clone(), access.grants.clone());
    let accounts = access.accounts.clone();
    let personal = super::libraries::router(db.clone());
    let trusted = Router::new()
        .route(
            "/v1/catalogue/articles",
            post(
                |State(db): State<Store>,
                 Extension(role): Extension<Role>,
                 Json(input): Json<super::ArticleInput>| async move {
                    role.curator()?;
                    db.curate_article(input, role.actor()).await.map(Json)
                },
            ),
        )
        .route("/v1/catalogue/lookup", post(super::libraries::lookup))
        .route("/v1/catalogue/query", post(super::libraries::browse))
        .route(
            "/v1/health",
            get(|State(db): State<Store>| async move { db.health().await.map(Json) }),
        )
        .route(
            "/v1/inventory",
            get(|State(db): State<Store>| async move { db.inventory().await.map(Json) }),
        )
        .route(
            "/v1/authors",
            post(create_author)
                .get(|State(db): State<Store>| async move { db.authors().await.map(Json) }),
        )
        .route("/v1/authors/{id}", put(update_author))
        .route("/v1/authors/{id}/identity", get(author_identity))
        .route("/v1/identity-corrections/preview", post(preview_correction))
        .route("/v1/identity-corrections", post(apply_correction))
        .route("/v1/identity-corrections/{id}", get(correction))
        .route("/v1/authors/{id}/discover", post(discover))
        .route("/v1/authors/{id}/scans", post(start_scan))
        .route("/v1/discovery-runs/{id}", get(scan).post(change_scan))
        .route(
            "/v1/authors/{id}/suggestions",
            get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.suggestions(id).await.map(Json)
            }),
        )
        .route(
            "/v1/authors/{id}/trajectory",
            get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.trajectory(id).await.map(Json)
            }),
        )
        .route(
            "/v1/authors/{id}/evolution",
            get(
                |State(db): State<Store>,
                 Path(id): Path<Uuid>,
                 Query(filter): Query<EvolutionFilter>| async move {
                    db.evolution(id, filter).await.map(Json)
                },
            ),
        )
        .route(
            "/v1/authors/{id}/affiliations",
            post(add_affiliation).get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.affiliations(id).await.map(Json)
            }),
        )
        .route(
            "/v1/authors/{id}/profile",
            get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.profile(id).await.map(Json)
            }),
        )
        .route("/v1/authors/{id}/positions", post(add_position))
        .route("/v1/positions/{id}", put(decide_position))
        .route("/v1/authors/{id}/identifiers", post(add_identifier))
        .route("/v1/identifiers/{scheme}/{value}", put(decide_identifier))
        .route("/v1/authors/{id}/profile-facts", post(accept_profile_facts))
        .route(
            "/v1/authors/{id}/profile-sections/{section}",
            put(acknowledge_section),
        )
        .route("/v1/authors/{id}/profile-evidence", get(profile_evidence))
        .route("/v1/authors/{id}/profile-runs", post(start_profile_run))
        .route("/v1/profile-runs", get(profile_queue))
        .route(
            "/v1/authors/{id}/profile-sources",
            get(profile_sources).post(add_profile_source),
        )
        .route("/v1/profile-sources/{id}", put(decide_profile_source))
        .route("/v1/authors/{id}/known-works", get(known_works))
        .route("/v1/authors/{id}/lineage", get(lineage))
        .route("/v1/authors/{id}/mentors", post(add_mentorship))
        .route("/v1/authors/{id}/profile-removal", put(set_profile_removal))
        .route("/v1/mentorships/{id}", put(decide_mentorship))
        .route("/v1/authors/{id}/corpus-gaps/{paper}", put(mark_corpus_gap))
        .route(
            "/v1/authors/{id}/known-works/{work}/import",
            post(import_known_work),
        )
        .route(
            "/v1/profile-sources/{id}/snapshots",
            // Escaped page text needs more room than other requests.
            post(submit_profile_snapshot).layer(DefaultBodyLimit::max(3 * 1024 * 1024)),
        )
        .route(
            "/v1/profile-runs/{id}",
            get(profile_run).post(change_profile_run),
        )
        .route("/v1/papers", post(import))
        .route("/v1/papers/resolve-doi", post(resolve_doi))
        .route(
            "/v1/papers/{id}/citations",
            post(add_citation).get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.citations(id).await.map(Json)
            }),
        )
        .route(
            "/v1/papers/{id}",
            get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.paper(id).await.map(Json)
            }),
        )
        .route(
            "/v1/papers/query",
            post(
                |State(db): State<Store>, Json(filter): Json<Filter>| async move {
                    db.papers(filter).await.map(Json)
                },
            ),
        )
        .route("/v1/papers/{paper}/authors/{author}", put(decide))
        .route(
            "/v1/papers/{id}/bylines",
            get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.bylines(id).await.map(Json)
            }),
        )
        .route("/v1/bylines/{id}", put(link_byline))
        .route(
            "/v1/bylines/{id}/candidates",
            get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.byline_candidates(id).await.map(Json)
            }),
        )
        .route(
            "/v1/events/{id}",
            get(|State(db): State<Store>, Path(id): Path<Uuid>| async move {
                db.history(id).await.map(Json)
            }),
        )
        .layer(DefaultBodyLimit::max(1024 * 1024))
        .layer(middleware::from_fn_with_state(access, authenticate))
        .with_state(db)
        .merge(content);
    super::libraries::dispatch(accounts, personal, trusted)
}

/// Run the authenticated API and a crash-safe metadata indexing worker.
pub async fn serve(
    listener: tokio::net::TcpListener,
    db: Store,
    access: Access,
) -> std::io::Result<()> {
    let app = router(db.clone(), access);
    let worker = async {
        loop {
            match db.index_pending().await {
                Ok(100) => continue,
                Ok(_) => tokio::time::sleep(Duration::from_secs(1)).await,
                Err(_) => {
                    eprintln!("Scholar index update failed, retrying in 10 seconds");
                    tokio::time::sleep(Duration::from_secs(10)).await;
                }
            }
        }
    };
    let server = axum::serve(listener, app).with_graceful_shutdown(async {
        let _ = tokio::signal::ctrl_c().await;
    });
    tokio::select! {
        result = std::future::IntoFuture::into_future(server) => result,
        _ = worker => unreachable!(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn credentials_must_be_distinct() {
        assert!(Access::new("short".into(), None).is_err());
        let token = "a".repeat(32);
        assert!(Access::new(token.clone(), Some(token)).is_err());
        let access = Access::new("a".repeat(32), Some("b".repeat(32))).unwrap();
        assert!(access.identify(&[b'a'; 32]) == Some(Role::Curator));
        assert!(access.identify(&[b'b'; 32]) == Some(Role::Agent));
        assert!(access.identify(b"wrong").is_none());
    }
}
