//! Correction tests run in separate disposable PostgreSQL databases.
#![cfg(feature = "server")]
use fridica_scholar::knowledge::{
    AuthorInput, BylineDecision, CorrectionDecision, CorrectionRequest as Request, Decision, Error,
    Result, Status, Store,
};
use serde_json::{json, Value};
use sqlx::PgPool;
use uuid::Uuid;

async fn person(db: &Store, name: &str, orcid: Option<&str>) -> Result<Uuid> {
    Ok(db
        .create_author(
            AuthorInput {
                id: None,
                name: name.into(),
                orcid: orcid.map(String::from),
                openalex_id: None,
                aliases: vec![],
            },
            "curator",
        )
        .await?
        .id)
}

async fn paper(db: &Store, people: Value) -> Result<Uuid> {
    let input = serde_json::from_value(
        json!({"title":"Winds","doi":"10.1234/clouds","contributors":people}),
    )
    .unwrap();
    Ok(db.import(input, "curator").await?.id)
}

async fn assign(db: &Store, work: Uuid, author: Uuid, position: usize) -> Result<Uuid> {
    let revision = db
        .paper(work)
        .await?
        .authors
        .iter()
        .find(|l| l.id == author)
        .map_or(0, |l| l.revision);
    db.decide(
        work,
        author,
        Decision {
            status: Status::Confirmed,
            expected_revision: revision,
            evidence: Some("Author CV".into()),
        },
        "curator",
    )
    .await?;
    let entry = db.bylines(work).await?[position].id;
    db.link_byline(
        entry,
        BylineDecision {
            author_id: Some(author),
            expected_revision: 0,
            evidence: "Verified author order".into(),
        },
        "curator",
    )
    .await?;
    Ok(entry)
}

async fn review(db: &Store, request: Request) -> Result<CorrectionDecision> {
    let preview = db.preview_correction(request.clone()).await?;
    Ok(CorrectionDecision {
        request,
        token: preview["token"].as_str().unwrap().to_owned(),
        evidence: "Signed author correction".into(),
    })
}

fn undo(audit: &Value) -> Request {
    Request::Undo {
        correction_id: serde_json::from_value(audit["id"].clone()).unwrap(),
    }
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn merge_reassigns_verified_positions_and_reversal_preserves_evidence(
    pool: PgPool,
) -> Result<()> {
    let db = Store::from_pool(pool);
    let id = "0000-0002-1825-0097";
    let work = paper(&db, json!([{"name":"A Lee","orcid":id},{"name":"Other"}])).await?;
    let source = person(&db, "A Lee", Some(id)).await?;
    let target = person(&db, "Alex Lee", None).await?;
    let entry = assign(&db, work, source, 0).await?;
    let original = db.bylines(work).await?;
    let req = Request::Merge { source, target };
    let before = db.integrity(None).await?;
    let decision = review(&db, req).await?;
    assert!(db.integrity(Some(&before)).await?.ok);
    let merged = db.apply_correction(decision.clone(), "curator").await?;
    assert!(matches!(
        db.apply_correction(decision, "curator").await,
        Err(Error::Conflict(_))
    ));
    assert_eq!(
        db.author_identity(source).await?["canonical_id"],
        json!(target)
    );
    assert_eq!(db.author(target).await?.aliases, vec!["A Lee"]);
    let moved = &db.bylines(work).await?[0];
    assert_eq!(
        (moved.id, moved.author_id, moved.author_orcid.as_deref()),
        (entry, Some(target), Some(id))
    );
    assert_eq!(moved.evidence, original[0].evidence);
    assert_eq!(moved.revision, 2);
    assert!(db.integrity(None).await?.ok);
    let revert = review(&db, undo(&merged)).await?;
    let restored = db.apply_correction(revert, "curator").await?;
    assert_eq!(restored["undo_of"], merged["id"]);
    assert!(matches!(
        db.preview_correction(undo(&merged)).await,
        Err(Error::Conflict(_))
    ));
    assert!(matches!(
        db.preview_correction(undo(&restored)).await,
        Err(Error::Conflict(_))
    ));
    let back = db.bylines(work).await?;
    assert_eq!(back[0].author_id, Some(source));
    assert_eq!(back[0].id, entry);
    assert_eq!(back[0].revision, 3);
    assert_eq!(back[0].evidence, original[0].evidence);
    assert_eq!(back[1].id, original[1].id);
    assert_eq!(back[1].revision, 0);
    assert_eq!(db.author(source).await?.orcid.as_deref(), Some(id));
    assert!(db.author(target).await?.orcid.is_none());
    assert_eq!(
        db.history(work)
            .await?
            .iter()
            .filter(|e| e["action"] == "identity.corrected")
            .count(),
        2
    );
    let audit = db.integrity(None).await?;
    assert!(audit.ok, "{audit:?}");
    assert_eq!(audit.domains["corrections"].rows, 2);
    assert_eq!(audit.domains["provisional"], before.domains["provisional"]);
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn conflicting_positions_identifiers_and_decisions_remain_separate(
    pool: PgPool,
) -> Result<()> {
    let db = Store::from_pool(pool);
    let work = paper(&db, json!([{"name":"A Lee"},{"name":"A Lee"}])).await?;
    let source = person(&db, "A Lee", None).await?;
    let target = person(&db, "A Lee", None).await?;
    assign(&db, work, source, 0).await?;
    assign(&db, work, target, 1).await?;
    let a = person(&db, "First", Some("0000-0002-1825-0097")).await?;
    let b = person(&db, "Second", Some("0000-0002-1694-233X")).await?;
    db.decide(
        work,
        a,
        Decision {
            status: Status::Rejected,
            expected_revision: 0,
            evidence: Some("Different author".into()),
        },
        "curator",
    )
    .await?;
    let baseline = db.integrity(None).await?;
    for req in [
        Request::Merge { source, target },
        Request::Merge {
            source: a,
            target: b,
        },
        Request::Merge { source, target: a },
        Request::Split {
            source,
            target,
            paper_ids: vec![work],
            affiliations: vec![],
            positions: vec![],
            identifiers: vec![],
            sources: vec![],
            mentorships: vec![],
        },
        Request::Split {
            source,
            target: b,
            paper_ids: vec![Uuid::new_v4()],
            affiliations: vec![],
            positions: vec![],
            identifiers: vec![],
            sources: vec![],
            mentorships: vec![],
        },
    ] {
        assert!(matches!(
            db.preview_correction(req).await,
            Err(Error::Conflict(_))
        ));
    }
    assert!(matches!(
        db.preview_correction(Request::Merge {
            source,
            target: source
        })
        .await,
        Err(Error::Invalid(_))
    ));
    assert!(db.integrity(Some(&baseline)).await?.ok);
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn fresh_source_claim_blocks_a_stale_preview_and_undo(pool: PgPool) -> Result<()> {
    let db = Store::from_pool(pool);
    let source = person(&db, "Ada", None).await?;
    let target = person(&db, "Bailey", None).await?;
    let request = Request::Merge { source, target };
    let stale = review(&db, request.clone()).await?;
    let work = paper(&db, json!([{"name":"Lee"}])).await?;
    let entry = assign(&db, work, source, 0).await?;
    assert!(matches!(
        db.apply_correction(stale, "curator").await,
        Err(Error::Conflict(_))
    ));
    let current = review(&db, request).await?;
    let mut altered = current.clone();
    altered.request = Request::Merge {
        source: target,
        target: source,
    };
    assert!(matches!(
        db.apply_correction(altered, "curator").await,
        Err(Error::Conflict(_))
    ));
    let change = db.apply_correction(current, "curator").await?;
    let rollback = review(&db, undo(&change)).await?;
    db.link_byline(
        entry,
        BylineDecision {
            author_id: None,
            expected_revision: 2,
            evidence: "Updated decision".into(),
        },
        "curator",
    )
    .await?;
    assert!(matches!(
        db.apply_correction(rollback, "curator").await,
        Err(Error::Conflict(_))
    ));
    assert!(db.bylines(work).await?[0].author_id.is_none());
    assert_eq!(db.integrity(None).await?.domains["corrections"].rows, 1);
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn concurrent_merges_cannot_reassign_a_retired_uuid(pool: PgPool) -> Result<()> {
    let db = Store::from_pool(pool);
    let source = person(&db, "Lee", None).await?;
    let one = person(&db, "Ada", None).await?;
    let two = person(&db, "Bailey", None).await?;
    let a = review(
        &db,
        Request::Merge {
            source,
            target: one,
        },
    )
    .await?;
    let b = review(
        &db,
        Request::Merge {
            source,
            target: two,
        },
    )
    .await?;
    let results = tokio::join!(
        db.apply_correction(a, "first"),
        db.apply_correction(b, "second")
    );
    assert!(matches!(
        results,
        (Ok(_), Err(Error::Conflict(_))) | (Err(Error::Conflict(_)), Ok(_))
    ));
    assert_eq!(db.authors().await?.len(), 2);
    let check = db.integrity(None).await?;
    assert!(check.ok);
    assert_eq!(check.domains["corrections"].rows, 1);
    Ok(())
}
