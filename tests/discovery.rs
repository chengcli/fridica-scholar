//! Verify local author discovery and P1 upgrades against disposable databases.
#![cfg(feature = "server")]

use fridica_scholar::knowledge::{Decision, Discovery, Error, PaperInput, Result, Status, Store};
use serde_json::{json, Value};
use sqlx::{migrate::Migrate, PgPool};
use uuid::Uuid;

fn work(key: &str, byline: Value) -> PaperInput {
    serde_json::from_value(json!({
        "title":key, "doi":format!("10.1234/{key}"), "contributors":byline,
    }))
    .unwrap()
}

fn decision(status: Status, expected_revision: i64) -> Decision {
    Decision {
        status,
        expected_revision,
        evidence: None,
    }
}

async fn profile(store: &Store, value: Value) -> Result<Uuid> {
    Ok(store
        .create_author(serde_json::from_value(value).unwrap(), "curator")
        .await?
        .id)
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn seeded_discovery_ranks_byline_evidence_and_preserves_human_decisions(
    pool: PgPool,
) -> Result<()> {
    let db = Store::from_pool(pool);
    let id = profile(&db, json!({"name":"Alex Kim","aliases":["A. Kim"]})).await?;
    let byline = json!([{"name":"Kim, A.","affiliations":["Example College"]},{"name":"Y. Cheng"}]);
    let mut seed = work("seed", byline.clone());
    seed.topics = Some(vec!["Atmospheres".into()]);
    let seed = db.import(seed, "curator").await?.id;
    let mut candidate = work("rich", byline);
    candidate.topics = Some(vec!["atmospheres".into()]);
    let rich = db.import(candidate.clone(), "curator").await?.id;
    let plain = db
        .import(work("plain", json!([{"name":"Alex Kim"}])), "curator")
        .await?
        .id;
    db.import(
        work("ambiguous", json!([{"name":"Alex Kim"},{"name":"Kim, A"}])),
        "curator",
    )
    .await?;
    assert!(db.suggestions(id).await?.is_empty());

    db.decide(seed, id, decision(Status::Confirmed, 0), "curator")
        .await?;
    let inbox = db.suggestions(id).await?;
    assert_eq!(inbox.len(), 2);
    assert_eq!((inbox[0].paper.id, inbox[1].paper.id), (rich, plain));
    assert!(inbox[0].score.unwrap() > inbox[1].score.unwrap());
    for reason in ["Y. Cheng", "Example College", "atmospheres"] {
        assert!(inbox[0].evidence.contains(reason));
    }
    assert_eq!(db.trajectory(id).await?.papers.len(), 1);
    let events = db.history(rich).await?;
    let (one, two) = tokio::try_join!(
        db.discover(id, Discovery::default()),
        db.discover(id, Discovery::default())
    )?;
    assert_eq!(one.suggested + two.suggested, 0);
    assert_eq!(db.history(rich).await?, events);
    db.decide(
        rich,
        id,
        decision(Status::Rejected, inbox[0].revision),
        "curator",
    )
    .await?;
    db.decide(
        plain,
        id,
        decision(Status::Unlinked, inbox[1].revision),
        "curator",
    )
    .await?;
    candidate.topics = Some(vec!["clouds".into()]);
    db.import(candidate, "curator").await?;
    db.discover(id, Discovery::default()).await?;
    assert!(db.suggestions(id).await?.is_empty());
    assert_eq!(db.paper(rich).await?.authors[0].status, Status::Rejected);
    assert_eq!(db.paper(plain).await?.authors[0].status, Status::Unlinked);
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn profile_changes_withdraw_and_reinstate_without_reusing_a_revision(
    pool: PgPool,
) -> Result<()> {
    let db = Store::from_pool(pool);
    let id = profile(&db, json!({"name":"J. Doe","openalex_id":"A17"})).await?;
    let seed = db.import(work("seed", json!([])), "curator").await?.id;
    db.decide(seed, id, decision(Status::Confirmed, 0), "curator")
        .await?;
    let paper = db
        .import(work("followup", json!([{"name":"Doe, J."}])), "curator")
        .await?
        .id;
    let initial = db.suggestions(id).await?[0].revision;
    for (revision, name) in [(1, "J. Fox"), (2, "J. Doe")] {
        let update =
            serde_json::from_value(json!({"expected_revision":revision,"name":name})).unwrap();
        // A P1 profile update leaves the OpenAlex ID untouched.
        let edited = db.update_author(id, update, "curator").await?;
        assert_eq!(edited.openalex_id.as_deref(), Some("A17"));
        if revision == 1 {
            assert!(db.suggestions(id).await?.is_empty());
            let link = &db.paper(paper).await?.authors[0];
            assert_eq!(link.status, Status::Withdrawn);
            assert!(link.revision > initial);
        }
        assert!(matches!(
            db.decide(paper, id, decision(Status::Confirmed, initial), "curator")
                .await,
            Err(Error::Conflict(_))
        ));
    }
    assert!(db.suggestions(id).await?[0].revision > initial);
    db.decide(seed, id, decision(Status::Unlinked, 1), "curator")
        .await?;
    assert!(db.suggestions(id).await?.is_empty());
    let clear = serde_json::from_value(json!({
        "name": "J. Doe", "expected_revision": 3, "openalex_id": null
    }))
    .unwrap();
    assert!(db
        .update_author(id, clear, "curator")
        .await?
        .openalex_id
        .is_none());
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn identifiers_match_across_names_but_conflicting_ids_block_weak_matches(
    pool: PgPool,
) -> Result<()> {
    let db = Store::from_pool(pool);
    let by_orcid = db
        .import(
            work(
                "orcid",
                json!([{"name":"Other","orcid":"0000000218250097"}]),
            ),
            "curator",
        )
        .await?
        .id;
    let id = profile(
        &db,
        json!({
            "name":"A. Li","orcid":"0000-0002-1825-0097","openalex_id":"https://openalex.org/A4242"
        }),
    )
    .await?;
    assert_eq!(db.suggestions(id).await?[0].paper.id, by_orcid);
    assert!(db.trajectory(id).await?.papers.is_empty());
    db.decide(by_orcid, id, decision(Status::Confirmed, 1), "curator")
        .await?;
    let mut input = work("openalex", json!([{"name":"Other","openalex_id":"a4242"}]));
    input.openalex_id = Some("https://openalex.org/W12".into());
    let paper = db.import(input.clone(), "curator").await?;
    input.doi = None;
    assert_eq!(db.import(input, "curator").await?.id, paper.id);
    assert_eq!(paper.openalex_id.as_deref(), Some("W12"));
    db.import(
        work(
            "conflict",
            json!([{"name":"A. Li","openalex_id":"A4242","orcid":"0000-0002-1694-233X"}]),
        ),
        "curator",
    )
    .await?;
    let weak = db
        .import(work("weak", json!([{"name":"A. Li"}])), "curator")
        .await?;
    let mut second = work("weak", json!([{"name":"A. Li","openalex_id":"A9999"}]));
    second.external = Some(
        serde_json::from_value(
            json!({"manager":"zotero","library":"users/7","key":"ABC","version":1}),
        )
        .unwrap(),
    );
    assert_eq!(db.import(second, "curator").await?.id, weak.id);
    let inbox = db.suggestions(id).await?;
    assert_eq!(inbox.len(), 1);
    assert_eq!(inbox[0].paper.id, paper.id);
    assert!(inbox[0].evidence.contains("A4242"));
    Ok(())
}

#[sqlx::test(migrations = false)]
#[ignore = "requires PostgreSQL"]
async fn p1_snapshot_allows_one_byline_upgrade_but_no_silent_metadata_replace(
    pool: PgPool,
) -> Result<()> {
    let mut conn = pool.acquire().await?;
    conn.ensure_migrations_table().await?;
    for migration in sqlx::migrate!("./migrations").iter().take(2) {
        conn.apply(migration).await?;
    }
    drop(conn);
    let original = json!({
        "title":"Legacy","year":2022,"journal":null,"doi":null,"bibcode":null,"arxiv_id":null,
        "external":{"manager":"zotero","library":"users/7","key":"ABC","version":1,
                    "modified_at":"2025-01-01 00:00:00","collections":["C"],"tags":[]}
    });
    let paper = Uuid::new_v4();
    let author = Uuid::new_v4();
    sqlx::query("INSERT INTO scholar_papers(id,title,year) VALUES ($1,'Legacy',2022)")
        .bind(paper)
        .execute(&pool)
        .await?;
    sqlx::query("INSERT INTO scholar_external_items(paper_id,manager,library,key,version,collections,tags,canonical,snapshot)
                 VALUES($1,'zotero','users/7','ABC',1,'{C}','{}',true,$2)")
        .bind(paper).bind(&original).execute(&pool).await?;
    sqlx::query("INSERT INTO scholar_authors(id,name) VALUES($1,'J. Doe')")
        .bind(author)
        .execute(&pool)
        .await?;
    sqlx::query("INSERT INTO scholar_authorships(paper_id,author_id,status,revision) VALUES($1,$2,'confirmed',5)")
        .bind(paper).bind(author).execute(&pool).await?;
    let db = Store::from_pool(pool);
    db.migrate().await?;
    let mut item: PaperInput = serde_json::from_value(original).unwrap();
    // Replaying an unmodified P1 payload must leave room for an upgraded
    // plugin to add its byline at the same native Zotero timestamp.
    assert_eq!(db.import(item.clone(), "curator").await?.id, paper);
    assert!(db.history(paper).await?.is_empty());
    let mut legacy = item.clone();
    item.contributors = Some(serde_json::from_value(json!([{"name":"J. Doe"}])).unwrap());
    item.topics = Some(vec!["History".into()]);
    let mut stale = item.clone();
    stale.title = "Overwrite".into();
    assert!(matches!(
        db.import(stale, "curator").await,
        Err(Error::Conflict(_))
    ));
    for _ in 0..2 {
        let migrated = db.import(item.clone(), "curator").await?;
        assert_eq!(migrated.id, paper);
        assert_eq!(migrated.contributors[0].name, "J. Doe");
        assert_eq!(migrated.authors[0].revision, 5);
        assert_eq!(migrated.authors[0].status, Status::Confirmed);
    }
    assert_eq!(db.history(paper).await?.len(), 1);
    item.contributors.as_mut().unwrap()[0].name = "Replacement".into();
    assert!(matches!(
        db.import(item, "curator").await,
        Err(Error::Conflict(_))
    ));

    // Old clients omit P2-only fields. A new native version can update
    // the title without stripping a later client's contributor evidence.
    legacy.title = "Updated by P1".into();
    legacy.external.as_mut().unwrap().version = 2;
    let replay = db.import(legacy.clone(), "curator").await?;
    assert_eq!(replay.title, "Updated by P1");
    assert_eq!(replay.contributors[0].name, "J. Doe");
    assert_eq!(replay.topics, ["History"]);
    assert_eq!(replay.authors[0].revision, 5);

    // An explicit empty list at a newer version does remove a byline.
    legacy.external.as_mut().unwrap().version = 3;
    legacy.contributors = Some(vec![]);
    let cleared = db.import(legacy, "curator").await?;
    assert!(cleared.contributors.is_empty());
    assert_eq!(cleared.topics, ["History"]);
    assert_eq!(cleared.authors[0].status, Status::Confirmed);
    Ok(())
}
