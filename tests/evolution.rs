//! Exercise the local history and inventory against disposable SQLx databases.
#![cfg(feature = "server")]

use fridica_scholar::knowledge::{Decision, Error, EvolutionFilter, Result, Status, Store};
use serde_json::{json, to_value, Value};
use sqlx::PgPool;
use uuid::Uuid;

const AUTHOR: Uuid = Uuid::from_u128(100);
const NAMESAKE: Uuid = Uuid::from_u128(101);
const EARLY: Uuid = Uuid::from_u128(1);
const JETS: Uuid = Uuid::from_u128(2);
const WINDS: Uuid = Uuid::from_u128(3);
const DRAFT: Uuid = Uuid::from_u128(4);
const OTHER: Uuid = Uuid::from_u128(5);

#[test]
fn selections_round_trip_with_and_without_seeds() {
    for seeds in [None, Some(vec![EARLY, JETS])] {
        let filter = EvolutionFilter {
            seed_ids: seeds.clone(),
            ..Default::default()
        };
        let encoded = to_value(filter).unwrap();
        let decoded: EvolutionFilter = serde_json::from_value(encoded).unwrap();
        assert_eq!(decoded.seed_ids, seeds);
    }
}

async fn populate(pool: &PgPool) -> Result<()> {
    sqlx::query("INSERT INTO scholar_authors(id,name) VALUES ($1,'M. Lee'),($2,'M. Lee')")
        .bind(AUTHOR)
        .bind(NAMESAKE)
        .execute(pool)
        .await?;
    sqlx::query(
        "INSERT INTO scholar_papers(id,title,year) VALUES
         ($1,'Clouds',2010),($2,'Jets',2015),($3,'Winds',2015),($4,'Draft',NULL),
         ($5,'Unconfirmed',2012),(gen_random_uuid(),'Two hops',2000)",
    )
    .bind(EARLY)
    .bind(JETS)
    .bind(WINDS)
    .bind(DRAFT)
    .bind(OTHER)
    .execute(pool)
    .await?;
    sqlx::query("INSERT INTO scholar_paper_ids VALUES ($1,'doi','10.1234/clouds')")
        .bind(EARLY)
        .execute(pool)
        .await?;
    sqlx::query(
        "INSERT INTO scholar_authorships(paper_id,author_id,status,revision) VALUES
         ($1,$6,'confirmed',1),($2,$6,'confirmed',1),($3,$6,'confirmed',1),
         ($4,$6,'confirmed',1),($5,$6,'suggested',1),
         ($5,$7,'confirmed',1),($1,$7,'confirmed',1)",
    )
    .bind(EARLY)
    .bind(JETS)
    .bind(WINDS)
    .bind(DRAFT)
    .bind(OTHER)
    .bind(AUTHOR)
    .bind(NAMESAKE)
    .execute(pool)
    .await?;
    sqlx::query(
        r#"INSERT INTO scholar_observations(paper_id,source,contributors,topics,match_keys) VALUES
         ($1,'Import','[{"name":"M. Lee"}]','{Clouds}','{}'),
         ($1,'OpenAlex','[{"name":"M. Lee"}]','{Clouds}','{}'),
         ($2,'Import','[]','{clouds,Jets}','{}'),
         ($3,'Import','[]','{Unplaced}','{}')"#,
    )
    .bind(EARLY)
    .bind(JETS)
    .bind(DRAFT)
    .execute(pool)
    .await?;
    sqlx::query(
        "INSERT INTO scholar_citations(citing,cited,evidence) VALUES
         ($2,$1,'Reference 4'),($2,$3,'Outgoing'),($3,$2,'Incoming')",
    )
    .bind(EARLY)
    .bind(JETS)
    .bind(OTHER)
    .execute(pool)
    .await?;
    sqlx::query(
        "INSERT INTO scholar_citations(citing,cited,evidence)
         SELECT $1,id,'Out of scope' FROM scholar_papers WHERE title='Two hops'",
    )
    .bind(OTHER)
    .execute(pool)
    .await?;
    Ok(())
}

async fn view(db: &Store, filter: EvolutionFilter) -> Result<Value> {
    Ok(to_value(db.evolution(AUTHOR, filter).await?).unwrap())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn inventory_counts_unique_papers_and_history_keeps_context_separate(
    pool: PgPool,
) -> Result<()> {
    let db = Store::from_pool(pool.clone());
    let empty = to_value(db.inventory().await?).unwrap();
    assert_eq!(empty["papers"], 0);
    assert!(!empty["next_steps"].as_array().unwrap().is_empty());
    assert!(matches!(
        view(&db, Default::default()).await,
        Err(Error::NotFound)
    ));

    populate(&pool).await?;
    let inventory = to_value(db.inventory().await?).unwrap();
    for (field, count) in [
        ("papers", 6),
        ("dated", 5),
        ("with_doi", 1),
        ("with_byline", 1),
        ("with_topics", 3),
        ("profiles", 2),
        ("confirmed_papers", 5),
        ("citation_edges", 4),
    ] {
        assert_eq!(inventory[field], count, "{field}");
    }
    let full = view(&db, Default::default()).await?;
    assert_eq!(full, view(&db, Default::default()).await?);
    let coverage = &full["coverage"];
    assert_eq!(coverage["confirmed"], 4);
    assert_eq!(coverage["selected"], 4);
    assert_eq!(coverage["dated"], 3);
    assert_eq!(coverage["undated"], 1);
    assert_eq!(coverage["with_topics"], 3);
    assert_eq!(coverage["with_references"], 1);
    assert_eq!(coverage["scan_coverage"], "unknown");
    assert_eq!(full["years"].as_array().unwrap().len(), 2);
    assert_eq!(full["years"][0]["paper_ids"], json!([EARLY]));
    assert_eq!(full["years"][1]["paper_ids"], json!([JETS, WINDS]));
    assert_eq!(full["years"][1]["new_topics"], json!(["Jets"]));
    assert_eq!(full["undated_ids"], json!([DRAFT]));
    let sources = full["papers"][0]["topic_sources"].as_array().unwrap();
    assert_eq!(sources.len(), 2);
    for source in ["Import", "OpenAlex"] {
        assert!(sources.contains(&json!({"source":source, "topic":"Clouds"})));
    }
    assert_eq!(full["context"].as_array().unwrap().len(), 1);
    assert_eq!(full["context"][0]["id"], json!(OTHER));
    let edges = full["citations"].as_array().unwrap();
    assert_eq!(edges.len(), 3);
    for (citing, cited, evidence) in [
        (JETS, EARLY, "Reference 4"),
        (JETS, OTHER, "Outgoing"),
        (OTHER, JETS, "Incoming"),
    ] {
        assert!(edges.contains(&json!({"citing":citing,"cited":cited,"evidence":evidence})));
    }
    assert!(db.history(OTHER).await?.is_empty());
    assert!(db.history(AUTHOR).await?.is_empty());
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn filters_scope_first_appearances_and_recheck_confirmations(pool: PgPool) -> Result<()> {
    populate(&pool).await?;
    let db = Store::from_pool(pool);
    let filtered = view(
        &db,
        EvolutionFilter {
            topic: Some("  CLOUDS  ".into()),
            year_from: Some(2015),
            year_to: Some(2015),
            ..Default::default()
        },
    )
    .await?;
    assert_eq!(filtered["coverage"]["selected"], 1);
    assert_eq!(filtered["years"][0]["paper_ids"], json!([JETS]));
    assert_eq!(
        filtered["years"][0]["new_topics"],
        json!(["clouds", "Jets"])
    );
    assert_eq!(filtered["context"].as_array().unwrap().len(), 2);
    let seed = || EvolutionFilter {
        seed_ids: Some(vec![WINDS]),
        ..Default::default()
    };
    assert_eq!(
        view(&db, seed()).await?["years"][0]["paper_ids"],
        json!([WINDS])
    );
    db.decide(
        WINDS,
        AUTHOR,
        Decision {
            expected_revision: 1,
            status: Status::Unlinked,
            evidence: Some("Correction".into()),
        },
        "curator",
    )
    .await?;
    let cleared = view(&db, seed()).await?;
    assert_eq!(cleared["coverage"]["confirmed"], 3);
    assert_eq!(cleared["coverage"]["selected"], 0);
    for field in ["papers", "years", "context", "citations"] {
        assert_eq!(cleared[field], json!([]), "{field}");
    }
    assert!(!cleared["next_steps"].as_array().unwrap().is_empty());
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn paper_and_citation_pages_are_independent(pool: PgPool) -> Result<()> {
    populate(&pool).await?;
    // The second page of 2015 has a label first seen on the first page
    // of the same year, as well as a label already seen in 2010.
    sqlx::query(
        "INSERT INTO scholar_observations(paper_id,source,contributors,topics,match_keys)
         VALUES ($1,'Import','[]','{Clouds,Jets}','{}')",
    )
    .bind(WINDS)
    .execute(&pool)
    .await?;
    let db = Store::from_pool(pool);
    let full = view(&db, Default::default()).await?;
    let mut edges = vec![];
    for offset in 0..3 {
        let page = view(
            &db,
            EvolutionFilter {
                limit: Some(1),
                offset: 1,
                citation_limit: Some(1),
                citation_offset: offset,
                ..Default::default()
            },
        )
        .await?;
        assert_eq!(page["coverage"], full["coverage"]);
        assert_eq!(page["coverage"]["citation_edges"], 3);
        assert_eq!(page["papers"], json!([full["papers"][1]]));
        assert_eq!(page["years"][0]["new_topics"], json!(["Jets"]));
        assert_eq!(page["next_offset"], 2);
        assert_eq!(
            page["next_citation_offset"],
            json!((offset < 2).then_some(offset + 1))
        );
        assert_eq!(page["truncated"], true);
        let edge = &page["citations"][0];
        let context = page["context"].as_array().unwrap();
        if edge["cited"] == json!(EARLY) {
            assert!(context.is_empty());
        } else {
            assert_eq!(context.len(), 1);
            assert_eq!(context[0]["id"], json!(OTHER));
        }
        edges.push(edge.clone());
    }
    assert_eq!(json!(edges), full["citations"]);
    assert_eq!(full["truncated"], false);
    let single = |offset| EvolutionFilter {
        limit: Some(1),
        offset,
        ..Default::default()
    };
    let peer = view(&db, single(2)).await?;
    assert_eq!(peer["years"][0]["paper_ids"], json!([WINDS]));
    assert_eq!(peer["years"][0]["new_topics"], json!(["Jets"]));
    let last = view(&db, single(3)).await?;
    assert_eq!(last["undated_ids"], json!([DRAFT]));
    assert_eq!(last["years"], json!([]));
    assert!(last["next_offset"].is_null());
    assert_eq!(view(&db, single(i64::MAX)).await?["papers"], json!([]));
    Ok(())
}
