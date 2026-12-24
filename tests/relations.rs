//! Run with DATABASE_URL pointing at a PostgreSQL test role with CREATEDB.
#![cfg(feature = "server")]

use fridica_scholar::knowledge::{
    Affiliation, AffiliationInput, CitationInput, Error, Result, Store,
};
use sqlx::PgPool;
use uuid::Uuid;

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn citations_preserve_direction_and_evidence(pool: PgPool) -> Result<()> {
    let citing = Uuid::new_v4();
    let cited = Uuid::new_v4();
    sqlx::query("INSERT INTO scholar_papers(id,title) VALUES ($1,'Winds'),($2,'Clouds')")
        .bind(citing)
        .bind(cited)
        .execute(&pool)
        .await?;
    let store = Store::from_pool(pool);
    let mut input = CitationInput {
        cited,
        evidence: "Reference 7".into(),
    };
    let (first, retry) = tokio::try_join!(
        store.add_citation(citing, input.clone(), "curator"),
        store.add_citation(citing, input.clone(), "curator")
    )?;
    assert_eq!(first, retry);
    assert_eq!((first.citing, first.cited), (citing, cited));
    assert_eq!(store.citations(citing).await?, [first]);
    assert_eq!(store.citations(cited).await?, [retry]);
    assert!(matches!(
        store.add_citation(cited, input.clone(), "curator").await,
        Err(Error::Invalid(_))
    ));
    assert!(matches!(
        store
            .add_citation(Uuid::new_v4(), input.clone(), "curator")
            .await,
        Err(Error::NotFound)
    ));
    input.evidence = "Reference 2".into();
    assert!(matches!(
        store.add_citation(citing, input.clone(), "curator").await,
        Err(Error::Conflict(_))
    ));
    input.evidence = " ".into();
    assert!(matches!(
        store.add_citation(citing, input, "curator").await,
        Err(Error::Invalid(_))
    ));
    let events = store.history(citing).await?;
    assert_eq!(events.len(), 1);
    assert_eq!(events[0]["details"]["evidence"], "Reference 7");
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn affiliations_preserve_history_and_reuse_institutions(pool: PgPool) -> Result<()> {
    let author = Uuid::new_v4();
    sqlx::query("INSERT INTO scholar_authors(id,name) VALUES ($1,'A. Lee')")
        .bind(author)
        .execute(&pool)
        .await?;
    let store = Store::from_pool(pool.clone());
    let mut input = AffiliationInput {
        institution: "University of Michigan".into(),
        ror: Some("https://ror.org/00jmfr291".into()),
        department: Some("Astronomy".into()),
        research_group: Some("Planetary Science".into()),
        start_year: 2020,
        end_year: Some(2022),
        evidence: "CV, page 1".into(),
    };
    let first = store
        .add_affiliation(author, input.clone(), "curator")
        .await?;
    input.ror = Some("00jmfr291".into());
    let retry = store
        .add_affiliation(author, input.clone(), "curator")
        .await?;
    assert_eq!(first, retry);
    assert_eq!(first.details, input);
    input.end_year = None;
    assert!(matches!(
        store
            .add_affiliation(author, input.clone(), "curator")
            .await,
        Err(Error::Conflict(_))
    ));
    input.institution = "Another university".into();
    assert!(matches!(
        store
            .add_affiliation(author, input.clone(), "curator")
            .await,
        Err(Error::Conflict(_))
    ));
    input.ror = None;
    input.department = None;
    input.research_group = None;
    input.start_year = 2023;
    let (current, retry) = tokio::try_join!(
        store.add_affiliation(author, input.clone(), "curator"),
        store.add_affiliation(author, input.clone(), "curator")
    )?;
    assert_eq!(current, retry);
    assert_eq!(store.affiliations(author).await?, [current, first.clone()]);
    input.end_year = Some(2021);
    assert!(matches!(
        store
            .add_affiliation(author, input.clone(), "curator")
            .await,
        Err(Error::Invalid(_))
    ));
    input.end_year = None;
    input.institution = "Should roll back".into();
    assert!(matches!(
        store
            .add_affiliation(Uuid::new_v4(), input, "curator")
            .await,
        Err(Error::NotFound)
    ));
    assert_eq!(
        sqlx::query_scalar::<_, i64>("SELECT count(*) FROM scholar_institutions")
            .fetch_one(&pool)
            .await?,
        2
    );
    let events = store.history(author).await?;
    assert_eq!(events.len(), 2);
    assert_eq!(events[0]["details"]["department"], "Astronomy");
    assert_eq!(
        serde_json::from_value::<Affiliation>(events[0]["details"].clone()).unwrap(),
        first
    );
    Ok(())
}
