//! A library can request an article without acquiring the uploader's keys.
//! A reservation is per edition and server-authorized reuse scope. Its
//! private receipt binds every upload attempt to the original source.
use super::*;
use crate::knowledge::{libraries::Principal, publication_doi};
use axum::extract::Query;
use upload::{Receipt, Source};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Plan {
    source: Source,
    source_sha256: Option<String>,
    profile_id: Option<String>,
    lease: Option<Uuid>,
    #[serde(default)]
    refresh: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Proposal {
    source: Source,
    source_sha256: String,
    receipt: Receipt,
    lease: Uuid,
}

struct Binding {
    item: Uuid,
    article: Uuid,
    scope: Uuid,
    source: Uuid,
    revision: i64,
    doi: String,
    can_upload: bool,
    default_profile: Option<String>,
}

impl Binding {
    async fn resolve(tx: &mut Tx<'_>, library: Uuid, source: &Source) -> Result<Self> {
        if source.version < 0
            || [
                &source.key,
                &source.attachment_key,
                &source.manager,
                &source.library,
            ]
            .iter()
            .any(|s| s.trim().is_empty() || s.len() > 512 || s.contains('\0'))
        {
            return Err(invalid("expected a source and attachment revision"));
        }
        let row = sqlx::query(
            "SELECT i.item_id, i.article_id, i.reuse_scope, i.can_upload, i.default_profile_id,
                 s.id AS source_id,s.revision,a.doi
             FROM scholar_sources s JOIN scholar_library_scopes i
               ON (i.library_id,i.item_id)=(s.library_id,s.item_id)
             JOIN scholar_articles a ON a.id=i.article_id
             WHERE s.library_id=$1 AND s.manager=$2 AND s.library=$3 AND s.key=$4
               AND s.detached_at IS NULL FOR SHARE OF s",
        )
        .bind(library)
        .bind(&source.manager)
        .bind(&source.library)
        .bind(&source.key)
        .fetch_optional(&mut **tx)
        .await?
        .ok_or(Error::NotFound)?;
        let binding = Self {
            item: row.get("item_id"),
            article: row.get("article_id"),
            scope: row.get("reuse_scope"),
            source: row.get("source_id"),
            revision: row.get("revision"),
            doi: row.get("doi"),
            can_upload: row.get("can_upload"),
            default_profile: row.get("default_profile_id"),
        };
        if source.paper_id.is_some_and(|id| id != binding.item)
            || source
                .doi
                .as_ref()
                .is_some_and(|doi| publication_doi(doi).as_ref() != Some(&binding.doi))
        {
            return Err(conflict());
        }
        Ok(binding)
    }

    fn response(&self, status: &str) -> Value {
        json!({"status":status, "paper_id":self.item, "article_id":self.article, "doi":self.doi})
    }

    // A file revision and a parent metadata revision are independent.
    async fn renew(
        &self,
        tx: &mut Tx<'_>,
        lease: Uuid,
        source: &Source,
        digest: &str,
    ) -> Result<Uuid> {
        if !self.can_upload {
            return Err(Error::Forbidden);
        }
        sqlx::query_scalar(
            "UPDATE scholar_parse_slots j SET expires_at=clock_timestamp()+interval '5 minutes'
             FROM scholar_parse_receipts r
             WHERE j.parse_id=r.parse_id AND j.article_id=$1 AND j.reuse_scope=$2
               AND r.library_id=scholar_current_library() AND r.source_id=$3 AND r.source_revision=$4
               AND r.attachment_key=$5 AND r.version=$6 AND r.source_sha256=$7 AND r.lease=$8
               AND j.expires_at>clock_timestamp() RETURNING j.parse_id",
        )
        .bind(self.article)
        .bind(self.scope)
        .bind(self.source)
        .bind(self.revision)
        .bind(&source.attachment_key)
        .bind(source.version)
        .bind(digest)
        .bind(lease)
        .fetch_optional(&mut **tx)
        .await?
        .ok_or_else(conflict)
    }
}

pub(super) async fn plan(
    State(db): State<Store>,
    Extension(user): Extension<Principal>,
    Json(input): Json<Plan>,
) -> Result<Json<Value>> {
    let Plan {
        source,
        source_sha256,
        profile_id,
        lease,
        refresh,
    } = input;
    if !user.write && (source_sha256.is_some() || lease.is_some() || refresh) {
        return Err(Error::Forbidden);
    }
    if [source_sha256.as_deref(), profile_id.as_deref()]
        .into_iter()
        .flatten()
        .any(|s| !upload::sha256(s))
    {
        return Err(invalid("invalid file or profile digest"));
    }
    let mut tx = user.begin(&db).await?;
    let link = Binding::resolve(&mut tx, user.library, &source).await?;
    if let Some(lease) = lease {
        let digest = source_sha256.as_deref().ok_or_else(conflict)?;
        link.renew(&mut tx, lease, &source, digest).await?;
        tx.commit().await?;
        let mut reply = link.response("parse");
        reply["lease"] = json!(lease);
        return Ok(Json(reply));
    }

    // Serialize the check and reservation even when neither a parse nor
    // slot exists yet. Finishing an upload takes the same lock.
    lock_scope(&mut tx, link.article, link.scope).await?;
    let profile_id = profile_id.or_else(|| link.default_profile.clone());
    // Joining the default index never grants replacement rights. Test the
    // current uploader under the same lock that serializes publication.
    if refresh && link.scope == link.article {
        let borrowed: bool = sqlx::query_scalar(
            "SELECT EXISTS (SELECT FROM scholar_parses p WHERE p.scope='catalogue'
               AND p.article_id=$1 AND p.attachment_key=p.article_id::text AND p.status='current'
               AND NOT EXISTS (SELECT FROM scholar_parse_receipts r
                               WHERE r.parse_id=p.id AND r.library_id=$2))",
        )
        .bind(link.article)
        .bind(user.library)
        .fetch_one(&mut *tx)
        .await?;
        if borrowed {
            return Err(Error::Forbidden);
        }
    }
    if !refresh {
        let current: Option<(Uuid, Option<String>, Option<String>)> = sqlx::query_as(
            "SELECT p.id,(SELECT g.profile_id FROM scholar_generations g
               WHERE g.scope=p.scope AND g.parse_id=p.id AND g.ready
                 AND (coalesce($3::text,r.profile_id) IS NULL OR g.profile_id=coalesce($3,r.profile_id))
               ORDER BY g.profile_id LIMIT 1), r.profile_id
             FROM scholar_parses p LEFT JOIN scholar_parse_receipts r
               ON r.parse_id=p.id AND r.library_id=scholar_current_library()
             WHERE p.scope='catalogue' AND p.article_id=$1
               AND p.attachment_key=$2 AND p.status='current'",
        )
        .bind(link.article)
        .bind(link.scope.to_string())
        .bind(&profile_id)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some((id, profile, requested)) = current {
            let mut reply = link.response(if profile.is_some() {
                "ready"
            } else {
                "embedding"
            });
            reply["parse_id"] = json!(id);
            reply["profile_id"] = json!(profile.or(profile_id).or(requested));
            return Ok(Json(reply));
        }
    }
    let busy: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT FROM scholar_parse_slots WHERE article_id=$1
          AND reuse_scope=$2 AND expires_at>clock_timestamp())",
    )
    .bind(link.article)
    .bind(link.scope)
    .fetch_one(&mut *tx)
    .await?;
    if busy {
        return Ok(Json(link.response("wait")));
    }
    if !link.can_upload {
        return Err(Error::Forbidden);
    }
    let mut reply = link.response("parse");
    let Some(digest) = source_sha256 else {
        return Ok(Json(reply));
    };

    let stale: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT FROM scholar_parse_receipts WHERE library_id=$1
           AND source_id=$2 AND attachment_key=$3 AND lease IS NULL
           AND (version>$4 OR (version=$4 AND source_sha256<>$5)))",
    )
    .bind(user.library)
    .bind(link.source)
    .bind(&source.attachment_key)
    .bind(source.version)
    .bind(&digest)
    .fetch_one(&mut *tx)
    .await?;
    if stale {
        return Err(conflict());
    }

    // A lease may have been renewed since the busy check. Only expire a
    // locked, still-expired row; the unique slot is the final arbiter.
    sqlx::query(
        "WITH expired AS (DELETE FROM scholar_parse_slots WHERE article_id=$1
            AND reuse_scope=$2 AND expires_at<=clock_timestamp() RETURNING parse_id)
         DELETE FROM scholar_parses p USING expired e
           WHERE p.scope='catalogue' AND p.id=e.parse_id AND p.status='staging'",
    )
    .bind(link.article)
    .bind(link.scope)
    .execute(&mut *tx)
    .await?;
    let id = Uuid::new_v4();
    let allocated = sqlx::query(
        "INSERT INTO scholar_parse_slots(article_id,reuse_scope,parse_id,expires_at)
         VALUES($1,$2,$3,clock_timestamp()+interval '5 minutes') ON CONFLICT DO NOTHING",
    )
    .bind(link.article)
    .bind(link.scope)
    .bind(id)
    .execute(&mut *tx)
    .await?;
    if allocated.rows_affected() != 1 {
        return Ok(Json(link.response("wait")));
    }
    let lease = Uuid::new_v4();
    sqlx::query(
        "INSERT INTO scholar_parse_receipts(parse_id,lease,library_id,source_id,source_revision,
            attachment_key,version,source_sha256,profile_id)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
    )
    .bind(id)
    .bind(lease)
    .bind(user.library)
    .bind(link.source)
    .bind(link.revision)
    .bind(source.attachment_key)
    .bind(source.version)
    .bind(digest)
    .bind(profile_id)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    reply["lease"] = json!(lease);
    Ok(Json(reply))
}

async fn lock_scope(tx: &mut Tx<'_>, article: Uuid, scope: Uuid) -> Result<()> {
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1,0))")
        .bind(format!("parse/{article}/{scope}"))
        .execute(&mut **tx)
        .await?;
    Ok(())
}

pub(super) async fn reserve(
    State(db): State<Store>,
    Extension(user): Extension<Principal>,
    Json(input): Json<Proposal>,
) -> Result<Json<Value>> {
    if !user.write {
        return Err(Error::Forbidden);
    }
    let Proposal {
        source,
        source_sha256,
        receipt,
        lease,
    } = input;
    upload::validate_proposal(&source, &source_sha256, &receipt)?;
    let mut tx = user.begin(&db).await?;
    let link = Binding::resolve(&mut tx, user.library, &source).await?;
    let id = link.renew(&mut tx, lease, &source, &source_sha256).await?;
    let inserted = sqlx::query(
        "INSERT INTO scholar_parses AS p
         (scope,id,manager,library,parent_key,attachment_key,version,
          article_id,source_sha256,receipt,predecessor,status)
         SELECT 'catalogue',$1,'scholar','catalogue',$2::uuid::text,$3,coalesce(old.version,0)+1,
           $2,$4,$5,old.id,'staging'
         FROM (VALUES(1)) one(n) LEFT JOIN scholar_parses old ON old.scope='catalogue'
           AND old.article_id=$2 AND old.attachment_key=$3 AND old.status='current'
         ON CONFLICT (scope,id) DO UPDATE SET receipt=p.receipt
           WHERE p.status='staging' AND p.receipt=excluded.receipt
             AND p.source_sha256=excluded.source_sha256",
    )
    .bind(id)
    .bind(link.article)
    .bind(link.scope.to_string())
    .bind(source_sha256)
    .bind(json!(receipt))
    .execute(&mut *tx)
    .await?;
    if inserted.rows_affected() != 1 {
        return Err(conflict());
    }
    tx.commit().await?;
    Ok(Json(
        json!({"id":id,"paper_id":link.item,"article_id":link.article,"ready":false}),
    ))
}

// A fresh parse UUID is allocated for each lease attempt. The upload URL
// never changes owners, even when an expired reservation is taken over.
async fn active(tx: &mut Tx<'_>, id: Uuid) -> Result<Uuid> {
    sqlx::query_scalar(
        "SELECT i.item_id FROM scholar_parse_slots j
         JOIN scholar_parse_receipts r ON r.parse_id=j.parse_id
         JOIN scholar_sources s ON (s.library_id,s.id,s.revision)=(r.library_id,r.source_id,r.source_revision)
         JOIN scholar_library_scopes i ON (i.library_id,i.item_id)=(s.library_id,s.item_id)
         WHERE j.parse_id=$1 AND r.library_id=scholar_current_library() AND s.detached_at IS NULL
           AND j.article_id=i.article_id AND j.reuse_scope=i.reuse_scope AND i.can_upload
           AND r.lease IS NOT NULL AND j.expires_at>clock_timestamp() FOR UPDATE OF j FOR SHARE OF s",
    )
    .bind(id)
    .fetch_optional(&mut **tx)
    .await?
    .ok_or_else(conflict)
}

pub(super) async fn part(
    State(db): State<Store>,
    Extension(user): Extension<Principal>,
    Path((id, page, part)): Path<(Uuid, i32, i32)>,
    Json(input): Json<upload::Part>,
) -> Result<Json<Value>> {
    if !user.write {
        return Err(Error::Forbidden);
    }
    let mut tx = user.begin(&db).await?;
    active(&mut tx, id).await?;
    upload::store_part(&mut tx, "catalogue", id, page, part, input).await?;
    tx.commit().await?;
    Ok(Json(json!({"accepted":true})))
}

pub(super) async fn finish(
    State(db): State<Store>,
    Extension(user): Extension<Principal>,
    Path(id): Path<Uuid>,
) -> Result<Json<Value>> {
    if !user.write {
        return Err(Error::Forbidden);
    }
    let _permit = upload::VALIDATOR
        .acquire()
        .await
        .expect("semaphore never closed");
    let mut tx = user.begin(&db).await?;
    let row = sqlx::query(
        "SELECT p.article_id,i.item_id,i.reuse_scope,p.source_sha256,p.receipt,p.status,p.predecessor
         FROM scholar_parses p JOIN scholar_library_scopes i
           ON i.article_id=p.article_id AND i.reuse_scope::text=p.attachment_key
         JOIN scholar_parse_receipts r ON r.library_id=i.library_id AND r.parse_id=p.id
         WHERE p.scope='catalogue' AND p.id=$1 AND i.library_id=$2
           AND p.status IN ('staging','current')",
    )
    .bind(id)
    .bind(user.library)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or_else(conflict)?;
    let article: Uuid = row.get("article_id");
    let scope: Uuid = row.get("reuse_scope");
    let item: Uuid = row.get("item_id");
    let reply = Json(json!({"id":id,"paper_id":item,"article_id":article,"ready":true}));
    if row.get::<String, _>("status") == "current" {
        return Ok(reply);
    }
    lock_scope(&mut tx, article, scope).await?;
    active(&mut tx, id).await?;
    upload::validate_and_project(
        &mut tx,
        "catalogue",
        id,
        row.get("source_sha256"),
        row.get("receipt"),
    )
    .await?;
    active(&mut tx, id).await?;
    let previous: Option<Uuid> = sqlx::query_scalar(
        "UPDATE scholar_parses SET status='retired' WHERE scope='catalogue'
         AND article_id=$1 AND attachment_key=$2 AND status='current' RETURNING id",
    )
    .bind(article)
    .bind(scope.to_string())
    .fetch_optional(&mut *tx)
    .await?;
    if previous != row.get::<Option<Uuid>, _>("predecessor") {
        return Err(conflict());
    }
    let committed = sqlx::query(
        "UPDATE scholar_parses SET status='current' WHERE scope='catalogue'
          AND id=$1 AND status='staging'",
    )
    .bind(id)
    .execute(&mut *tx)
    .await?;
    if committed.rows_affected() != 1 {
        return Err(conflict());
    }
    sqlx::query("UPDATE scholar_parse_receipts SET lease=NULL WHERE library_id=$1 AND parse_id=$2")
        .bind(user.library)
        .bind(id)
        .execute(&mut *tx)
        .await?;
    sqlx::query("DELETE FROM scholar_parse_slots WHERE parse_id=$1")
        .bind(id)
        .execute(&mut *tx)
        .await?;
    tx.commit().await?;
    Ok(reply)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Profile {
    profile_id: Option<String>,
}

pub(super) async fn status(
    State(db): State<Store>,
    Extension(user): Extension<Principal>,
    Path(id): Path<Uuid>,
    Query(profile): Query<Profile>,
) -> Result<Json<Value>> {
    if profile
        .profile_id
        .as_ref()
        .is_some_and(|v| !upload::sha256(v))
    {
        return Err(invalid("invalid profile digest"));
    }
    let mut tx = user.begin(&db).await?;
    // A reused index is sufficient to mark the article ready. Only the
    // original active source revision can receive a file cleanup receipt.
    let response = sqlx::query_scalar(
        "SELECT jsonb_build_object(
           'parse_id',p.id,'paper_id',i.item_id,'article_id',i.article_id,'doi',a.doi,
           'embedding_eligible',true,'embedding_ready',g.profile_id IS NOT NULL,
           'profile_id',coalesce(g.profile_id,$3,i.default_profile_id,r.profile_id))
         || CASE WHEN s.id IS NULL THEN '{}'::jsonb ELSE jsonb_build_object(
           'manager',s.manager,'library',s.library,'key',s.key,'attachment_key',r.attachment_key,
           'version',r.version,'source_sha256',r.source_sha256,'manifest_sha256',p.receipt->>'manifest_sha256') END
         FROM scholar_library_scopes i JOIN scholar_parses p
           ON i.article_id=p.article_id AND i.reuse_scope::text=p.attachment_key
         JOIN scholar_articles a ON a.id=i.article_id
         LEFT JOIN scholar_parse_receipts r ON r.parse_id=p.id AND r.library_id=i.library_id
         LEFT JOIN scholar_sources s ON (s.id,s.library_id,s.item_id,s.revision)=
           (r.source_id,i.library_id,i.item_id,r.source_revision) AND s.detached_at IS NULL
         LEFT JOIN LATERAL (
           SELECT profile_id FROM scholar_generations WHERE scope='catalogue' AND parse_id=p.id AND ready
             AND (coalesce($3::text,i.default_profile_id,r.profile_id) IS NULL OR profile_id=coalesce($3,i.default_profile_id,r.profile_id))
           ORDER BY profile_id LIMIT 1
         ) g ON true
         WHERE i.library_id=$1 AND p.scope='catalogue' AND p.id=$2 AND p.status='current'",
    )
    .bind(user.library)
    .bind(id)
    .bind(profile.profile_id)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or(Error::NotFound)?;
    tx.commit().await?;
    Ok(Json(response))
}

// A saved DOI can have no manager binding or local attachment. Resolve its
// current document without offering a file or reserving work.
pub(super) async fn current(
    State(db): State<Store>,
    Extension(user): Extension<Principal>,
    Path(item): Path<Uuid>,
) -> Result<Json<Value>> {
    let mut tx = user.begin(&db).await?;
    let value = sqlx::query_scalar(
        "SELECT jsonb_build_object('paper_id',item_id,'article_id',article_id,'parse_id',parse_id)
         FROM scholar_library_parses
         WHERE library_id=$1 AND item_id=$2 AND profile_id IS NULL",
    )
    .bind(user.library)
    .bind(item)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or(Error::NotFound)?;
    tx.commit().await?;
    Ok(Json(value))
}

pub(super) async fn read(
    State(db): State<Store>,
    Extension(user): Extension<Principal>,
    Path((id, page)): Path<(Uuid, i32)>,
) -> Result<Json<Value>> {
    let mut tx = user.begin(&db).await?;
    sqlx::query("SELECT 1 FROM scholar_library_parses WHERE library_id=$1 AND parse_id=$2")
        .bind(user.library)
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
    let data = upload::artifact(&mut tx, "catalogue", id, page).await?;
    tx.commit().await?;
    Ok(Json(json!({"data":STANDARD.encode(data)})))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn catalogue_accepts_only_dedicated_worker_credentials() {
        for role in ["curator", "reader", "worker"] {
            let config = json!([{"manager":"scholar","library":"catalogue",
                                "role":role,"token":"a".repeat(32)}])
            .to_string();
            let grants = grants(&config, |_| false);
            assert_eq!(grants.is_ok(), role == "worker");
            if let Ok(workers) = grants {
                assert_eq!(workers[0].scope, "catalogue");
                assert!(reserved(&workers, &[b'a'; 32]));
            }
        }
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn concurrent_reservations_are_scoped_and_fenced(pool: sqlx::PgPool) -> Result<()> {
        use crate::knowledge::libraries::provision;
        let db = Store::from_pool(pool.clone());
        let config = json!([
            {"id":Uuid::new_v4(),"token":"a".repeat(32)},
            {"id":Uuid::new_v4(),"token":"b".repeat(32)},
        ]);
        let accounts = provision(&db, &config.to_string(), |_| false).await?;
        let alice = accounts.identify(&[b'a'; 32]).unwrap();
        let bob = accounts.identify(&[b'b'; 32]).unwrap();
        sqlx::raw_sql(
            "INSERT INTO scholar_articles(doi) VALUES ('10.1000/test');
             INSERT INTO scholar_library_items(library_id,article_id,metadata)
               SELECT l.id,a.id,'{}' FROM scholar_libraries l CROSS JOIN scholar_articles a;
             INSERT INTO scholar_connections(library_id,manager,library)
               SELECT id,'zotero','my' FROM scholar_libraries;
             INSERT INTO scholar_sources(library_id,item_id,connection_id,manager,library,key,version,snapshot)
               SELECT i.library_id,i.id,c.id,c.manager,c.library,'example',1,'{}'
               FROM scholar_library_items i JOIN scholar_connections c USING(library_id);
             INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope)
               SELECT library_id,article_id,'00000000-0000-0000-0000-000000000042' FROM scholar_library_items;"
        ).execute(&pool).await?;

        let reserve = |principal: Principal, lease: Option<Uuid>| {
            let source = json!({"manager":"zotero","library":"my","key":"example",
                "attachment_key":"file","version":4,"doi":"10.1000/test"});
            let request = json!({"source":source,"source_sha256":"a".repeat(64),"lease":lease});
            plan(
                State(db.clone()),
                Extension(principal),
                Json(serde_json::from_value(request).unwrap()),
            )
        };
        let (a, b) = tokio::try_join!(reserve(alice, None), reserve(bob, None))?;
        let (winner, owner, peer) = if a["status"] == "parse" {
            assert_eq!(b["status"], "wait");
            (a, alice, bob)
        } else {
            assert_eq!(a["status"], "wait");
            (b, bob, alice)
        };
        let lease = Uuid::parse_str(winner["lease"].as_str().unwrap()).unwrap();
        assert!(matches!(
            reserve(peer, Some(lease)).await,
            Err(Error::Conflict(_))
        ));
        assert_eq!(reserve(owner, Some(lease)).await?["status"], "parse");
        sqlx::query("UPDATE scholar_parse_slots SET expires_at=now()-interval '1 minute'")
            .execute(&pool)
            .await?;
        let new = reserve(peer, None).await?;
        assert_eq!(new["status"], "parse");
        assert_ne!(winner["lease"], new["lease"]);
        assert!(matches!(
            reserve(owner, Some(lease)).await,
            Err(Error::Conflict(_))
        ));
        sqlx::query("UPDATE scholar_content_grants SET revoked_at=now() WHERE library_id=$1")
            .bind(owner.library)
            .execute(&pool)
            .await?;
        assert_eq!(reserve(owner, None).await?["status"], "parse");
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn adoption_requires_exact_file_and_preserves_published_generations(
        pool: sqlx::PgPool,
    ) -> Result<()> {
        let mut tx = pool.begin().await?;
        sqlx::raw_sql(
            "INSERT INTO scholar_accounts(id) VALUES(gen_random_uuid());
             INSERT INTO scholar_libraries(account_id) SELECT id FROM scholar_accounts;
             INSERT INTO scholar_papers(id,title) VALUES(gen_random_uuid(),'Example');
             INSERT INTO scholar_paper_ids SELECT id,'doi','10.1000/test' FROM scholar_papers;
             INSERT INTO scholar_external_items(paper_id,manager,library,key,version,collections,tags,snapshot)
               SELECT id,'zotero','my','example',1,'{}','{}',jsonb_build_object('doi','10.1000/test')
               FROM scholar_papers;
             INSERT INTO scholar_parses(scope,id,manager,library,parent_key,attachment_key,version,
                                         paper_id,source_sha256,receipt,status)
               SELECT 'legacy',gen_random_uuid(),'zotero','my','example','file',4,id,repeat('a',64),'{}','current'
               FROM scholar_papers;
             INSERT INTO scholar_parts SELECT scope,id,0,0,'original' FROM scholar_parses;
             INSERT INTO scholar_units(scope,parse_id,unit_id,kind,document)
               SELECT scope,id,'one','article',to_tsvector('original') FROM scholar_parses;
             INSERT INTO scholar_generations(scope,parse_id,profile_id,profile,ready)
               SELECT scope,id,'profile','{}',true FROM scholar_parses;
             INSERT INTO scholar_vectors SELECT scope,id,'profile','one',ARRAY[1]::real[] FROM scholar_parses;
             INSERT INTO scholar_library_items(library_id,article_id,metadata)
               SELECT l.id,a.id,'{}' FROM scholar_libraries l CROSS JOIN scholar_articles a;
             INSERT INTO scholar_connections(library_id,manager,library)
               SELECT id,'zotero','my' FROM scholar_libraries;
             INSERT INTO scholar_legacy_ownership(manager,library,library_id,connection_id)
               SELECT manager,library,library_id,id FROM scholar_connections;
             INSERT INTO scholar_sources(library_id,item_id,connection_id,manager,library,key,version,snapshot)
               SELECT i.library_id,i.id,c.id,c.manager,c.library,'example',1,'{}'
               FROM scholar_library_items i JOIN scholar_connections c USING(library_id);
             SELECT set_config('scholar.library_id',id::text,true) FROM scholar_libraries;
             SELECT set_config('scholar.scope','catalogue',true);"
        ).execute(&mut *tx).await?;
        sqlx::raw_sql(include_str!("../../../docs/p5/adopt_parse.sql"))
            .execute(&mut *tx)
            .await?;
        let old: Uuid = sqlx::query_scalar("SELECT id FROM scholar_parses")
            .fetch_one(&mut *tx)
            .await?;
        let adopt = "SELECT pg_temp.scholar_adopt_parse(library_id,id,$1,'10.1000/test','file',$2,
                     repeat('a',64)) FROM scholar_library_items";
        sqlx::query("SAVEPOINT mismatch").execute(&mut *tx).await?;
        assert!(sqlx::query(adopt)
            .bind(old)
            .bind(3_i64)
            .execute(&mut *tx)
            .await
            .is_err());
        sqlx::query("ROLLBACK TO SAVEPOINT mismatch")
            .execute(&mut *tx)
            .await?;
        let adopted: Uuid = sqlx::query_scalar(adopt)
            .bind(old)
            .bind(4_i64)
            .fetch_one(&mut *tx)
            .await?;
        assert_eq!(adopted, old);
        let preserved:bool=sqlx::query_scalar(
            "SELECT (SELECT count(*) FROM scholar_parses)=1 AND EXISTS (
               SELECT FROM scholar_library_parses p JOIN scholar_vectors v USING(parse_id,profile_id)
               JOIN scholar_parts q ON q.scope=v.scope AND q.parse_id=p.parse_id
               WHERE v.scope='catalogue' AND p.parse_id=$1 AND q.data='original'
                 AND v.embedding=ARRAY[1]::real[])"
        )
        .bind(old)
        .fetch_one(&mut *tx)
        .await?;
        assert!(preserved);
        sqlx::query("UPDATE scholar_parses SET status='retired'")
            .execute(&mut *tx)
            .await?;
        sqlx::query(
            "INSERT INTO scholar_parses(scope,id,manager,library,parent_key,attachment_key,
                version,article_id,source_sha256,receipt,status)
             SELECT scope,gen_random_uuid(),manager,library,parent_key,attachment_key,
                version+1,article_id,repeat('b',64),'{}','current' FROM scholar_parses",
        )
        .execute(&mut *tx)
        .await?;
        let published: Uuid = sqlx::query_scalar(
            "SELECT parse_id FROM scholar_library_parses WHERE profile_id='profile'",
        )
        .fetch_one(&mut *tx)
        .await?;
        assert_eq!(published, old);
        tx.rollback().await?;
        Ok(())
    }
}
