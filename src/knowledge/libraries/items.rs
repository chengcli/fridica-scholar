use super::*;

pub(super) async fn lock(tx: &mut Tx, p: Principal) -> Result<()> {
    sqlx::query("SELECT id FROM scholar_libraries WHERE id=$1 AND account_id=$2 FOR UPDATE")
        .bind(p.library)
        .bind(p.account)
        .fetch_optional(&mut **tx)
        .await?
        .ok_or(Error::Forbidden)?;
    Ok(())
}

pub(super) async fn event(tx: &mut Tx, p: Principal, id: Uuid, action: &str) -> Result<()> {
    sqlx::query("INSERT INTO scholar_library_events(library_id,item_id,action) VALUES ($1,$2,$3)")
        .bind(p.library)
        .bind(id)
        .bind(action)
        .execute(&mut **tx)
        .await?;
    Ok(())
}

pub(super) async fn record(tx: &mut Tx, id: Uuid) -> Result<Value> {
    sqlx::query_scalar("SELECT to_jsonb(r) FROM scholar_library_records r WHERE id=$1")
        .bind(id)
        .fetch_optional(&mut **tx)
        .await?
        .ok_or(Error::NotFound)
}

pub(super) async fn get_item(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Path(id): Path<Uuid>,
) -> Result<Json<Value>> {
    record(&mut p.begin(&db).await?, id).await.map(Json)
}

pub(super) async fn query(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Json(mut f): Json<Filter>,
) -> Result<Json<Vec<Value>>> {
    let limit = f.limit.unwrap_or(100);
    if !(1..=500).contains(&limit)
        || f.offset < 0
        || f.author_ids.len() > 100
        || f.year_from.zip(f.year_to).is_some_and(|(a, b)| a > b)
    {
        return Err(Error::Invalid("invalid query range or author count".into()));
    }
    f.author_ids.sort_unstable();
    f.author_ids.dedup();
    let mut tx = p.begin(&db).await?;
    let rows = sqlx::query_scalar(
        "SELECT to_jsonb(r) FROM scholar_library_filter($1,$2,$3,$4,$5,$6,$7,$8,$9) r
        ORDER BY year DESC NULLS LAST,title,id LIMIT $10 OFFSET $11",
    )
    .bind(f.manager)
    .bind(f.library)
    .bind(f.year_from)
    .bind(f.year_to)
    .bind(f.author_ids)
    .bind(matches!(f.mode, Match::All))
    .bind(f.collection)
    .bind(f.tag)
    .bind(f.text)
    .bind(limit)
    .bind(f.offset)
    .fetch_all(&mut *tx)
    .await?;
    Ok(Json(rows))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Edit {
    expected_revision: i64,
    notes: Option<String>,
    tags: Option<Vec<String>>,
    collections: Option<Vec<String>>,
}

pub(super) async fn update(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Path(id): Path<Uuid>,
    Json(mut e): Json<Edit>,
) -> Result<Json<Value>> {
    p.writable()?;
    if e.notes
        .as_ref()
        .is_some_and(|n| n.len() > 262144 || n.contains('\0'))
        || (e.notes.is_none() && e.tags.is_none() && e.collections.is_none())
    {
        return Err(Error::Invalid(
            "expected library edits with notes up to 256 KiB".into(),
        ));
    }
    for labels in [&mut e.tags, &mut e.collections].into_iter().flatten() {
        for label in labels.iter_mut() {
            ingest::clean(label, 2048, "label")?;
        }
        labels.sort_unstable();
        labels.dedup();
    }
    let mut tx = p.begin(&db).await?;
    lock(&mut tx, p).await?;
    let result = sqlx::query(
        "UPDATE scholar_library_items SET revision=revision+1,
        notes=coalesce($4,notes), tags=coalesce($5,tags), collections=coalesce($6,collections)
        WHERE library_id=$1 AND id=$2 AND revision=$3 AND removed_at IS NULL",
    )
    .bind(p.library)
    .bind(id)
    .bind(e.expected_revision)
    .bind(e.notes)
    .bind(e.tags)
    .bind(e.collections)
    .execute(&mut *tx)
    .await?;
    let item = record(&mut tx, id).await?;
    if result.rows_affected() == 0 {
        return Err(Error::Conflict("stale private revision".into()));
    }
    event(&mut tx, p, id, "edited").await?;
    tx.commit().await?;
    Ok(Json(item))
}

pub(super) async fn remove(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Path(id): Path<Uuid>,
) -> Result<Json<Value>> {
    p.writable()?;
    let mut tx = p.begin(&db).await?;
    lock(&mut tx, p).await?;
    sqlx::query(
        "UPDATE scholar_library_items SET removed_at=now(),revision=revision+1
        WHERE library_id=$1 AND id=$2 AND removed_at IS NULL RETURNING id",
    )
    .bind(p.library)
    .bind(id)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or(Error::NotFound)?;
    sqlx::query(
        "UPDATE scholar_sources SET detached_at=now(),revision=revision+1
        WHERE library_id=$1 AND item_id=$2 AND detached_at IS NULL",
    )
    .bind(p.library)
    .bind(id)
    .execute(&mut *tx)
    .await?;
    event(&mut tx, p, id, "removed").await?;
    tx.commit().await?;
    Ok(Json(json!({"removed":true})))
}

pub(super) async fn detach(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Path(source): Path<Uuid>,
) -> Result<Json<Value>> {
    p.writable()?;
    let mut tx = p.begin(&db).await?;
    lock(&mut tx, p).await?;
    let id: Uuid = sqlx::query_scalar(
        "UPDATE scholar_sources SET detached_at=now(),revision=revision+1
        WHERE library_id=$1 AND id=$2 AND detached_at IS NULL RETURNING item_id",
    )
    .bind(p.library)
    .bind(source)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or(Error::NotFound)?;
    sqlx::query(
        "UPDATE scholar_library_items SET revision=revision+1 WHERE library_id=$1 AND id=$2",
    )
    .bind(p.library)
    .bind(id)
    .execute(&mut *tx)
    .await?;
    event(&mut tx, p, id, "source.detached").await?;
    tx.commit().await?;
    Ok(Json(json!({"detached":true})))
}

pub(super) async fn inventory(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
) -> Result<Json<Value>> {
    let mut tx = p.begin(&db).await?;
    let summary = sqlx::query_scalar(
        "WITH r AS MATERIALIZED (SELECT * FROM scholar_library_records),
        visible AS MATERIALIZED (
          SELECT p.item_id,p.parse_id,p.profile_id,l.default_profile_id
          FROM scholar_library_parses p JOIN scholar_library_scopes l USING(library_id,item_id)
          WHERE p.library_id=scholar_current_library()
        ), current_status AS (
          SELECT s.item_id, bool_or(g.profile_id IS NOT NULL) AS indexed
          FROM visible s LEFT JOIN visible g ON g.item_id=s.item_id AND g.parse_id=s.parse_id
            AND (s.default_profile_id IS NULL OR g.profile_id=s.default_profile_id)
          WHERE s.profile_id IS NULL GROUP BY s.item_id
        )
        SELECT jsonb_build_object('papers',count(*),'with_doi',count(doi),'dated',count(year),
        'indexed',(SELECT count(*) FROM current_status WHERE indexed),
        'embedding',(SELECT count(*) FROM current_status WHERE NOT indexed),
        'processing',coalesce((SELECT jsonb_object_agg(item_id,CASE WHEN indexed THEN 'indexed' ELSE 'indexing' END)
            FROM current_status),'{}'::jsonb),
        'with_byline',count(*) FILTER(WHERE jsonb_array_length(contributors)>0),
        'with_topics',count(*) FILTER(WHERE jsonb_array_length(topics)>0),
        'profiles',(SELECT count(DISTINCT a->>'id') FROM r,jsonb_array_elements(r.authors) a),
        'confirmed_papers',count(*) FILTER(WHERE jsonb_array_length(authors)>0),
        'citation_edges',(SELECT count(*) FROM scholar_article_citations c
            JOIN r x ON x.article_id=c.citing JOIN r y ON y.article_id=c.cited),
        'journals',count(DISTINCT journal_id),'next_steps','[]'::jsonb) FROM r",
    )
    .fetch_one(&mut *tx)
    .await?;
    Ok(Json(summary))
}

pub(super) async fn authors(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
) -> Result<Json<Vec<Value>>> {
    let mut tx = p.begin(&db).await?;
    let rows = sqlx::query_scalar(
        "SELECT DISTINCT jsonb_build_object('id',a.id,'name',a.name,
        'orcid',a.orcid,'aliases','[]'::jsonb,'revision',a.revision) AS person
        FROM scholar_library_records r JOIN scholar_article_authors v ON v.article_id=r.article_id
        JOIN scholar_authors a ON a.id=v.author_id AND a.orcid=v.verified_orcid ORDER BY person",
    )
    .fetch_all(&mut *tx)
    .await?;
    Ok(Json(rows))
}

/// Accepted catalogue facts about a verified author of an article in this
/// library. Curator evidence, pending facts and other libraries stay private.
pub(super) async fn profile(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Path(id): Path<Uuid>,
) -> Result<Json<Value>> {
    let mut tx = p.begin(&db).await?;
    let years: Vec<Option<i32>> = sqlx::query_scalar(
        "SELECT r.year FROM scholar_library_records r
         WHERE EXISTS (SELECT FROM jsonb_array_elements(r.authors) a WHERE (a->>'id')::uuid=$1)
         ORDER BY r.year NULLS LAST, r.id",
    )
    .bind(id)
    .fetch_all(&mut *tx)
    .await?;
    if years.is_empty() {
        return Err(Error::NotFound);
    }
    // Like the private author list, disclose the ORCID and no other profile detail.
    let sqlx::types::Json(author) =
        sqlx::query_scalar::<_, sqlx::types::Json<crate::knowledge::Author>>(
            "SELECT jsonb_build_object('id',id,'name',name,'orcid',orcid,'openalex_id',NULL,
                'aliases','[]'::jsonb,'revision',revision)
         FROM scholar_authors WHERE id=$1 AND redirect_to IS NULL",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
    let (identifiers, positions) = crate::knowledge::profile::facts(&mut tx, &author, true).await?;
    let sections = crate::knowledge::profile::progress(&mut tx, id, true).await?;
    let lineage = crate::knowledge::profile::trained(&mut tx, id).await?;
    tx.commit().await?;
    Ok(Json(crate::knowledge::profile::assemble(
        json!({"id":author.id,"name":author.name,"orcid":author.orcid,
               "aliases":[],"revision":author.revision}),
        identifiers,
        positions,
        crate::knowledge::profile::publications(years.into_iter()),
        vec![],
        sections,
        lineage,
    )))
}

async fn related(db: Store, p: Principal, id: Uuid, statement: &str) -> Result<Json<Vec<Value>>> {
    let mut tx = p.begin(&db).await?;
    record(&mut tx, id).await?;
    let rows = sqlx::query_scalar(statement)
        .bind(id)
        .fetch_all(&mut *tx)
        .await?;
    Ok(Json(rows))
}
pub(super) async fn history(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Path(id): Path<Uuid>,
) -> Result<Json<Vec<Value>>> {
    related(db,p,id,"SELECT jsonb_build_object('id',id,'entity_id',item_id,'action',action,'created_at',created_at)
        FROM scholar_library_events WHERE library_id=scholar_current_library() AND item_id=$1 ORDER BY created_at,id").await
}
pub(super) async fn bylines(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Path(id): Path<Uuid>,
) -> Result<Json<Vec<Value>>> {
    related(db,p,id,"SELECT jsonb_build_object('id',n.id,'paper_id',s.item_id,'source',n.source_id,
           'position',n.position,'contributor',n.contributor,'author_id',NULL)
        FROM scholar_sources s JOIN scholar_source_names n ON (n.library_id,n.source_id)=(s.library_id,s.id)
        WHERE s.library_id=scholar_current_library() AND s.item_id=$1 AND s.detached_at IS NULL
        AND n.retired_at IS NULL ORDER BY n.source_id,n.position").await
}
pub(super) async fn citations(
    State(db): State<Store>,
    Extension(p): Extension<Principal>,
    Path(id): Path<Uuid>,
) -> Result<Json<Vec<Value>>> {
    related(db,p,id,"SELECT jsonb_build_object('citing',x.id,'cited',y.id)
        FROM scholar_article_citations c JOIN scholar_library_records x ON x.article_id=c.citing
        JOIN scholar_library_records y ON y.article_id=c.cited WHERE x.id=$1 OR y.id=$1 ORDER BY x.id,y.id").await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn processing_counts_follow_current_revision_and_library(
        pool: sqlx::PgPool,
    ) -> Result<()> {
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
               SELECT l.id,a.id,'{}' FROM scholar_libraries l CROSS JOIN scholar_articles a;",
        )
        .execute(&pool)
        .await?;
        sqlx::query(
            "INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope)
          SELECT library_id,article_id,library_id FROM scholar_library_items WHERE library_id=$1",
        )
        .bind(alice.library)
        .execute(&pool)
        .await?;
        sqlx::query("INSERT INTO scholar_parses(scope,id,manager,library,parent_key,attachment_key,version,
            article_id,source_sha256,receipt,status)
            SELECT 'catalogue',gen_random_uuid(),'scholar','catalogue',id::text,$1,4,id,repeat('a',64),'{}','current'
            FROM scholar_articles").bind(alice.library.to_string()).execute(&pool).await?;
        let summary = |p| inventory(State(db.clone()), Extension(p));
        assert_eq!(summary(alice).await?["embedding"], 1);
        assert_eq!(summary(bob).await?["processing"], json!({}));
        sqlx::query(
            "INSERT INTO scholar_generations(scope,parse_id,profile_id,profile,ready)
            SELECT scope,id,'profile','{}',true FROM scholar_parses",
        )
        .execute(&pool)
        .await?;
        assert_eq!(summary(alice).await?["indexed"], 1);
        assert_eq!(summary(bob).await?["indexed"], 0);
        sqlx::query("UPDATE scholar_parses SET status='retired'")
            .execute(&pool)
            .await?;
        assert_eq!(summary(alice).await?["indexed"], 0);
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn a_private_profile_lists_accepted_facts_for_this_librarys_authors(
        pool: sqlx::PgPool,
    ) -> Result<()> {
        let db = Store::from_pool(pool.clone());
        let config = json!([
            {"id":Uuid::new_v4(),"token":"a".repeat(32)},
            {"id":Uuid::new_v4(),"token":"b".repeat(32)},
        ]);
        let accounts = provision(&db, &config.to_string(), |_| false).await?;
        let alice = accounts.identify(&[b'a'; 32]).unwrap();
        let bob = accounts.identify(&[b'b'; 32]).unwrap();
        let author = Uuid::new_v4();
        for statement in [
            "INSERT INTO scholar_authors(id,name,orcid,openalex_id)
               VALUES ($1,'Mira Chen','0000-0002-1825-0097','A1234567890')",
            "INSERT INTO scholar_articles(doi,revision,title,year)
               VALUES ('10.1000/test',1,'Winds',2021)",
            "INSERT INTO scholar_article_authors(article_id,author_id,verified_orcid,ordinal)
               SELECT id,$1,'0000-0002-1825-0097',1 FROM scholar_articles",
            "INSERT INTO scholar_library_items(library_id,article_id,metadata)
               SELECT $2,id,'{}' FROM scholar_articles",
            "INSERT INTO scholar_institutions(id,name) VALUES (gen_random_uuid(),'Example Tech')",
            "INSERT INTO scholar_positions(author_id,institution_id,kind,start_year,status,evidence,
                   decided_at)
               SELECT $1,id,'doctoral',2006,'accepted','Private curator note',now()
               FROM scholar_institutions",
            "INSERT INTO scholar_positions(author_id,institution_id,kind,start_year,status)
               SELECT $1,id,'faculty',2019,'reported' FROM scholar_institutions",
            "INSERT INTO scholar_person_ids(author_id,scheme,value,status)
               VALUES ($1,'mgp','12345','reported')",
            // Her advisor is in no article of this library. Her student is.
            "INSERT INTO scholar_authors(id,name,orcid) VALUES
               ('00000000-0000-0000-0000-0000000000a1','Ruth Okafor','0000-0001-5109-3700'),
               ('00000000-0000-0000-0000-0000000000a2','Sam Park','0000-0002-9079-593X'),
               ('00000000-0000-0000-0000-0000000000a3','Avery Lee',NULL)",
            "INSERT INTO scholar_article_authors(article_id,author_id,verified_orcid,ordinal)
               SELECT id,'00000000-0000-0000-0000-0000000000a2','0000-0002-9079-593X',2
               FROM scholar_articles",
            "INSERT INTO scholar_mentorships(mentor_id,mentee_id,kind,status,evidence,decided_at)
               VALUES ('00000000-0000-0000-0000-0000000000a1',$1,'doctoral_advisor','accepted',
                       'Private curator note',now()),
                      ($1,'00000000-0000-0000-0000-0000000000a2','doctoral_advisor',
                       'corroborated','Stated by the mentee and the mentor',NULL),
                      ('00000000-0000-0000-0000-0000000000a3',$1,'postdoctoral_mentor',
                       'reported','Stated by the mentee',NULL)",
        ] {
            sqlx::query(statement)
                .bind(author)
                .bind(alice.library)
                .execute(&pool)
                .await?;
        }
        let read = |p| profile(State(db.clone()), Extension(p), Path(author));
        let Json(seen) = read(alice).await?;
        assert_eq!(
            seen["identifiers"],
            json!([{"scheme":"orcid","value":"0000-0002-1825-0097","status":"accepted"}])
        );
        let positions = seen["positions"].as_array().unwrap();
        assert_eq!(positions.len(), 1);
        assert_eq!(positions[0]["kind"], "doctoral");
        assert!(positions[0].get("evidence").is_none());
        assert_eq!(
            seen["publications"]["by_year"],
            json!([{"year":2021,"count":1}])
        );
        assert_eq!(seen["author"]["aliases"], json!([]));
        // The advisor is a name. The reported mentor is not shown at all.
        let mentors = seen["lineage"]["mentors"].as_array().unwrap();
        assert_eq!(mentors.len(), 1);
        assert_eq!(mentors[0]["person"], json!({"name":"Ruth Okafor"}));
        assert_eq!(mentors[0]["status"], "accepted");
        assert_eq!(mentors[0]["training"]["institution"], "Example Tech");
        assert!(mentors[0].get("evidence").is_none() && mentors[0].get("revision").is_none());
        let student = &seen["lineage"]["trainees"][0];
        assert_eq!(student["person"]["name"], "Sam Park");
        assert_eq!(
            student["person"]["id"],
            "00000000-0000-0000-0000-0000000000a2"
        );
        assert_eq!(student["status"], "corroborated");
        assert!(matches!(read(bob).await, Err(Error::NotFound)));
        Ok(())
    }
}
