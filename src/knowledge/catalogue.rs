//! A DOI reservation has no public metadata until a curator verifies it.
use super::{ingest::clean, publication_doi, Error, Result, Store};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{Postgres, Transaction};
use std::collections::{HashMap, HashSet};
use uuid::Uuid;

type Tx<'a> = Transaction<'a, Postgres>;

/// A publication title and identifiers assigned to the same serial.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct JournalInput {
    pub title: String,
    pub publisher: Option<String>,
    pub issn_l: String,
    #[serde(default)]
    pub issns: Vec<String>,
}

/// A complete curator replacement. The ORCIDs must resolve to existing
/// profiles, in the order verified by the curator.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ArticleInput {
    pub doi: String,
    pub title: String,
    pub year: Option<i32>,
    pub journal: Option<JournalInput>,
    #[serde(default)]
    pub author_orcids: Vec<String>,
    pub preprint_doi: Option<String>,
    #[serde(default)]
    pub citation_dois: Vec<String>,
    pub evidence: String,
    #[serde(default, skip_serializing)]
    pub expected_revision: i64,
}

fn doi(raw: &str) -> Result<String> {
    publication_doi(raw).ok_or_else(|| Error::Invalid("invalid DOI".into()))
}

// ISSN check digits use weights 8 through 2. The check digit 10 is printed as X.
pub(super) fn issn(value: &str) -> Result<String> {
    let invalid = || Error::Invalid("invalid ISSN".into());
    let raw = value.trim();
    let digits = raw.replace('-', "").to_ascii_uppercase();
    if !digits.is_ascii() || digits.len() != 8 || !digits[..7].bytes().all(|b| b.is_ascii_digit()) {
        return Err(invalid());
    }
    let sum: usize = digits[..7]
        .bytes()
        .enumerate()
        .map(|(i, b)| (8 - i) * usize::from(b - b'0'))
        .sum();
    if digits.as_bytes()[7] != b"0123456789X"[(11 - sum % 11) % 11] {
        return Err(invalid());
    }
    let canonical = format!("{}-{}", &digits[..4], &digits[4..]);
    if raw.len() != 8 && !canonical.eq_ignore_ascii_case(raw) {
        return Err(invalid());
    }
    Ok(canonical)
}

impl ArticleInput {
    fn normalize(&mut self) -> Result<()> {
        self.doi = doi(&self.doi)?;
        clean(&mut self.title, 32768, "title")?;
        clean(&mut self.evidence, 8192, "evidence")?;
        if self.year.is_some_and(|y| !(1..=9999).contains(&y)) || self.expected_revision < 0 {
            return Err(Error::Invalid(
                "invalid publication year or revision".into(),
            ));
        }
        if self.author_orcids.len() > 500 || self.citation_dois.len() > 5000 {
            return Err(Error::Invalid("too many authors or citations".into()));
        }
        let mut seen = HashSet::new();
        for raw in &mut self.author_orcids {
            *raw = super::authors::orcid(raw)?;
            if !seen.insert(raw.as_str()) {
                return Err(Error::Invalid("duplicate author ORCID".into()));
            }
        }
        for reference in self.preprint_doi.iter_mut().chain(&mut self.citation_dois) {
            *reference = doi(reference)?;
            if *reference == self.doi {
                return Err(Error::Invalid("article cannot refer to itself".into()));
            }
        }
        self.citation_dois.sort_unstable();
        self.citation_dois.dedup();
        if let Some(j) = &mut self.journal {
            clean(&mut j.title, 4096, "journal")?;
            if let Some(publisher) = &mut j.publisher {
                clean(publisher, 4096, "publisher")?;
            }
            if j.issns.len() > 64 {
                return Err(Error::Invalid("too many ISSN aliases".into()));
            }
            j.issn_l = issn(&j.issn_l)?;
            for alias in &mut j.issns {
                *alias = issn(alias)?;
            }
            j.issns.push(j.issn_l.clone());
            j.issns.sort_unstable();
            j.issns.dedup();
        }
        Ok(())
    }
}

/// Reserve identity only. Use a fresh statement snapshot after an insert
/// race without rewriting the existing row on every library import.
pub(super) async fn resolve(tx: &mut Tx<'_>, raw: &str) -> Result<Uuid> {
    let normalized = doi(raw)?;
    sqlx::query("INSERT INTO scholar_articles(doi) VALUES ($1) ON CONFLICT (doi) DO NOTHING")
        .bind(&normalized)
        .execute(&mut **tx)
        .await?;
    Ok(
        sqlx::query_scalar("SELECT id FROM scholar_articles WHERE doi=$1")
            .bind(normalized)
            .fetch_one(&mut **tx)
            .await?,
    )
}

/// An explicit preprint DOI can arrive after a publication has taken the
/// preferred DOI slot. Record the mapping even when the rest of the source
/// is an unchanged replay, which would otherwise produce no write.
pub(super) async fn record_preprint(
    tx: &mut sqlx::PgConnection,
    paper: Uuid,
    normalized: &str,
) -> Result<()> {
    let linked: bool = sqlx::query_scalar("SELECT scholar_bind_edition($1,$2)")
        .bind(paper)
        .bind(normalized)
        .fetch_one(tx)
        .await?;
    if !linked {
        return Err(Error::Conflict("DOI belongs to another work".into()));
    }
    Ok(())
}

async fn journal(tx: &mut Tx<'_>, input: &JournalInput) -> Result<Uuid> {
    sqlx::query(
        "INSERT INTO scholar_journals(issn_l,title,publisher)
         VALUES ($1,$2,$3) ON CONFLICT (issn_l) DO NOTHING",
    )
    .bind(&input.issn_l)
    .bind(&input.title)
    .bind(&input.publisher)
    .execute(&mut **tx)
    .await?;
    let id: Uuid = sqlx::query_scalar("SELECT id FROM scholar_journals WHERE issn_l=$1")
        .bind(&input.issn_l)
        .fetch_one(&mut **tx)
        .await?;
    sqlx::query(
        "INSERT INTO scholar_journal_issns(issn,journal_id)
         SELECT issn,$1 FROM unnest($2::text[]) AS t(issn) ORDER BY issn
         ON CONFLICT (issn) DO NOTHING",
    )
    .bind(id)
    .bind(&input.issns)
    .execute(&mut **tx)
    .await?;
    if sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT FROM scholar_journal_issns
                       WHERE issn=ANY($1) AND journal_id<>$2)",
    )
    .bind(&input.issns)
    .bind(id)
    .fetch_one(&mut **tx)
    .await?
    {
        return Err(Error::Conflict("ISSN belongs to another journal".into()));
    }
    Ok(id)
}

async fn profiles(tx: &mut Tx<'_>, orcids: &[String]) -> Result<Vec<Uuid>> {
    let ids: HashMap<String, Uuid> = sqlx::query_as(
        "SELECT orcid,id FROM scholar_authors
         WHERE orcid=ANY($1) AND redirect_to IS NULL ORDER BY id FOR SHARE",
    )
    .bind(orcids)
    .fetch_all(&mut **tx)
    .await?
    .into_iter()
    .collect();
    orcids
        .iter()
        .map(|key| {
            ids.get(key).copied().ok_or_else(|| {
                Error::Conflict("verify each ORCID on a person profile first".into())
            })
        })
        .collect()
}

async fn replace_facts(
    tx: &mut Tx<'_>,
    id: Uuid,
    input: &ArticleInput,
    authors: &[Uuid],
) -> Result<()> {
    let preprint = if let Some(raw) = &input.preprint_doi {
        let preprint = resolve(tx, raw).await?;
        if sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT FROM scholar_articles WHERE
                (id=$1 AND preprint_id IS NOT NULL) OR preprint_id=$2)",
        )
        .bind(preprint)
        .bind(id)
        .fetch_one(&mut **tx)
        .await?
        {
            return Err(Error::Conflict("conflicting preprint relationship".into()));
        }
        Some(preprint)
    } else {
        None
    };
    let serial = input.journal.as_ref();
    let journal_id = if let Some(j) = serial {
        Some(journal(tx, j).await?)
    } else {
        None
    };
    sqlx::query(
        "UPDATE scholar_articles SET title=$2, year=$3, journal_id=$4, journal_title=$5,
           publisher=$6, preprint_id=$7, revision=revision+1 WHERE id=$1",
    )
    .bind(id)
    .bind(&input.title)
    .bind(input.year)
    .bind(journal_id)
    .bind(serial.map(|j| &j.title))
    .bind(serial.and_then(|j| j.publisher.as_ref()))
    .bind(preprint)
    .execute(&mut **tx)
    .await?;
    sqlx::query("DELETE FROM scholar_article_authors WHERE article_id=$1")
        .bind(id)
        .execute(&mut **tx)
        .await?;
    sqlx::query(
        "INSERT INTO scholar_article_authors(article_id,author_id,verified_orcid,ordinal)
         SELECT $1,person,orcid,ord FROM unnest($2::uuid[],$3::text[])
         WITH ORDINALITY AS t(person,orcid,ord)",
    )
    .bind(id)
    .bind(authors)
    .bind(&input.author_orcids)
    .execute(&mut **tx)
    .await?;
    sqlx::query("DELETE FROM scholar_article_citations WHERE citing=$1")
        .bind(id)
        .execute(&mut **tx)
        .await?;
    sqlx::query(
        "INSERT INTO scholar_articles(doi) SELECT unnest($1::text[])
         ON CONFLICT (doi) DO NOTHING",
    )
    .bind(&input.citation_dois)
    .execute(&mut **tx)
    .await?;
    sqlx::query(
        "INSERT INTO scholar_article_citations(citing,cited)
         SELECT $1,id FROM scholar_articles WHERE doi=ANY($2)",
    )
    .bind(id)
    .bind(&input.citation_dois)
    .execute(&mut **tx)
    .await?;
    Ok(())
}

const LOOKUP: &str = "SELECT to_jsonb(c) FROM scholar_catalogue c WHERE c.doi=$1";

impl Store {
    /// Read only approved bibliographic facts, independent of library membership.
    pub async fn catalogue_article(&self, raw: &str) -> Result<Value> {
        sqlx::query_scalar(LOOKUP)
            .bind(doi(raw)?)
            .fetch_optional(&self.pool)
            .await?
            .ok_or(Error::NotFound)
    }

    /// The API must check the catalogue curator role before calling this method.
    pub async fn curate_article(&self, mut input: ArticleInput, actor: &str) -> Result<Value> {
        input.normalize()?;
        let mut tx = self.pool.begin().await?;
        // Serialize curator decisions covering several editions and journals.
        // Ordinary identifier lookups and library imports remain parallel.
        sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('scholar:catalogue:curate',0))")
            .execute(&mut *tx)
            .await?;
        let id = resolve(&mut tx, &input.doi).await?;
        let authors = profiles(&mut tx, &input.author_orcids).await?;
        let decision = json!({"input":input, "author_ids":authors});
        // An identity correction, including an undo, ends the replay window
        // even if the same people now hold the original ORCIDs again.
        let (revision, last): (i64, Option<Value>) = sqlx::query_as(
            "SELECT revision, (SELECT CASE WHEN action='article.curated' THEN details END
                FROM scholar_events WHERE entity_id=$1 ORDER BY id DESC LIMIT 1)
             FROM scholar_articles WHERE id=$1 FOR UPDATE",
        )
        .bind(id)
        .fetch_one(&mut *tx)
        .await?;
        if last.as_ref() != Some(&decision) {
            if revision != input.expected_revision {
                return Err(Error::Conflict(
                    "catalogue article changed, refresh before editing".into(),
                ));
            }
            replace_facts(&mut tx, id, &input, &authors).await?;
            sqlx::query(
                "INSERT INTO scholar_events(actor,action,entity_id,details)
                 VALUES ($1,'article.curated',$2,$3)",
            )
            .bind(actor)
            .bind(id)
            .bind(decision)
            .execute(&mut *tx)
            .await?;
        }
        let article = sqlx::query_scalar(LOOKUP)
            .bind(&input.doi)
            .fetch_one(&mut *tx)
            .await?;
        tx.commit().await?;
        Ok(article)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::knowledge::{CorrectionDecision, CorrectionRequest};
    use sqlx::{migrate::Migrate, PgPool};

    #[test]
    fn validate_serial_ids_and_relationships() {
        assert_eq!(issn(" 2434561x ").unwrap(), "2434-561X");
        assert_eq!(issn("0028-0836").unwrap(), "0028-0836");
        for bad in ["1234-5678", "002-80836", "2434561", "00280836-", "2000-00Ⅷ"] {
            assert!(issn(bad).is_err());
        }
        let mut input: ArticleInput = serde_json::from_value(json!({
            "doi":"10.1000/same", "title":"Title", "evidence":"Registry",
            "preprint_doi":"doi:10.1000/SAME"
        }))
        .unwrap();
        assert!(input.normalize().is_err());
        input.preprint_doi = None;
        input.author_orcids = vec!["0000000218250097".into(), "0000-0002-1825-0097".into()];
        assert!(input.normalize().is_err());
    }

    #[sqlx::test(migrations = false)]
    #[ignore = "requires PostgreSQL"]
    async fn upgrade_keeps_explicit_preprints_without_publishing_imports(
        pool: PgPool,
    ) -> Result<()> {
        let mut conn = pool.acquire().await?;
        conn.ensure_migrations_table().await?;
        for migration in sqlx::migrate!("./migrations").iter().take(5) {
            conn.apply(migration).await?;
        }
        drop(conn);
        let db = Store::from_pool(pool.clone());
        sqlx::raw_sql(
            "INSERT INTO scholar_papers(id,title) VALUES (gen_random_uuid(),'Private title');
             INSERT INTO scholar_paper_ids SELECT id,'doi','10.1234/p1' FROM scholar_papers;
             INSERT INTO scholar_paper_ids SELECT id,'arxiv','2501.12341' FROM scholar_papers;
             INSERT INTO scholar_events(actor,action,entity_id,details)
                 SELECT 'editor','paper.created',id,jsonb_build_object('doi','10.48550/arxiv.2501.12341')
                 FROM scholar_papers;",
        ).execute(&pool).await?;
        db.migrate().await?;
        let paper = |doi: &str| {
            serde_json::from_value(json!({
                "title":"Private title", "doi":doi, "arxiv_id":"2501.12342"
            }))
            .unwrap()
        };
        let work = db.import(paper("10.1234/p2"), "editor").await?;
        // A bare arXiv ID never creates a DOI slot on its own.
        assert_eq!(
            sqlx::query_scalar::<_, i64>("SELECT count(*) FROM scholar_articles WHERE paper_id=$1")
                .bind(work.id)
                .fetch_one(&pool)
                .await?,
            1
        );
        db.import(paper("10.48550/arxiv.2501.12342"), "editor")
            .await?;
        for i in [1, 2] {
            let published = format!("10.1234/p{i}");
            let editions: Vec<(Uuid, String)> = sqlx::query_as(
                "SELECT id,doi FROM scholar_articles WHERE paper_id=(
                   SELECT paper_id FROM scholar_paper_ids WHERE scheme='doi' AND value=$1)
                 ORDER BY doi",
            )
            .bind(&published)
            .fetch_all(&pool)
            .await?;
            assert_eq!(editions.len(), 2);
            assert_ne!(editions[0].0, editions[1].0);
            assert_eq!(editions[0].1, published);
            assert_eq!(editions[1].1, format!("10.48550/arxiv.2501.1234{i}"));
            assert!(matches!(
                db.catalogue_article(&published).await,
                Err(Error::NotFound)
            ));
        }
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn catalogue_replay_expires_after_a_merge_and_undo(pool: PgPool) -> Result<()> {
        let db = Store::from_pool(pool);
        let source = Uuid::new_v4();
        let target = Uuid::new_v4();
        let orcid = "0000-0002-1825-0097";
        for input in [
            json!({"id":source,"name":"A. Lee","orcid":orcid}),
            json!({"id":target,"name":"Ana Lee"}),
        ] {
            db.create_author(serde_json::from_value(input).unwrap(), "curator")
                .await?;
        }
        let doi = "10.1234/replay";
        let edit = |revision: i64| {
            serde_json::from_value(json!({
                "doi":doi,"title":"Winds","author_orcids":[orcid],
                "evidence":"Reviewed byline","expected_revision":revision
            }))
            .unwrap()
        };
        let correct = async |request: CorrectionRequest| -> Result<Value> {
            let preview = db.preview_correction(request.clone()).await?;
            db.apply_correction(
                CorrectionDecision {
                    request,
                    token: preview["token"].as_str().unwrap().into(),
                    evidence: "Verified registry owner".into(),
                },
                "curator",
            )
            .await
        };
        let article = db.curate_article(edit(0), "curator").await?;
        assert_eq!(db.curate_article(edit(0), "curator").await?, article);
        let clear_orcid = serde_json::from_value(json!({
            "name":"A. Lee","expected_revision":1,"orcid":null
        }))
        .unwrap();
        assert!(matches!(
            db.update_author(source, clear_orcid, "curator").await,
            Err(Error::Conflict(_))
        ));
        let merge = correct(CorrectionRequest::Merge { source, target }).await?;
        assert_eq!(
            db.catalogue_article(doi).await?["authors"][0]["id"],
            json!(target)
        );
        assert!(matches!(
            db.curate_article(edit(1), "curator").await,
            Err(Error::Conflict(_))
        ));
        correct(CorrectionRequest::Undo {
            correction_id: serde_json::from_value(merge["id"].clone()).unwrap(),
        })
        .await?;
        let restored = db.catalogue_article(doi).await?;
        assert_eq!(restored["authors"][0]["id"], json!(source));
        assert!(matches!(
            db.curate_article(edit(1), "curator").await,
            Err(Error::Conflict(_))
        ));
        let current = restored["revision"].as_i64().unwrap();
        db.curate_article(edit(current), "curator").await?;
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn concurrent_reservations_and_curator_conflicts(pool: PgPool) -> Result<()> {
        let db = Store::from_pool(pool.clone());
        async fn reserve(pool: &PgPool, raw: &str) -> Result<Uuid> {
            let mut tx = pool.begin().await?;
            let id = resolve(&mut tx, raw).await?;
            tx.commit().await?;
            Ok(id)
        }
        let (a, b) = tokio::try_join!(
            reserve(&pool, "10.1234/one"),
            reserve(&pool, "https://doi.org/10.1234/ONE")
        )?;
        assert_eq!(a, b);
        assert!(matches!(
            db.catalogue_article("10.1234/one").await,
            Err(Error::NotFound)
        ));

        let decision = |suffix: &str, issn_l: &str, issns: &[&str]| {
            serde_json::from_value::<ArticleInput>(json!({
                "doi":format!("10.1234/{suffix}"),"title":"Same title","year":2025,
                "journal":{"title":"Same journal name","issn_l":issn_l,"issns":issns},
                "author_orcids":["0000000218250097"],"preprint_doi":"10.48550/arXiv.2501.12345v2",
                "citation_dois":["10.1234/REF","10.1234/ref"],"evidence":"Reviewed registry entry"
            }))
            .unwrap()
        };
        let first = || decision("one", "00280836", &["1476-4687"]);
        assert!(matches!(
            db.curate_article(first(), "curator").await,
            Err(Error::Conflict(_))
        ));
        let profile = db
            .create_author(
                serde_json::from_value(json!({
                    "name":"A. Lee","orcid":"0000-0002-1825-0097"
                }))
                .unwrap(),
                "curator",
            )
            .await?;
        let article = db.curate_article(first(), "curator").await?;
        assert_eq!(article["id"], json!(a));
        assert_eq!(article["authors"][0]["id"], json!(profile.id));
        assert_eq!(
            article["journal"]["issns"],
            json!(["0028-0836", "1476-4687"])
        );
        assert_eq!(article["preprint_doi"], "10.48550/arxiv.2501.12345");
        assert_eq!(article["citation_dois"], json!(["10.1234/ref"]));
        assert!(article.get("evidence").is_none());
        assert_eq!(db.curate_article(first(), "curator").await?, article);
        assert_eq!(db.history(a).await?.len(), 1);
        let second = db
            .curate_article(decision("two", "0028-0836", &[]), "curator")
            .await?;
        assert_eq!(article["journal_id"], second["journal_id"]);
        assert!(matches!(
            db.curate_article(decision("three", "0036-8075", &["14764687"]), "curator")
                .await,
            Err(Error::Conflict(_))
        ));
        let other = db
            .curate_article(decision("three", "0036-8075", &[]), "curator")
            .await?;
        assert_ne!(article["journal_id"], other["journal_id"]);
        let mut edit = first();
        edit.title = "Updated title".into();
        assert!(matches!(
            db.curate_article(edit, "curator").await,
            Err(Error::Conflict(_))
        ));
        assert_eq!(db.catalogue_article("doi:10.1234/One").await?, article);
        Ok(())
    }
}
