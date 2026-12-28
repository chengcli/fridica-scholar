//! Use only an isolated PostgreSQL server with CREATEDB, as in tests/knowledge.rs.
#![cfg(feature = "server")]

use fridica_scholar::knowledge::{
    BylineDecision, CitationInput, Decision, Error, IntegrityReport, PaperInput, Result, Status,
    Store,
};
use serde_json::json;
use sqlx::{migrate::Migrate, PgPool};

#[sqlx::test(migrations = false)]
#[ignore = "requires PostgreSQL"]
async fn a_known_upgrade_preserves_the_old_domains_without_migrating_on_read(
    pool: PgPool,
) -> Result<()> {
    let mut conn = pool.acquire().await?;
    conn.ensure_migrations_table().await?;
    for migration in sqlx::migrate!("./migrations").iter().take(5) {
        conn.apply(migration).await?;
    }
    drop(conn);
    sqlx::raw_sql(r#"
        INSERT INTO scholar_papers(id,title) VALUES (gen_random_uuid(),'Historic work');
        INSERT INTO scholar_paper_ids SELECT id,'doi','10.1234/history' FROM scholar_papers;
        INSERT INTO scholar_authors(id,name,orcid)
            VALUES (gen_random_uuid(),'A. Lee','0000-0002-1825-0097');
        INSERT INTO scholar_authorships(paper_id,author_id,status,revision)
            SELECT p.id,a.id,'confirmed',1 FROM scholar_papers p CROSS JOIN scholar_authors a;
        INSERT INTO scholar_observations(paper_id,source,contributors,topics,match_keys)
            SELECT id,'Import','[{"name":"A. Lee"},{"name":"A. Lee"}]','{}','{}' FROM scholar_papers;
        UPDATE scholar_byline_entries SET author_id=(SELECT id FROM scholar_authors),
            revision=1,evidence='Checked position two' WHERE position=2;
    "#).execute(&pool).await?;

    let db = Store::from_pool(pool.clone());
    let before = db.integrity(None).await?;
    assert!(before.ok, "{:?}", before.findings);
    assert_eq!(before.schema, 5);
    assert_eq!(before.domains["provisional"].rows, 1);
    assert!(!before.domains.contains_key("articles"));
    assert_eq!(
        sqlx::query_scalar::<_, i64>("SELECT max(version) FROM _sqlx_migrations")
            .fetch_one(&pool)
            .await?,
        5
    );
    db.migrate().await?;
    let after = db.integrity(Some(&before)).await?;
    assert!(after.ok, "{after:?}");
    assert_eq!(after.domains["articles"].rows, 1);
    assert_eq!(after.domains["bylines"], before.domains["bylines"]);

    let mut truncated = before;
    truncated.domains.remove("decisions");
    assert!(matches!(
        db.integrity(Some(&truncated)).await,
        Err(Error::Invalid(_))
    ));
    sqlx::query("UPDATE _sqlx_migrations SET checksum='bad' WHERE version=1")
        .execute(&pool)
        .await?;
    assert!(matches!(db.integrity(None).await, Err(Error::Invalid(_))));
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn reimport_and_redacted_comparison_cover_links_evidence_and_citation_direction(
    pool: PgPool,
) -> Result<()> {
    let db = Store::from_pool(pool.clone());
    let orcid = "0000-0002-1825-0097";
    let person = db
        .create_author(
            serde_json::from_value(json!({"name":"A. Lee","orcid":orcid})).unwrap(),
            "editor",
        )
        .await?;
    let paper: PaperInput = serde_json::from_value(json!({
        "title":"Sensitive source", "doi":"10.1234/test", "contributors":[
            {"name":"A. Lee","orcid":orcid},{"name":"A. Lee"}
        ], "external":{"manager":"Zotero","library":"users/42","key":"PARENT42","version":3}
    }))
    .unwrap();
    let work = db.import(paper.clone(), "editor").await?;
    let cited = db
        .import(
            serde_json::from_value(json!({
                "title":"Earlier work", "doi":"10.1234/earlier"
            }))
            .unwrap(),
            "editor",
        )
        .await?;
    db.decide(
        work.id,
        person.id,
        Decision {
            status: Status::Confirmed,
            expected_revision: work.authors.first().map_or(0, |link| link.revision),
            evidence: Some("Personal correspondence".into()),
        },
        "editor",
    )
    .await?;
    let entry = db.bylines(work.id).await?.remove(0);
    db.link_byline(
        entry.id,
        BylineDecision {
            author_id: Some(person.id),
            expected_revision: entry.revision,
            evidence: "Original byline".into(),
        },
        "editor",
    )
    .await?;
    db.add_affiliation(
        person.id,
        serde_json::from_value(json!({
            "institution":"Example", "start_year":2010, "evidence":"Faculty record"
        }))
        .unwrap(),
        "editor",
    )
    .await?;
    db.add_citation(
        work.id,
        CitationInput {
            cited: cited.id,
            evidence: "Reference 8".into(),
        },
        "editor",
    )
    .await?;
    db.curate_article(
        serde_json::from_value(json!({
            "doi":"10.1234/test", "title":"Published title",
            "journal":{"title":"A Journal", "issn_l":"00280836"},
            "author_orcids":[orcid], "citation_dois":["10.1234/earlier"], "evidence":"Catalogue"
        }))
        .unwrap(),
        "editor",
    )
    .await?;

    let before = db.integrity(None).await?;
    assert!(before.ok, "{before:?}");
    let text = serde_json::to_string(&before).unwrap();
    for private in [
        "A. Lee",
        orcid,
        "PARENT42",
        "Sensitive source",
        "Personal correspondence",
        "Reference 8",
    ] {
        assert!(!text.contains(private));
    }
    let baseline: IntegrityReport = serde_json::from_str(&text).unwrap();
    db.import(paper, "sync").await?;
    assert_eq!(db.integrity(Some(&baseline)).await?, before);

    // Same counts and valid foreign keys, different facts.
    sqlx::raw_sql(
        "
        UPDATE scholar_citations SET (citing,cited)=(cited,citing);
        UPDATE scholar_affiliations SET evidence='New source';
        UPDATE scholar_authorships SET evidence='Different evidence';
    ",
    )
    .execute(&pool)
    .await?;
    let changed = db.integrity(Some(&baseline)).await?;
    assert!(!changed.ok);
    assert!(changed.findings.is_empty());
    assert_eq!(changed.changed, ["decisions", "affiliations", "citations"]);
    assert!(matches!(
        db.integrity(Some(&changed)).await,
        Err(Error::Invalid(_))
    ));

    // Structural problems are also visible without a baseline.
    sqlx::raw_sql(
        "
        UPDATE scholar_authors SET orcid='invalid';
        UPDATE scholar_byline_entries SET position=3 WHERE position=2;
        UPDATE scholar_articles SET paper_id=NULL WHERE doi='10.1234/test';
        UPDATE scholar_external_items SET version=version+1;
        UPDATE scholar_citations SET evidence=' ';
        UPDATE scholar_affiliations SET start_year=-1;
        DELETE FROM scholar_entity_ids WHERE kind='journal';
    ",
    )
    .execute(&pool)
    .await?;
    let damaged = db.integrity(None).await?;
    assert!(!damaged.ok);
    for check in [
        "canonical_identifier",
        "source_positions",
        "verified_position",
        "published_author",
        "doi_binding",
        "source_binding",
        "directed_citation",
        "affiliation",
        "catalogue_reservation",
    ] {
        assert!(
            damaged.findings.iter().any(|issue| issue.check == check),
            "{check} {damaged:?}"
        );
    }
    assert_eq!(
        damaged
            .findings
            .iter()
            .find(|f| f.check == "verified_position")
            .unwrap()
            .examples,
        [entry.id]
    );
    Ok(())
}

#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn merge_and_undo_match_audit_history(pool: PgPool) -> Result<()> {
    use fridica_scholar::knowledge::{CorrectionDecision, CorrectionRequest};
    let db = Store::from_pool(pool.clone());
    let profiles: Vec<uuid::Uuid> = sqlx::query_scalar(
        "INSERT INTO scholar_authors(id,name) VALUES (gen_random_uuid(),'A'),
         (gen_random_uuid(),'B') RETURNING id",
    )
    .fetch_all(&pool)
    .await?;
    let request = CorrectionRequest::Merge {
        source: profiles[0],
        target: profiles[1],
    };
    let apply = async |request: CorrectionRequest| {
        let preview = db.preview_correction(request.clone()).await?;
        db.apply_correction(
            CorrectionDecision {
                request,
                token: preview["token"].as_str().unwrap().into(),
                evidence: "Private curator decision".into(),
            },
            "editor",
        )
        .await
    };
    let correction = apply(request).await?;
    let merged = db.integrity(None).await?;
    assert!(merged.ok, "{merged:?}");
    assert_eq!(merged.domains["redirects"].rows, 1);
    apply(CorrectionRequest::Undo {
        correction_id: serde_json::from_value(correction["id"].clone()).unwrap(),
    })
    .await?;
    let reversed = db.integrity(None).await?;
    assert!(reversed.ok, "{reversed:?}");
    assert_eq!(reversed.domains["redirects"].rows, 0);
    assert_eq!(reversed.domains["corrections"].rows, 2);
    sqlx::query("DELETE FROM scholar_events WHERE action='identity.corrected' AND entity_id=$1")
        .bind(profiles[0])
        .execute(&pool)
        .await?;
    let damaged = db.integrity(None).await?;
    assert!(!damaged.ok);
    assert!(damaged
        .findings
        .iter()
        .any(|finding| finding.check == "correction_history" && finding.count == 2));
    Ok(())
}

#[cfg(feature = "cli")]
#[sqlx::test]
#[ignore = "requires PostgreSQL"]
async fn cli_emits_machine_readable_differences_with_a_failing_status(pool: PgPool) -> Result<()> {
    use sqlx::ConnectOptions;
    use std::process::Command;
    let command = || {
        let mut cli = Command::new(env!("CARGO_BIN_EXE_fridica-scholar"));
        cli.env(
            "SCHOLAR_DATABASE_URL",
            pool.connect_options().to_url_lossy().as_str(),
        )
        .args(["db", "integrity"]);
        cli
    };
    let baseline = command().output().unwrap();
    assert!(
        baseline.status.success(),
        "{}",
        String::from_utf8_lossy(&baseline.stderr)
    );
    let file = std::env::temp_dir().join(format!("integrity-{}.json", uuid::Uuid::new_v4()));
    std::fs::write(&file, baseline.stdout).unwrap();
    sqlx::raw_sql(
        "
        INSERT INTO scholar_authors(id,name)
        VALUES (gen_random_uuid(),'A'),(gen_random_uuid(),'B');
        UPDATE scholar_authors a SET redirect_to=(SELECT id FROM scholar_authors WHERE id<>a.id);
    ",
    )
    .execute(&pool)
    .await?;
    let checked = command().arg("--compare").arg(&file).output().unwrap();
    std::fs::remove_file(file).unwrap();
    assert_eq!(checked.status.code(), Some(1));
    let result: IntegrityReport = serde_json::from_slice(&checked.stdout).unwrap();
    assert!(!result.ok);
    assert!(result.changed.iter().any(|name| name == "profiles"));
    let cycles = result
        .findings
        .iter()
        .find(|f| f.check == "redirect_cycle")
        .unwrap();
    assert_eq!(cycles.count, 2);
    Ok(())
}
