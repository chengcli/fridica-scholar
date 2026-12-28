//! Run with an isolated PostgreSQL server and a test role with CREATEDB.
#![cfg(feature = "server")]

use fridica_scholar::knowledge::{BylineDecision, Decision, Error, Result, Status, Store};
use serde_json::{json, Value};
use sqlx::PgPool;
use uuid::Uuid;

async fn profile(store: &Store, data: Value) -> Result<Uuid> {
    Ok(store
        .create_author(serde_json::from_value(data).unwrap(), "curator")
        .await?
        .id)
}

async fn paper(store: &Store, data: Value) -> Result<Uuid> {
    Ok(store
        .import(serde_json::from_value(data).unwrap(), "curator")
        .await?
        .id)
}

async fn link(store: &Store, paper: Uuid, author: Uuid, status: Status) -> Result<()> {
    let revision = store
        .paper(paper)
        .await?
        .authors
        .into_iter()
        .find(|link| link.id == author)
        .map_or(0, |link| link.revision);
    store
        .decide(
            paper,
            author,
            Decision {
                expected_revision: revision,
                status,
                evidence: Some("Byline".into()),
            },
            "curator",
        )
        .await?;
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn summaries_use_confirmed_links_and_preserve_undated_papers(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool);
    assert!(matches!(
        store.trajectory(Uuid::new_v4()).await,
        Err(Error::NotFound)
    ));
    let author = profile(&store, json!({"name":"A. Lee"})).await?;
    assert!(store.trajectory(author).await?.papers.is_empty());
    let coauthor = profile(&store, json!({"name":"B. Smith"})).await?;
    let namesake = profile(&store, json!({"name":"B. Smith"})).await?;
    let undated = paper(
        &store,
        json!({"title":"Draft","arxiv_id":"2501.12345","topics":["Unknown"]}),
    )
    .await?;
    let later = paper(
        &store,
        json!({
            "title":"Winds", "year":2025, "openalex_id":"W1234567890",
            "topics":["clouds","Gravity"]
        }),
    )
    .await?;
    let earlier = paper(
        &store,
        json!({
            "title":"Clouds", "year":2018, "doi":"10.1234/clouds",
            "topics":["Clouds"],"journal":"Example",
            "external":{"manager":"zotero","library":"local/test","key":"ABC","version":1}
        }),
    )
    .await?;
    let other = paper(
        &store,
        json!({
            "title":"Unconfirmed","year":2017,"doi":"10.1234/other","topics":["Gravity"]
        }),
    )
    .await?;
    for id in [undated, later, earlier] {
        link(&store, id, author, Status::Confirmed).await?;
    }
    for id in [earlier, later] {
        link(&store, id, coauthor, Status::Confirmed).await?;
    }
    link(&store, later, namesake, Status::Confirmed).await?;
    link(&store, earlier, namesake, Status::Suggested).await?;
    link(&store, other, author, Status::Suggested).await?;
    let history = store.trajectory(author).await?;
    assert_eq!(history.author.id, author);
    let ids: Vec<_> = history.papers.iter().map(|p| p.id).collect();
    assert_eq!(ids, [earlier, later, undated]);
    assert_eq!(history.papers[0].journal.as_deref(), Some("Example"));
    assert_eq!(history.papers[0].external_items[0].key, "ABC");
    assert!(history.papers[1].external_items.is_empty());
    assert_eq!(
        history.papers[1].openalex_id.as_deref(),
        Some("W1234567890")
    );
    assert_eq!(history.years.len(), 2);
    assert_eq!(history.years[0].year, 2018);
    assert_eq!(history.years[0].paper_ids, [earlier]);
    assert_eq!(history.years[0].new_topics, ["Clouds"]);
    assert_eq!(history.years[1].new_topics, ["Gravity"]);
    assert_eq!(history.collaborators.len(), 2);
    assert_eq!(history.collaborators[0].id, coauthor);
    assert_eq!(history.collaborators[0].count, 2);
    assert_eq!(history.collaborators[0].paper_ids, [earlier, later]);
    assert_eq!(history.collaborators[1].id, namesake);
    assert_eq!(history.collaborators[1].paper_ids, [later]);

    link(&store, earlier, author, Status::Unlinked).await?;
    link(&store, other, author, Status::Rejected).await?;
    let revised = store.trajectory(author).await?;
    assert_eq!(revised.papers.len(), 2);
    assert_eq!(revised.years.len(), 1);
    assert_eq!(revised.years[0].new_topics.len(), 2);
    assert!(revised.collaborators.iter().all(|c| c.paper_ids == [later]));
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn reported_affiliations_are_attributed_per_byline_and_separate_from_history(
    pool: PgPool,
) -> Result<()> {
    let store = Store::from_pool(pool);
    let author = profile(
        &store,
        json!({"name":"A. Lee","orcid":"0000-0002-1825-0097"}),
    )
    .await?;
    let affiliation = store
        .add_affiliation(
            author,
            serde_json::from_value(json!({
                "institution":"Documented University", "start_year":2019, "end_year":2022,
                "evidence":"CV"
            }))
            .unwrap(),
            "curator",
        )
        .await?;
    let work = paper(
        &store,
        json!({
            "title":"Winds", "year":2024, "doi":"10.1234/winds",
            "contributors":[
                {"name":"A. Lee", "orcid":"0000-0002-1694-233X","affiliations":["Other lab"]},
                {"name":"Lee, Angela", "orcid":"0000-0002-1825-0097","affiliations":["Reported lab"]}
            ]
        }),
    )
    .await?;
    let ambiguous = paper(
        &store,
        json!({
            "title":"Namesakes", "doi":"10.1234/namesakes",
            "contributors":[
                {"name":"A. Lee", "affiliations":["East"]},
                {"name":"A. Lee", "affiliations":["West"]}
            ]
        }),
    )
    .await?;
    for id in [work, ambiguous] {
        link(&store, id, author, Status::Confirmed).await?;
    }
    let history = store.trajectory(author).await?;
    assert_eq!(history.affiliations, [affiliation]);
    assert_eq!(history.papers[0].reported_affiliations, ["Reported lab"]);
    assert!(history.papers[1].reported_affiliations.is_empty());
    assert!(history.collaborators.is_empty());
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn reviewed_positions_disambiguate_affiliations_without_elimination(
    pool: PgPool,
) -> Result<()> {
    let store = Store::from_pool(pool);
    let first = profile(&store, json!({"name":"A. Lee"})).await?;
    let second = profile(
        &store,
        json!({"name":"A Lee","orcid":"0000-0002-1825-0097"}),
    )
    .await?;
    let work = paper(
        &store,
        json!({
            "title":"Shared", "doi":"10.1234/shared",
            "contributors":[
                {"name":"A. Lee","affiliations":["East"]},
                {"name":"A. Lee","affiliations":["West"]}
            ]
        }),
    )
    .await?;
    for author in [first, second] {
        link(&store, work, author, Status::Confirmed).await?;
    }
    let entries = store.bylines(work).await?;
    let decision = |id| BylineDecision {
        author_id: Some(id),
        expected_revision: 0,
        evidence: "Verified position".into(),
    };
    store
        .link_byline(entries[1].id, decision(first), "curator")
        .await?;
    assert_eq!(
        store.trajectory(first).await?.papers[0].reported_affiliations,
        ["West"]
    );
    assert!(store.trajectory(second).await?.papers[0]
        .reported_affiliations
        .is_empty());
    store
        .link_byline(entries[0].id, decision(second), "curator")
        .await?;
    assert_eq!(
        store.trajectory(second).await?.papers[0].reported_affiliations,
        ["East"]
    );

    // A different source has only one ambiguous byline. Its name alone
    // cannot supply an affiliation to either confirmed namesake.
    let mut copy = json!({
        "title":"Shared","doi":"10.1234/shared",
        "external":{"manager":"zotero","library":"local/test","key":"AB","version":1},
        "contributors":[{"name":"A. Lee","affiliations":["North"]}]
    });
    assert_eq!(paper(&store, copy.clone()).await?, work);
    assert_eq!(
        store.trajectory(first).await?.papers[0].reported_affiliations,
        ["West"]
    );
    copy["external"]["version"] = json!(2);
    copy["contributors"][0]["orcid"] = json!("0000-0002-1825-0097");
    assert_eq!(paper(&store, copy).await?, work);
    assert_eq!(
        store.trajectory(second).await?.papers[0].reported_affiliations,
        ["East", "North"]
    );
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn whole_history_survives_paging_limits_and_conflicting_bylines(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool.clone());
    let author = profile(&store, json!({"name":"A. Lee"})).await?;
    sqlx::query(
        "WITH created AS (
            INSERT INTO scholar_papers(id,title,year)
            SELECT gen_random_uuid(), 'Paper ' || i, 2024 FROM generate_series(1,501) i
            RETURNING id
         )
         INSERT INTO scholar_authorships(paper_id,author_id,status,revision)
         SELECT id,$1,'confirmed',1 FROM created",
    )
    .bind(author)
    .execute(&pool)
    .await?;
    sqlx::query(
        "INSERT INTO scholar_observations(paper_id,source,contributors,topics,match_keys)
         SELECT id, source, byline, ARRAY['Winds'], '{}' FROM scholar_papers
         CROSS JOIN (VALUES ('first', $1::jsonb), ('second', $2::jsonb)) AS copies(source, byline)
         WHERE title='Paper 1'",
    )
    .bind(json!([{"name":"A. Lee","openalex_id":"A1234567890","affiliations":["A"]}]))
    .bind(json!([{"name":"A. Lee","openalex_id":"A1234567891","affiliations":["B"]}]))
    .execute(&pool)
    .await?;
    let history = store.trajectory(author).await?;
    assert_eq!(history.papers.len(), 501);
    assert_eq!(history.years[0].paper_ids.len(), 501);
    assert_eq!(history.years[0].topics, ["Winds"]);
    let paper = history
        .papers
        .iter()
        .find(|p| p.title == "Paper 1")
        .unwrap();
    assert!(paper.reported_affiliations.is_empty());
    Ok(())
}
