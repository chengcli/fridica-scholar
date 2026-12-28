use super::*;

pub(super) fn profile_id(profile: &Value) -> Result<String> {
    let mut canonical = profile.clone();
    canonical.sort_all_objects();
    let data = serde_json::to_vec(&canonical).map_err(|_| invalid("invalid profile"))?;
    if data.len() > 16384
        || !matches!(profile["dimensions"].as_u64(), Some(1..=16000))
        || !profile["multimodal"].is_boolean()
        || profile["model"].as_str().is_none_or(str::is_empty)
        || profile["normalization"] != "l2"
        || profile["metric"] != "cosine"
        || profile["reranker"] == true
    {
        return Err(invalid("expected a bounded L2 cosine encoder profile"));
    }
    Ok(digest(&data))
}

pub(super) fn validate_vector(profile: &Value, vector: &[f32]) -> Result<()> {
    let norm_sq = vector.iter().map(|&x| f64::from(x).powi(2)).sum::<f64>();
    if profile["dimensions"].as_u64() != Some(vector.len() as u64)
        || !norm_sq.is_finite()
        || (norm_sq - 1.).abs() > 0.001
    {
        return Err(invalid(
            "expected a finite unit vector of the profile dimension",
        ));
    }
    Ok(())
}

pub(super) async fn vector_enabled(tx: &mut Tx<'_>) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM pg_extension WHERE extname='vector')
        AND to_regtype('vector') IS NOT NULL",
    )
    .fetch_one(&mut **tx)
    .await?)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Claim {
    profile: Value,
}

pub(super) async fn claim(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Json(input): Json<Claim>,
) -> Result<Json<Value>> {
    grant.require(Role::Worker)?;
    let profile = profile_id(&input.profile)?;
    let mut tx = grant.begin(&db).await?;
    if !vector_enabled(&mut tx).await? {
        return Err(Error::Conflict(
            "enable pgvector in the Scholar database before indexing".into(),
        ));
    }
    // Ingest stores only canonical publication DOIs under scheme='doi'.
    // Check the current paper so a later DOI makes an existing parse eligible.
    // Serialize with retirement and other claims. Each new attempt replaces
    // the previous lease and discards its uncommitted generation atomically.
    let row: Option<(Uuid, String)> = sqlx::query_as(if grant.scope == "catalogue" {
        "SELECT p.id,p.receipt->>'manifest_sha256' FROM scholar_parses p
         WHERE p.scope=$1 AND p.status='current' AND EXISTS (
           SELECT FROM scholar_library_scopes i
           WHERE i.article_id=p.article_id AND i.reuse_scope::text=p.attachment_key)
         AND NOT EXISTS (
           SELECT FROM scholar_generations g WHERE g.scope=p.scope AND g.parse_id=p.id
           AND g.profile_id=$2 AND (g.ready OR g.expires_at>clock_timestamp()))
         ORDER BY p.created_at,p.id LIMIT 1 FOR UPDATE OF p SKIP LOCKED"
    } else {
        "SELECT p.id, p.receipt->>'manifest_sha256' FROM scholar_parses p
         JOIN scholar_paper_ids d ON d.paper_id=p.paper_id AND d.scheme='doi'
         WHERE p.scope=$1 AND p.status='current' AND NOT EXISTS (
           SELECT FROM scholar_generations g WHERE g.scope=p.scope AND g.parse_id=p.id
           AND g.profile_id=$2 AND (g.ready OR g.expires_at>clock_timestamp()))
         ORDER BY p.created_at,p.id LIMIT 1 FOR UPDATE OF p SKIP LOCKED FOR SHARE OF d SKIP LOCKED"
    })
    .bind(&grant.scope)
    .bind(&profile)
    .fetch_optional(&mut *tx)
    .await?;
    let Some((id, hash)) = row else {
        return Ok(Json(Value::Null));
    };
    let lease = Uuid::new_v4();
    sqlx::query(
        "DELETE FROM scholar_generations WHERE scope=$1 AND parse_id=$2
        AND profile_id=$3 AND NOT ready AND expires_at<=clock_timestamp()",
    )
    .bind(&grant.scope)
    .bind(id)
    .bind(&profile)
    .execute(&mut *tx)
    .await?;
    let inserted = sqlx::query(
        "INSERT INTO scholar_generations
        (scope,parse_id,profile_id,profile,lease,worker,expires_at)
        VALUES ($1,$2,$3,$4,$5,$6,clock_timestamp()+interval '15 minutes') ON CONFLICT DO NOTHING",
    )
    .bind(&grant.scope)
    .bind(id)
    .bind(&profile)
    .bind(input.profile)
    .bind(lease)
    .bind(&grant.identity)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    if inserted.rows_affected() == 0 {
        return Ok(Json(Value::Null));
    }
    Ok(Json(
        json!({"lease":lease,"parse_id":id,"profile_id":profile,"manifest_sha256":hash}),
    ))
}

struct Job {
    id: Uuid,
    paper_id: Uuid,
    doi: String,
    profile_id: String,
    profile: Value,
}

async fn lock(tx: &mut Tx<'_>, grant: &Grant, lease: Uuid) -> Result<Job> {
    grant.require(Role::Worker)?;
    let row = sqlx::query(if grant.scope == "catalogue" {
        "SELECT g.parse_id,p.article_id AS paper_id,a.doi,g.profile_id,g.profile
        FROM scholar_parses p JOIN scholar_articles a ON a.id=p.article_id
        JOIN scholar_generations g ON p.scope=g.scope AND p.id=g.parse_id
        WHERE g.scope=$1 AND g.lease=$2 AND g.worker=$3 AND p.status='current'
        AND NOT g.ready AND g.expires_at>clock_timestamp() AND EXISTS (
          SELECT FROM scholar_library_scopes i
          WHERE i.article_id=p.article_id AND i.reuse_scope::text=p.attachment_key)
        FOR SHARE OF p,a FOR UPDATE OF g"
    } else {
        "SELECT g.parse_id,p.paper_id,d.value AS doi,g.profile_id,g.profile FROM scholar_parses p
        JOIN scholar_paper_ids d ON d.paper_id=p.paper_id AND d.scheme='doi'
        JOIN scholar_generations g ON p.scope=g.scope AND p.id=g.parse_id
        WHERE g.scope=$1 AND g.lease=$2 AND g.worker=$3 AND p.status='current'
        AND NOT g.ready AND g.expires_at>clock_timestamp() FOR SHARE OF p,d FOR UPDATE OF g"
    })
    .bind(&grant.scope)
    .bind(lease)
    .bind(&grant.identity)
    .fetch_optional(&mut **tx)
    .await?
    .ok_or_else(conflict)?;
    sqlx::query(
        "UPDATE scholar_generations SET expires_at=clock_timestamp()+interval '15 minutes'
        WHERE scope=$1 AND lease=$2",
    )
    .bind(&grant.scope)
    .bind(lease)
    .execute(&mut **tx)
    .await?;
    Ok(Job {
        id: row.get("parse_id"),
        paper_id: row.get("paper_id"),
        doi: row.get("doi"),
        profile_id: row.get("profile_id"),
        profile: row.get("profile"),
    })
}

pub(super) async fn read(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path((lease, page)): Path<(Uuid, i32)>,
) -> Result<Json<Value>> {
    let mut tx = grant.begin(&db).await?;
    let job = lock(&mut tx, &grant, lease).await?;
    let data = upload::artifact(&mut tx, &grant.scope, job.id, page).await?;
    tx.commit().await?;
    Ok(Json(json!({"data":STANDARD.encode(data)})))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Batch {
    vectors: Vec<Embedding>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Embedding {
    unit_id: String,
    vector: Vec<f32>,
}

pub(super) async fn batch(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path(lease): Path<Uuid>,
    Json(input): Json<Batch>,
) -> Result<Json<Value>> {
    if !(1..=128).contains(&input.vectors.len()) {
        return Err(invalid("expected 1..128 embeddings"));
    }
    let mut tx = grant.begin(&db).await?;
    let job = lock(&mut tx, &grant, lease).await?;
    for item in &input.vectors {
        validate_vector(&job.profile, &item.vector)?;
        let saved = sqlx::query(
            "INSERT INTO scholar_vectors AS v
            (scope,parse_id,profile_id,unit_id,embedding)
            SELECT scope,parse_id,$3,unit_id,$5 FROM scholar_units
            WHERE scope=$1 AND parse_id=$2 AND unit_id=$4
            ON CONFLICT (scope,parse_id,profile_id,unit_id) DO UPDATE SET embedding=v.embedding
              WHERE v.embedding=excluded.embedding",
        )
        .bind(&grant.scope)
        .bind(job.id)
        .bind(&job.profile_id)
        .bind(&item.unit_id)
        .bind(&item.vector)
        .execute(&mut *tx)
        .await?;
        if saved.rows_affected() != 1 {
            return Err(invalid("unknown unit or conflicting embedding"));
        }
    }
    tx.commit().await?;
    Ok(Json(json!({"accepted":input.vectors.len()})))
}

pub(super) async fn finish(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path(lease): Path<Uuid>,
) -> Result<Json<Value>> {
    let mut tx = grant.begin(&db).await?;
    let job = lock(&mut tx, &grant, lease).await?;
    // Unit foreign keys and a single vector per unit make count equality
    // equivalent to full coverage, including the pooled article and style.
    let (expected, actual): (i64, i64) = sqlx::query_as(
        "SELECT
        (SELECT count(*) FROM scholar_units WHERE scope=$1 AND parse_id=$2),
        (SELECT count(*) FROM scholar_vectors WHERE scope=$1 AND parse_id=$2 AND profile_id=$3)",
    )
    .bind(&grant.scope)
    .bind(job.id)
    .bind(&job.profile_id)
    .fetch_one(&mut *tx)
    .await?;
    if expected == 0 || expected != actual {
        return Err(Error::Conflict("incomplete vector coverage".into()));
    }
    sqlx::query(
        "UPDATE scholar_generations SET ready=true,lease=NULL,worker=NULL,expires_at=NULL
        WHERE scope=$1 AND lease=$2",
    )
    .bind(&grant.scope)
    .bind(lease)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(Json(json!({
        "parse_id": job.id, "paper_id": job.paper_id, "doi": job.doi,
        "profile_id": job.profile_id, "units": actual
    })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn separate_profiles_and_validate_values() {
        let mut profile = json!({"model":"example","multimodal":false,"dimensions":2,
            "metric":"cosine","normalization":"l2","revision":"one"});
        let first = profile_id(&profile).unwrap();
        profile["revision"] = json!("two");
        assert_ne!(profile_id(&profile).unwrap(), first);
        validate_vector(&profile, &[0.6, 0.8]).unwrap();
        for bad in [[1., 1.], [f32::NAN, 0.], [0., 0.]] {
            assert!(validate_vector(&profile, &bad).is_err());
        }
        profile["dimensions"] = json!(16001);
        assert!(profile_id(&profile).is_err());
    }
}
