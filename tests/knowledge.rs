//! With DATABASE_URL set to a test PostgreSQL server allowing CREATEDB, run
//! `cargo test --locked --test knowledge -- --ignored`. SQLx isolates each test.
#![cfg(feature = "server")]

use fridica_scholar::knowledge::{
    AuthorInput, AuthorUpdate, Decision, Error, ExternalItem, Filter, Match, PaperInput, Result,
    Status, Store,
};
use serde_json::json;
use sqlx::{migrate::Migrate, PgPool};
use uuid::Uuid;

fn paper(doi: &str) -> PaperInput {
    PaperInput {
        title: "Jupiter winds".into(),
        year: Some(2025),
        journal: None,
        doi: Some(doi.into()),
        arxiv_id: None,
        openalex_id: None,
        contributors: None,
        topics: None,
        bibcode: None,
        external: None,
    }
}

fn item(library: &str, collection: &str, tag: &str) -> ExternalItem {
    ExternalItem {
        manager: "Zotero".into(),
        library: library.into(),
        key: "ABC12345".into(),
        version: 1,
        modified_at: None,
        expected_revision: None,
        collections: vec![collection.into()],
        tags: vec![tag.into()],
    }
}

fn profile(name: &str) -> AuthorInput {
    AuthorInput {
        id: None,
        name: name.into(),
        orcid: None,
        openalex_id: None,
        aliases: vec![],
    }
}

fn decision(status: Status, expected_revision: i64) -> Decision {
    Decision {
        status,
        expected_revision,
        evidence: None,
    }
}

async fn ids(store: &Store, filter: Filter) -> Result<Vec<Uuid>> {
    Ok(store
        .papers(filter)
        .await?
        .into_iter()
        .map(|p| p.id)
        .collect())
}

#[sqlx::test(migrations = false)]
#[ignore = "requires PostgreSQL"]
async fn concurrent_imports_and_workers_survive_reconnect(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool.clone());
    store.migrate().await?;
    let mut input = paper("https://doi.org/10.1000/WINDS");
    input.external = Some(item("group:1", "C1", "read"));
    let mut retry = input.clone();
    retry.doi = Some("10.1000/winds".into());
    let (first, second) = tokio::try_join!(
        store.import(input.clone(), "client-a"),
        store.import(retry, "client-b")
    )?;
    assert_eq!(first.id, second.id);
    assert_eq!(first.external_items.len(), 1);
    assert_eq!(first.versions.len(), 1);
    assert_eq!(store.history(first.id).await?.len(), 1);

    let search = |word: &str| Filter {
        text: Some(word.into()),
        ..Filter::default()
    };
    assert!(ids(&store, search("winds")).await?.is_empty());
    let options = pool.connect_options();
    pool.close().await;
    let reopened = PgPool::connect_with((*options).clone()).await?;
    let store = Store::from_pool(reopened.clone());
    store.migrate().await?;
    let (a, b) = tokio::try_join!(store.index_pending(), store.index_pending())?;
    assert_eq!(a + b, 1);
    assert_eq!(ids(&store, search("winds")).await?, [first.id]);
    store.import(input.clone(), "retry").await?;
    assert_eq!(store.index_pending().await?, 0);
    assert_eq!(store.history(first.id).await?.len(), 1);

    input.title = "Jupiter clouds".into();
    input.external.as_mut().unwrap().version += 1;
    assert_eq!(store.import(input, "edit").await?.id, first.id);
    assert_eq!(store.index_pending().await?, 1);
    assert!(ids(&store, search("winds")).await?.is_empty());
    assert_eq!(ids(&store, search("clouds")).await?, [first.id]);
    reopened.close().await;
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn preprint_versions_and_publication_share_a_paper(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool);
    let mut draft = paper("10.48550/arXiv.2501.12345v1");
    draft.external = Some(item("user:1", "drafts", "read"));
    let first = store.import(draft.clone(), "reader").await?;
    assert_eq!(first.arxiv_id.as_deref(), Some("2501.12345"));
    assert_eq!(first.doi.as_deref(), Some("10.48550/arxiv.2501.12345"));
    let mut publication = paper("10.1000/winds");
    publication.title = "Published winds".into();
    publication.arxiv_id = Some("arXiv:2501.12345v2".into());
    publication.bibcode = Some("2025PSJ.....6..109S".into());
    publication.external = Some(item("group:1", "papers", "published"));
    let published = store.import(publication.clone(), "editor").await?;
    assert_eq!(published.id, first.id);
    assert_eq!(published.doi, publication.doi);
    assert_eq!(published.bibcode, publication.bibcode);
    assert_eq!(published.external_items.len(), 2);
    let mut preprints: Vec<_> = published
        .versions
        .iter()
        .filter(|v| v.kind == "preprint")
        .map(|v| v.identifier.as_str())
        .collect();
    preprints.sort_unstable();
    assert_eq!(preprints, ["2501.12345v1", "2501.12345v2"]);
    draft.external.as_mut().unwrap().version += 1;
    let replayed = store.import(draft, "reader").await?;
    assert_eq!(replayed.title, publication.title);
    assert_eq!(replayed.doi, publication.doi);
    assert_eq!(ids(&store, Filter::default()).await?, [first.id]);
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn same_item_can_gain_an_arxiv_doi_then_a_journal_doi(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool);
    let mut draft = paper("10.48550/arXiv.2501.12345v1");
    draft.external = Some(item("user:1", "papers", "read"));
    let mut bare = draft.clone();
    bare.doi = None;
    bare.arxiv_id = Some("2501.12345v1".into());
    let first = store.import(bare, "reader").await?;
    assert_eq!(first.doi, None);
    let preprint = store.import(draft.clone(), "reader").await?;
    assert_eq!(preprint.id, first.id);
    assert_eq!(preprint.doi.as_deref(), Some("10.48550/arxiv.2501.12345"));

    // The same native revision may be enriched without repeating the preprint ID.
    let mut journal = draft.clone();
    journal.doi = Some("10.1000/winds".into());
    let published = store.import(journal.clone(), "reader").await?;
    assert_eq!(published.id, first.id);
    assert_eq!(published.doi, journal.doi);
    assert_eq!(published.arxiv_id, first.arxiv_id);
    assert_eq!(published.versions.len(), 2);
    let events = store.history(first.id).await?.len();
    for input in [draft.clone(), journal] {
        let result = store.import(input, "reader").await?;
        assert_eq!(result.id, first.id);
        assert_eq!(result.doi, published.doi);
    }
    assert_eq!(store.history(first.id).await?.len(), events);
    let next = store
        .import(paper("10.48550/arXiv.2501.12345v2"), "reader")
        .await?;
    assert_eq!(next.id, first.id);
    assert_eq!(next.doi, published.doi);
    draft.external.as_mut().unwrap().version += 1;
    for doi in ["10.48550/arXiv.2501.54321", "10.1000/other"] {
        draft.doi = Some(doi.into());
        assert!(matches!(
            store.import(draft.clone(), "reader").await,
            Err(Error::Conflict(_))
        ));
    }
    let stored = store.paper(first.id).await?;
    assert_eq!(stored.doi, published.doi);
    assert_eq!(stored.arxiv_id, first.arxiv_id);
    assert_eq!(stored.versions.len(), 3);
    assert_eq!(ids(&store, Filter::default()).await?, [first.id]);
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn conflicting_item_versions_and_identifiers_are_atomic(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool);
    let mut input = paper("10.1000/one");
    input.external = Some(item("group:1", "papers", "read"));
    let first = store.import(input.clone(), "reader").await?;
    let other = store.import(paper("10.1000/two"), "reader").await?;
    assert_ne!(other.id, first.id);
    assert_eq!(store.index_pending().await?, 2);
    input.title = "Divergent edit".into();
    for version in [0, 1] {
        input.external.as_mut().unwrap().version = version;
        assert!(matches!(
            store.import(input.clone(), "reader").await,
            Err(Error::Conflict(_))
        ));
    }
    input.external.as_mut().unwrap().version = 2;
    for doi in ["10.1000/two", "10.1000/new"] {
        input.doi = Some(doi.into());
        assert!(matches!(
            store.import(input.clone(), "reader").await,
            Err(Error::Conflict(_))
        ));
    }
    let stored = store.paper(first.id).await?;
    assert_eq!(stored.title, first.title);
    assert_eq!(stored.external_items[0].version, 1);
    assert!(store.paper(other.id).await?.external_items.is_empty());
    assert_eq!(store.history(first.id).await?.len(), 1);
    assert_eq!(store.index_pending().await?, 0);
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn author_profile_retries_respect_orcid_and_namesakes(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool);
    let mut input = profile("J. Smith");
    input.id = Some(Uuid::new_v4());
    input.orcid = Some("https://orcid.org/0000-0002-1825-0097".into());
    input.aliases = vec!["Smith, J.".into(), " Smith, J. ".into()];
    let author = store.create_author(input.clone(), "curator").await?;
    assert_eq!(Some(author.id), input.id);
    assert_eq!(author.aliases, ["Smith, J."]);
    assert_eq!(author.orcid.as_deref(), Some("0000-0002-1825-0097"));
    input.orcid = Some("0000000218250097".into());
    assert_eq!(
        store.create_author(input.clone(), "retry").await?.id,
        author.id
    );
    input.id = None;
    assert_eq!(
        store.create_author(input.clone(), "retry").await?.id,
        author.id
    );
    let other = store.create_author(profile("J. Smith"), "curator").await?;
    assert_ne!(author.id, other.id);
    input.id = Some(other.id);
    assert!(matches!(
        store.create_author(input, "curator").await,
        Err(Error::Conflict(_))
    ));
    assert_eq!(store.authors().await?.len(), 2);
    assert_eq!(store.history(author.id).await?.len(), 1);
    let edit = || AuthorUpdate {
        expected_revision: author.revision,
        name: author.name.clone(),
        aliases: vec!["John Smith".into()],
        orcid: Some(author.orcid.clone()),
        openalex_id: None,
    };
    assert!(matches!(
        store.update_author(other.id, edit(), "curator").await,
        Err(Error::Conflict(_))
    ));
    assert!(store.author(other.id).await?.orcid.is_none());
    let updated = store.update_author(author.id, edit(), "curator").await?;
    assert_eq!(updated.id, author.id);
    assert_eq!(updated.orcid, author.orcid);
    assert_eq!(updated.aliases, ["John Smith"]);
    Ok(())
}

#[sqlx::test(migrations = false)]
#[ignore = "requires PostgreSQL"]
async fn p4_upgrade_backfills_each_source_position_without_inferring_identity(
    pool: PgPool,
) -> Result<()> {
    let mut conn = pool.acquire().await?;
    conn.ensure_migrations_table().await?;
    for migration in sqlx::migrate!("./migrations").iter().take(4) {
        conn.apply(migration).await?;
    }
    drop(conn);
    let id = Uuid::new_v4();
    sqlx::query("INSERT INTO scholar_papers(id,title) VALUES ($1,'Legacy')")
        .bind(id)
        .execute(&pool)
        .await?;
    let person = json!({"name":"J. Smith"});
    sqlx::query(
        "INSERT INTO scholar_observations(paper_id,source,contributors,topics,match_keys) VALUES
         ($1,'OpenAlex',$2,'{}','{}'), ($1,'Import',$3,'{}','{}'), ($1,'Empty','[]','{}','{}')",
    )
    .bind(id)
    .bind(json!([person]))
    .bind(json!([person, person]))
    .execute(&pool)
    .await?;
    let store = Store::from_pool(pool);
    store.migrate().await?;
    let entries = store.bylines(id).await?;
    assert_eq!(entries.len(), 3);
    let mut ids = std::collections::HashSet::new();
    for (entry, (source, position)) in
        entries
            .iter()
            .zip([("Import", 1), ("Import", 2), ("OpenAlex", 1)])
    {
        assert_eq!((entry.source.as_str(), entry.position), (source, position));
        assert!(ids.insert(entry.id));
        assert_eq!(entry.contributor.name, "J. Smith");
        assert!(entry.author_id.is_none() && entry.author_orcid.is_none());
    }
    assert!(store.authors().await?.is_empty());
    assert!(store.paper(id).await?.authors.is_empty());
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn byline_resync_preserves_only_unchanged_entries_and_reserves_their_ids(
    pool: PgPool,
) -> Result<()> {
    let store = Store::from_pool(pool);
    let mut original = paper("10.1000/credits");
    original.contributors = Some(
        serde_json::from_value(json!([
            {"name":"J. Smith","orcid":"0000-0002-1825-0097"}, {"name":"A. Lee"}
        ]))
        .unwrap(),
    );
    let id = store.import(original.clone(), "curator").await?.id;
    let first = store.bylines(id).await?;
    assert_eq!(first.len(), 2);
    assert_eq!(
        first[0].contributor.orcid.as_deref(),
        Some("0000-0002-1825-0097")
    );
    assert!(first[0].author_id.is_none() && first[0].author_orcid.is_none());
    assert!(store.authors().await?.is_empty());
    store.import(original.clone(), "curator").await?;
    let mut topics = paper("10.1000/credits");
    topics.topics = Some(vec!["Winds".into()]);
    store.import(topics, "curator").await?;
    let replay = store.bylines(id).await?;
    assert_eq!([replay[0].id, replay[1].id], [first[0].id, first[1].id]);

    let mut correction = original.clone();
    correction.contributors.as_mut().unwrap()[1].name = "B. Lee".into();
    store.import(correction, "curator").await?;
    let changed = store.bylines(id).await?;
    assert_eq!(changed.len(), 2);
    assert_eq!(changed[0].id, first[0].id);
    assert_ne!(changed[1].id, first[1].id);
    assert_eq!(changed[1].contributor.name, "B. Lee");
    store.import(original, "curator").await?;
    let restored = store.bylines(id).await?;
    assert_eq!(restored[0].id, first[0].id);
    assert_ne!(restored[1].id, first[1].id);
    assert_ne!(restored[1].id, changed[1].id);

    // Neither live nor retired entries can become a profile by reusing their UUID.
    let mut author = profile("A. Lee");
    for reserved in [id, first[1].id, restored[1].id] {
        author.id = Some(reserved);
        assert!(matches!(
            store.create_author(author.clone(), "curator").await,
            Err(Error::Conflict(_))
        ));
    }
    author.id = Some(Uuid::nil());
    assert!(matches!(
        store.create_author(author, "curator").await,
        Err(Error::Invalid(_))
    ));
    assert!(store.authors().await?.is_empty());
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn decisions_preserve_evidence_and_protect_human_corrections(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool);
    let p = store.import(paper("10.1000/one"), "reader").await?.id;
    let a = store.create_author(profile("River"), "reader").await?.id;
    let by_author = || Filter {
        author_ids: vec![a],
        ..Filter::default()
    };
    let mut suggestion = decision(Status::Suggested, 0);
    assert!(matches!(
        store.decide(p, a, suggestion.clone(), "bot").await,
        Err(Error::Invalid(_))
    ));
    suggestion.evidence = Some("Matching alias".into());
    store.decide(p, a, suggestion.clone(), "bot").await?;
    assert_eq!(
        store
            .decide(p, a, suggestion.clone(), "bot")
            .await?
            .revision,
        1
    );
    let mut different = suggestion.clone();
    different.evidence = Some("Different source".into());
    assert!(matches!(
        store.decide(p, a, different, "bot").await,
        Err(Error::Conflict(_))
    ));
    assert!(ids(&store, by_author()).await?.is_empty());
    let reject = decision(Status::Rejected, 1);
    store.decide(p, a, reject.clone(), "reader").await?;
    assert_eq!(store.decide(p, a, reject, "retry").await?.revision, 2);
    suggestion.expected_revision = 2;
    assert!(matches!(
        store.decide(p, a, suggestion, "bot").await,
        Err(Error::Conflict(_))
    ));
    assert!(ids(&store, by_author()).await?.is_empty());

    store
        .decide(p, a, decision(Status::Confirmed, 2), "editor")
        .await?;
    assert_eq!(ids(&store, by_author()).await?, [p]);
    store
        .decide(p, a, decision(Status::Unlinked, 3), "editor")
        .await?;
    assert!(matches!(
        store
            .decide(p, a, decision(Status::Confirmed, 2), "reader")
            .await,
        Err(Error::Conflict(_))
    ));
    assert!(ids(&store, by_author()).await?.is_empty());
    let record = store.paper(p).await?;
    assert_eq!(record.authors[0].status, Status::Unlinked);
    assert_eq!(record.authors[0].revision, 4);
    let history = store.history(p).await?;
    assert_eq!(history.len(), 5);
    assert_eq!(history[1]["actor"], "bot");
    assert_eq!(history[1]["details"]["evidence"], "Matching alias");
    assert_eq!(history[2]["details"]["link"]["status"], "rejected");
    assert_eq!(history[3]["details"]["link"]["status"], "confirmed");
    assert_eq!(history[4]["details"]["link"]["status"], "unlinked");
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn concurrent_first_decisions_allow_only_one_winner(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool);
    let p = store.import(paper("10.1000/one"), "reader").await?.id;
    let a = store.create_author(profile("River"), "reader").await?.id;
    let decisions = tokio::join!(
        store.decide(p, a, decision(Status::Confirmed, 0), "curator"),
        store.decide(p, a, decision(Status::Rejected, 0), "reader")
    );
    let winner = match decisions {
        (Ok(link), Err(Error::Conflict(_))) | (Err(Error::Conflict(_)), Ok(link)) => link,
        unexpected => panic!("unexpected decisions {unexpected:?}"),
    };
    assert_eq!(winner.revision, 1);
    assert_eq!(store.paper(p).await?.authors[0].status, winner.status);
    assert_eq!(store.history(p).await?.len(), 2);
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn joint_query_combines_confirmed_authors_year_and_one_library_copy(
    pool: PgPool,
) -> Result<()> {
    let store = Store::from_pool(pool);
    let a = store.create_author(profile("River"), "reader").await?.id;
    let b = store.create_author(profile("Sky"), "reader").await?.id;
    let mut both = paper("10.1000/joint");
    both.external = Some(item("user:1", "C1", "read"));
    let joint = store.import(both.clone(), "reader").await?.id;
    both.external = Some(item("group:1", "C2", "unread"));
    store.import(both, "reader").await?;
    let mut solo = paper("10.1000/solo");
    solo.year = Some(2024);
    let single = store.import(solo, "reader").await?.id;
    for (p, author) in [(joint, a), (joint, b), (single, a)] {
        store
            .decide(p, author, decision(Status::Confirmed, 0), "reader")
            .await?;
    }
    store
        .decide(single, b, decision(Status::Rejected, 0), "reader")
        .await?;
    let joint_filter = || Filter {
        author_ids: vec![a, b, a],
        ..Filter::default()
    };
    assert_eq!(ids(&store, joint_filter()).await?, [joint]);
    assert_eq!(
        ids(
            &store,
            Filter {
                mode: Match::Any,
                ..joint_filter()
            }
        )
        .await?,
        [joint, single]
    );
    let copy = || Filter {
        manager: Some("zotero".into()),
        library: Some("user:1".into()),
        collection: Some("C1".into()),
        tag: Some("read".into()),
        year_from: Some(2025),
        year_to: Some(2025),
        ..joint_filter()
    };
    assert_eq!(ids(&store, copy()).await?, [joint]);
    for negative in [
        Filter {
            tag: Some("unread".into()),
            ..copy()
        },
        Filter {
            collection: Some("C2".into()),
            ..copy()
        },
        Filter {
            library: Some("group:1".into()),
            ..copy()
        },
        Filter {
            year_from: None,
            year_to: Some(2024),
            ..copy()
        },
        Filter {
            year_from: Some(2026),
            year_to: None,
            ..copy()
        },
    ] {
        assert!(ids(&store, negative).await?.is_empty());
    }
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn offline_membership_changes_require_current_confirmation(pool: PgPool) -> Result<()> {
    let store = Store::from_pool(pool);
    let mut input = paper("10.1000/collection");
    let mut copy = item("local/user", "one", "review");
    copy.version = 0;
    input.external = Some(copy);
    let paper = store.import(input.clone(), "curator").await?;
    input.external.as_mut().unwrap().collections = vec!["two".into()];
    assert!(matches!(
        store.import(input.clone(), "curator").await,
        Err(Error::MembershipConflict(1))
    ));
    input.external.as_mut().unwrap().expected_revision = Some(1);
    for _ in 0..2 {
        let record = store.import(input.clone(), "curator").await?;
        assert_eq!(record.external_items[0].collections, ["two"]);
    }
    input.external.as_mut().unwrap().collections = vec!["three".into()];
    assert!(matches!(
        store.import(input.clone(), "curator").await,
        Err(Error::Conflict(_))
    ));
    input.external.as_mut().unwrap().expected_revision = Some(2);
    input.title = "Attempted title change".into();
    assert!(matches!(
        store.import(input, "curator").await,
        Err(Error::Conflict(_))
    ));
    assert_eq!(store.history(paper.id).await?.len(), 2);
    Ok(())
}
