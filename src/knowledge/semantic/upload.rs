use super::*;
use serde::Serialize;

const CHUNK: usize = 512 * 1024;
const MAX_BYTES: i64 = 512 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Proposal {
    source: Source,
    source_sha256: String,
    receipt: Receipt,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Source {
    pub(super) manager: String,
    pub(super) library: String,
    pub(super) key: String,
    pub(super) attachment_key: String,
    pub(super) version: i64,
    pub(super) paper_id: Option<Uuid>,
    pub(super) doi: Option<String>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Receipt {
    pub(super) status: String,
    pub(super) page_count: i32,
    pub(super) manifest_sha256: String,
    pub(super) errors: Vec<String>,
}

pub(super) fn sha256(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
}

fn result(id: Uuid, paper_id: Uuid, ready: bool) -> Json<Value> {
    Json(json!({"id":id,"paper_id":paper_id,"ready":ready}))
}

pub(super) fn validate_proposal(
    source: &Source,
    source_sha256: &str,
    receipt: &Receipt,
) -> Result<()> {
    if source.version < 0
        || [&source.attachment_key, &source.key]
            .iter()
            .any(|s| s.trim().is_empty() || s.len() > 512 || s.contains('\0'))
        || receipt.status != "complete"
        || !receipt.errors.is_empty()
        || !(1..=1000).contains(&receipt.page_count)
        || !sha256(&receipt.manifest_sha256)
        || !sha256(source_sha256)
    {
        return Err(invalid(
            "expected a complete article and valid attachment binding",
        ));
    }
    Ok(())
}

pub(super) async fn reserve(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Json(input): Json<Proposal>,
) -> Result<Json<Value>> {
    grant.require(Role::Curator)?;
    let Proposal {
        source,
        source_sha256,
        receipt,
    } = input;
    if source.manager != grant.manager || source.library != grant.library {
        return Err(Error::Forbidden);
    }
    validate_proposal(&source, &source_sha256, &receipt)?;
    let mut tx = grant.begin(&db).await?;
    let (paper, doi): (Uuid, Option<String>) = sqlx::query_as(
        "SELECT i.paper_id, d.value FROM scholar_external_items i
        LEFT JOIN scholar_paper_ids d ON d.paper_id=i.paper_id AND d.scheme='doi'
        WHERE i.manager=$1 AND i.library=$2 AND i.key=$3 FOR UPDATE OF i",
    )
    .bind(&grant.manager)
    .bind(&grant.library)
    .bind(&source.key)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or(Error::NotFound)?;
    if source.paper_id.is_some_and(|id| id != paper) || (source.doi.is_some() && source.doi != doi)
    {
        return Err(conflict());
    }
    sqlx::query(
        "DELETE FROM scholar_parses WHERE scope=$1 AND status='staging'
        AND created_at<now()-interval '24 hours'",
    )
    .bind(&grant.scope)
    .execute(&mut *tx)
    .await?;
    let current = sqlx::query(
        "SELECT id, version,source_sha256,receipt FROM scholar_parses
        WHERE scope=$1 AND parent_key=$2 AND attachment_key=$3 AND status='current' FOR UPDATE",
    )
    .bind(&grant.scope)
    .bind(&source.key)
    .bind(&source.attachment_key)
    .fetch_optional(&mut *tx)
    .await?;
    let mut predecessor = None;
    if let Some(row) = current {
        let version: i64 = row.get("version");
        let same = row.get::<String, _>("source_sha256") == source_sha256;
        if version > source.version || (version == source.version && !same) {
            return Err(conflict());
        }
        let id = row.get("id");
        if same && row.get::<Value, _>("receipt") == json!(receipt) {
            sqlx::query("UPDATE scholar_parses SET version=$3 WHERE scope=$1 AND id=$2")
                .bind(&grant.scope)
                .bind(id)
                .bind(source.version)
                .execute(&mut *tx)
                .await?;
            tx.commit().await?;
            return Ok(result(id, paper, true));
        }
        predecessor = Some(id);
    }
    let pending: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM scholar_parses WHERE
        scope=$1 AND parent_key=$2 AND attachment_key=$3 AND version=$4 AND status='staging'
        AND source_sha256=$5 AND receipt=$6 AND predecessor IS NOT DISTINCT FROM $7",
    )
    .bind(&grant.scope)
    .bind(&source.key)
    .bind(&source.attachment_key)
    .bind(source.version)
    .bind(&source_sha256)
    .bind(json!(receipt))
    .bind(predecessor)
    .fetch_optional(&mut *tx)
    .await?;
    if let Some(id) = pending {
        tx.commit().await?;
        return Ok(result(id, paper, false));
    }
    let id = Uuid::new_v4();
    sqlx::query(
        "INSERT INTO scholar_parses (scope,id,manager,library,parent_key,attachment_key,
        version,paper_id,source_sha256,receipt,predecessor,status)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'staging')",
    )
    .bind(&grant.scope)
    .bind(id)
    .bind(&grant.manager)
    .bind(&grant.library)
    .bind(source.key)
    .bind(source.attachment_key)
    .bind(source.version)
    .bind(paper)
    .bind(source_sha256)
    .bind(json!(receipt))
    .bind(predecessor)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(result(id, paper, false))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Part {
    data: String,
}

pub(super) async fn part(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path((id, page, part)): Path<(Uuid, i32, i32)>,
    Json(input): Json<Part>,
) -> Result<Json<Value>> {
    grant.require(Role::Curator)?;
    let mut tx = grant.begin(&db).await?;
    store_part(&mut tx, &grant.scope, id, page, part, input).await?;
    tx.commit().await?;
    Ok(Json(json!({"accepted":true})))
}

pub(super) async fn store_part(
    tx: &mut Tx<'_>,
    scope: &str,
    id: Uuid,
    page: i32,
    part: i32,
    input: Part,
) -> Result<()> {
    let bytes = STANDARD
        .decode(input.data)
        .map_err(|_| invalid("invalid base64 part"))?;
    if !(1..=CHUNK).contains(&bytes.len()) || !(0..32).contains(&part) || page < 0 {
        return Err(invalid("invalid article part"));
    }
    let count: i32 = sqlx::query_scalar(
        "SELECT (receipt->>'page_count')::int FROM scholar_parses
        WHERE scope=$1 AND id=$2 AND status='staging' AND created_at>now()-interval '24 hours'
        FOR UPDATE",
    )
    .bind(scope)
    .bind(id)
    .fetch_optional(&mut **tx)
    .await?
    .ok_or_else(conflict)?;
    if page > count {
        return Err(invalid("unexpected page"));
    }
    let accepted = sqlx::query(
        "INSERT INTO scholar_parts AS p (scope,parse_id,page,part,data)
        VALUES ($1,$2,$3,$4,$5) ON CONFLICT (scope,parse_id,page,part)
        DO UPDATE SET data=p.data WHERE p.data=excluded.data",
    )
    .bind(scope)
    .bind(id)
    .bind(page)
    .bind(part)
    .bind(bytes)
    .execute(&mut **tx)
    .await?;
    if accepted.rows_affected() != 1 {
        return Err(conflict());
    }
    let total: i64 = sqlx::query_scalar(
        "SELECT sum(octet_length(data)) FROM scholar_parts
        WHERE scope=$1 AND parse_id=$2",
    )
    .bind(scope)
    .bind(id)
    .fetch_one(&mut **tx)
    .await?;
    if total > MAX_BYTES {
        return Err(invalid("article exceeds 512 MiB"));
    }
    Ok(())
}

pub(super) async fn artifact(tx: &mut Tx<'_>, scope: &str, id: Uuid, page: i32) -> Result<Vec<u8>> {
    let parts: Vec<(i32, Vec<u8>)> = sqlx::query_as(
        "SELECT part,data FROM scholar_parts
        WHERE scope=$1 AND parse_id=$2 AND page=$3 ORDER BY part",
    )
    .bind(scope)
    .bind(id)
    .bind(page)
    .fetch_all(&mut **tx)
    .await?;
    if parts.is_empty() {
        return Err(invalid("missing article artifact"));
    }
    let mut data = Vec::new();
    for (i, (number, chunk)) in parts.into_iter().enumerate() {
        if number as usize != i || data.len() != CHUNK * i {
            return Err(invalid("noncontiguous article parts"));
        }
        data.extend(chunk);
    }
    Ok(data)
}

pub(super) static VALIDATOR: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(1);

pub(super) async fn validate_and_project(
    tx: &mut Tx<'_>,
    scope: &str,
    id: Uuid,
    source: String,
    receipt: Value,
) -> Result<()> {
    let raw = artifact(tx, scope, id, 0).await?;
    let doc = tokio::task::spawn_blocking(move || article::manifest(&raw, &source, &receipt))
        .await
        .map_err(|_| invalid("manifest validation failed"))??;
    for page in doc["pages"].as_array().unwrap() {
        let n = page["number"].as_i64().unwrap() as i32;
        let data = artifact(tx, scope, id, n).await?;
        let geometry = json!({"raster":page["raster"],"width_pt":page["width_pt"],"height_pt":page["height_pt"]});
        tokio::task::spawn_blocking(move || article::verify_png(&data, &geometry))
            .await
            .map_err(|_| invalid("page validation failed"))??;
    }
    article::project(tx, scope, id, &doc).await?;
    Ok(())
}

pub(super) async fn finish(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path(id): Path<Uuid>,
) -> Result<Json<Value>> {
    grant.require(Role::Curator)?;
    // Bound concurrent manifest expansion and PNG decoding on the small API host.
    let _permit = VALIDATOR.acquire().await.expect("semaphore never closed");
    let mut tx = grant.begin(&db).await?;
    let row = sqlx::query(
        "SELECT p.* FROM scholar_parses p JOIN scholar_external_items i
        ON (p.manager,p.library,p.parent_key,p.paper_id)=(i.manager,i.library,i.key,i.paper_id)
        WHERE p.scope=$1 AND p.id=$2 AND (p.status='current' OR
          (p.status='staging' AND p.created_at>now()-interval '24 hours')) FOR UPDATE OF i,p",
    )
    .bind(&grant.scope)
    .bind(id)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or_else(conflict)?;
    let paper: Uuid = row.get("paper_id");
    if row.get::<String, _>("status") == "current" {
        return Ok(result(id, paper, true));
    }
    let previous: Option<Uuid> = row.get("predecessor");
    let current: Option<(Uuid, i64, String)> = sqlx::query_as(
        "SELECT id,version,source_sha256 FROM scholar_parses
        WHERE scope=$1 AND parent_key=$2 AND attachment_key=$3 AND status='current' FOR UPDATE",
    )
    .bind(&grant.scope)
    .bind(row.get::<String, _>("parent_key"))
    .bind(row.get::<String, _>("attachment_key"))
    .fetch_optional(&mut *tx)
    .await?;
    let version: i64 = row.get("version");
    let source: String = row.get("source_sha256");
    if current.as_ref().map(|v| v.0) != previous
        || current.is_some_and(|(_, v, hash)| v > version || (v == version && hash != source))
    {
        return Err(conflict());
    }
    validate_and_project(&mut tx, &grant.scope, id, source, row.get("receipt")).await?;
    // Invalidate other drafts based on this predecessor. In particular, a
    // first draft must not become eligible again after a later deletion.
    sqlx::query(
        "DELETE FROM scholar_parses WHERE scope=$1 AND parent_key=$2
        AND attachment_key=$3 AND status='staging' AND id<>$4",
    )
    .bind(&grant.scope)
    .bind(row.get::<String, _>("parent_key"))
    .bind(row.get::<String, _>("attachment_key"))
    .bind(id)
    .execute(&mut *tx)
    .await?;
    sqlx::query("UPDATE scholar_parses SET status='retired' WHERE scope=$1 AND id=$2")
        .bind(&grant.scope)
        .bind(previous)
        .execute(&mut *tx)
        .await?;
    sqlx::query("UPDATE scholar_parses SET status='current' WHERE scope=$1 AND id=$2")
        .bind(&grant.scope)
        .bind(id)
        .execute(&mut *tx)
        .await?;
    tx.commit().await?;
    Ok(result(id, paper, true))
}

pub(super) async fn status(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path(id): Path<Uuid>,
) -> Result<Json<Value>> {
    grant.reader()?;
    let mut tx = grant.begin(&db).await?;
    // jobs::finish publishes a generation only after verifying full vector coverage.
    let status = sqlx::query_scalar(
        "SELECT jsonb_build_object(
            'parse_id', p.id, 'paper_id', p.paper_id, 'doi', d.value,
            'manager', p.manager, 'library', p.library,
            'key', p.parent_key, 'attachment_key', p.attachment_key,
            'source_sha256', p.source_sha256, 'manifest_sha256', p.receipt->>'manifest_sha256',
            'embedding_eligible', d.value IS NOT NULL,
            'embedding_ready', EXISTS (
                SELECT FROM scholar_generations g
                WHERE g.scope=p.scope AND g.parse_id=p.id AND g.ready))
        FROM scholar_parses p
        LEFT JOIN scholar_paper_ids d ON d.paper_id=p.paper_id AND d.scheme='doi'
        WHERE p.scope=$1 AND p.id=$2 AND p.status='current'",
    )
    .bind(&grant.scope)
    .bind(id)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or(Error::NotFound)?;
    tx.commit().await?;
    Ok(Json(status))
}

pub(super) async fn read(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path((id, page)): Path<(Uuid, i32)>,
) -> Result<Json<Value>> {
    grant.reader()?;
    let mut tx = grant.begin(&db).await?;
    sqlx::query(
        "SELECT 1 FROM scholar_parses WHERE scope=$1 AND id=$2 AND status='current' FOR SHARE",
    )
    .bind(&grant.scope)
    .bind(id)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or(Error::NotFound)?;
    let data = artifact(&mut tx, &grant.scope, id, page).await?;
    tx.commit().await?;
    Ok(Json(json!({"data":STANDARD.encode(data)})))
}

pub(super) async fn remove(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path(id): Path<Uuid>,
) -> Result<Json<Value>> {
    grant.require(Role::Curator)?;
    let mut tx = grant.begin(&db).await?;
    let deleted = sqlx::query("DELETE FROM scholar_parses WHERE scope=$1 AND id=$2")
        .bind(&grant.scope)
        .bind(id)
        .execute(&mut *tx)
        .await?;
    if deleted.rows_affected() == 0 {
        return Err(Error::NotFound);
    }
    tx.commit().await?;
    Ok(Json(json!({"deleted":true})))
}
