use super::super::{crossref, doi_agent, ExternalItem};
use super::*;

fn invalid(message: &str) -> Error {
    Error::Invalid(message.into())
}

// Compare remote revisions only against this connector's snapshot.
fn reconcile(
    e: &ExternalItem,
    version: i64,
    revision: i64,
    previous: &Value,
    next: &mut Value,
) -> Result<bool> {
    if e.version < version || e.expected_revision.is_some_and(|r| r != revision) {
        return Err(Error::Conflict(
            "source changed, refresh before retrying".into(),
        ));
    }
    let mut old = previous.clone();
    for key in [
        "doi",
        "topics",
        "contributors",
        "arxiv_id",
        "openalex_id",
        "issns",
        "journal",
        "year",
        "bibcode",
    ] {
        if next[key].is_null() {
            if !old[key].is_null() {
                next[key] = old[key].clone();
            }
        } else if old[key].is_null() {
            old[key] = next[key].clone();
        }
    }
    if *previous == *next {
        return Ok(false);
    }
    if old != *next {
        for field in ["collections", "tags"] {
            old["external"][field] = next["external"][field].clone();
        }
        if old == *next {
            if e.expected_revision.is_none() {
                return Err(Error::MembershipConflict(revision));
            }
        } else {
            ingest::require_newer(version, previous, e.version, next)?;
        }
    }
    Ok(true)
}

// A manager can supply a missing DOI after a different connection already
// saved the same edition. Preserve both sets of private labels and notes.
// No article-to-article merge can enter this path.
async fn attach_pending(tx: &mut Tx, p: Principal, source: Uuid, target: Uuid) -> Result<()> {
    let updated=sqlx::query(
        "UPDATE scholar_library_items t SET
          notes=CASE WHEN s.notes='' OR s.notes=t.notes THEN t.notes
                     WHEN t.notes='' THEN s.notes ELSE concat_ws(chr(10)||chr(10),t.notes,s.notes) END,
          tags=ARRAY(SELECT DISTINCT v FROM unnest(t.tags||s.tags) v ORDER BY v),
          collections=ARRAY(SELECT DISTINCT v FROM unnest(t.collections||s.collections) v ORDER BY v)
         FROM scholar_library_items s WHERE s.library_id=$1 AND s.article_id IS NULL
          AND s.id=$2 AND t.id=$3 AND t.library_id=s.library_id AND t.article_id IS NOT NULL")
        .bind(p.library).bind(source).bind(target).execute(&mut **tx).await?;
    if updated.rows_affected() != 1 {
        return Err(Error::Conflict(
            "source already points to another article".into(),
        ));
    }
    sqlx::query("UPDATE scholar_sources SET item_id=$3 WHERE library_id=$1 AND item_id=$2")
        .bind(p.library)
        .bind(source)
        .bind(target)
        .execute(&mut **tx)
        .await?;
    sqlx::query(
        "UPDATE scholar_library_items SET removed_at=now(),revision=revision+1
        WHERE library_id=$1 AND id=$2",
    )
    .bind(p.library)
    .bind(source)
    .execute(&mut **tx)
    .await?;
    items::event(tx, p, target, "pending.attached").await
}

pub(super) async fn save(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Json(mut data): Json<Value>,
) -> Result<Json<Value>> {
    p.writable()?;
    let obj = data
        .as_object_mut()
        .ok_or_else(|| invalid("expected a paper object"))?;
    let restore = match obj.remove("restore") {
        Some(Value::Bool(v)) => v,
        None => false,
        _ => return Err(invalid("invalid restore flag")),
    };
    let mut issns: Option<Vec<String>> = obj
        .remove("issns")
        .map(serde_json::from_value)
        .transpose()
        .map_err(|_| invalid("invalid ISSN list"))?;
    if let Some(ids) = issns.as_mut() {
        if ids.len() > 32 {
            return Err(invalid("too many ISSNs"));
        }
        for id in ids {
            ingest::clean(id, 64, "ISSN claim")?;
        }
    }
    if !obj.contains_key("title") && obj.get("doi").is_some_and(Value::is_string) {
        obj.insert("title".into(), obj["doi"].clone());
    }
    let membership = ["tags", "collections"].map(|k| (k, data["external"].get(k).is_some()));
    let mut input: PaperInput =
        serde_json::from_value(data).map_err(|_| invalid("invalid paper fields"))?;
    ingest::normalize(&mut input)?;
    if input.doi.is_none() && input.external.is_none() {
        return Err(invalid(
            "supply a DOI or a stable source key for an unresolved citation",
        ));
    }
    let mut snapshot = json!(input);
    if let Some(ids) = issns {
        snapshot["issns"] = json!(ids);
    }
    let mut tx = p.begin(&db).await?;
    items::lock(&mut tx, p).await?;
    let mut current = None;
    let mut changed = true;
    if let Some(ref e) = input.external {
        let source = sqlx::query(
            "SELECT s.item_id,s.version,s.revision,s.snapshot,
             s.detached_at IS NOT NULL AS detached,i.removed_at IS NOT NULL AS removed,
             a.doi FROM scholar_sources s JOIN scholar_library_items i
             ON (i.library_id,i.id)=(s.library_id,s.item_id)
             LEFT JOIN scholar_articles a ON a.id=i.article_id
             WHERE s.library_id=$1 AND s.manager=$2 AND s.library=$3 AND s.key=$4",
        )
        .bind(p.library)
        .bind(&e.manager)
        .bind(&e.library)
        .bind(&e.key)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some(row) = source {
            let inactive = row.get::<bool, _>("detached") || row.get::<bool, _>("removed");
            if !restore && inactive {
                return Err(Error::Conflict(
                    "removed source, explicitly restore to add it again".into(),
                ));
            }
            current = Some(row.get::<Uuid, _>("item_id"));
            let old: Value = row.get("snapshot");
            for (field, supplied) in membership {
                if !supplied {
                    snapshot["external"][field] = old["external"][field].clone();
                }
            }
            if let Some(known) = row.get::<Option<String>, _>("doi") {
                if input.doi.as_ref().is_some_and(|d| d != &known) {
                    return Err(Error::Conflict(
                        "source already points to a different DOI".into(),
                    ));
                }
                input.doi = Some(known);
            }
            changed = reconcile(
                e,
                row.get("version"),
                row.get("revision"),
                &old,
                &mut snapshot,
            )? || inactive;
        } else if e.expected_revision.is_some() {
            return Err(Error::Conflict("unknown source revision".into()));
        }
    }
    let article = if let Some(doi) = input.doi.as_deref() {
        Some(catalogue::resolve(&mut tx, doi).await?)
    } else {
        None
    };
    let known: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM scholar_library_items
        WHERE library_id=$1 AND article_id=$2",
    )
    .bind(p.library)
    .bind(article)
    .fetch_optional(&mut *tx)
    .await?;
    if let (Some(target), Some(source)) = (known, current) {
        if target != source {
            attach_pending(&mut tx, p, source, target).await?;
            current = None;
            changed = true;
        }
    }
    let mut metadata = snapshot.clone();
    metadata.as_object_mut().unwrap().remove("external");
    let id = if let Some(id) = known.or(current) {
        let removed: bool = sqlx::query_scalar(
            "SELECT removed_at IS NOT NULL FROM scholar_library_items
             WHERE library_id=$1 AND id=$2",
        )
        .bind(p.library)
        .bind(id)
        .fetch_one(&mut *tx)
        .await?;
        if removed && !restore {
            return Err(Error::Conflict(
                "removed entry, explicitly restore to add it again".into(),
            ));
        }
        if !changed || (input.external.is_none() && !removed) {
            return items::record(&mut tx, id).await.map(Json);
        }
        sqlx::query(
            "UPDATE scholar_library_items SET removed_at=NULL,article_id=coalesce(article_id,$3),
            revision=revision+1, metadata=CASE WHEN $5 THEN metadata || jsonb_strip_nulls($4)
                 ELSE jsonb_strip_nulls($4) || metadata END
            WHERE library_id=$1 AND id=$2",
        )
        .bind(p.library)
        .bind(id)
        .bind(article)
        .bind(&metadata)
        .bind(current.is_some())
        .execute(&mut *tx)
        .await?;
        id
    } else {
        sqlx::query_scalar(
            "INSERT INTO scholar_library_items(library_id,article_id,metadata)
           VALUES($1,$2,jsonb_strip_nulls($3)) RETURNING id",
        )
        .bind(p.library)
        .bind(article)
        .bind(&metadata)
        .fetch_one(&mut *tx)
        .await?
    };
    if let Some(e) = input.external {
        sqlx::query(
            "INSERT INTO scholar_connections(library_id,manager,library)
             VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
        )
        .bind(p.library)
        .bind(&e.manager)
        .bind(&e.library)
        .execute(&mut *tx)
        .await?;
        sqlx::query("INSERT INTO scholar_sources AS s(library_id,item_id,connection_id,manager,library,key,version,snapshot)
            SELECT $1,$2,c.id,$3,$4,$5,$6,$7 FROM scholar_connections c
            WHERE c.library_id=$1 AND c.manager=$3 AND c.library=$4
            ON CONFLICT(connection_id,key) DO UPDATE SET version=excluded.version,
                snapshot=excluded.snapshot,revision=s.revision+1,detached_at=NULL")
            .bind(p.library).bind(id).bind(&e.manager).bind(&e.library).bind(&e.key)
            .bind(e.version).bind(snapshot).execute(&mut *tx).await?;
    }
    items::event(&mut tx, p, id, if restore { "restored" } else { "saved" }).await?;
    let item = items::record(&mut tx, id).await?;
    tx.commit().await?;
    Ok(Json(item))
}

pub(super) async fn resolve_doi(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Json(mut input): Json<PaperInput>,
) -> Result<Json<Value>> {
    p.writable()?;
    ingest::normalize(&mut input)?;
    let e = input
        .external
        .as_ref()
        .ok_or_else(|| invalid("a source item is required"))?;
    let mut tx = p.begin(&db).await?;
    let saved=sqlx::query("SELECT s.item_id,a.doi,s.snapshot-'issns' AS snapshot
        FROM scholar_sources s JOIN scholar_library_items i ON (i.library_id,i.id)=(s.library_id,s.item_id)
        LEFT JOIN scholar_articles a ON a.id=i.article_id
        WHERE s.library_id=$1 AND s.manager=$2 AND s.library=$3 AND s.key=$4
        AND s.detached_at IS NULL AND i.removed_at IS NULL")
        .bind(p.library).bind(&e.manager).bind(&e.library).bind(&e.key).fetch_optional(&mut *tx).await?;
    tx.commit().await?;
    let mut id = None;
    if let Some(row) = saved {
        id = Some(row.get::<Uuid, _>("item_id"));
        let old = serde_json::from_value(row.get("snapshot"))
            .map_err(|_| invalid("invalid stored citation"))?;
        input = crossref::with_hint(old, input)?;
        if let Some(doi) = row.get::<Option<String>, _>("doi") {
            return Ok(Json(json!({"paper_id":id,"doi":doi,"origin":"library"})));
        }
    }
    let doi = doi_agent::resolve(&input).await?;
    let origin = match doi.as_deref() {
        None => "unresolved",
        Some(d) if d.starts_with(ingest::ARXIV_DOI) => "datacite",
        Some(_) => "crossref",
    };
    Ok(Json(json!({"paper_id":id,"doi":doi,"origin":origin})))
}
