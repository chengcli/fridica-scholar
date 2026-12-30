//! Curator-requested, bounded scans. An HTTP step owns at most one provider page.
//! A lost response can be retried with the same expected checkpoint number.
#[cfg(any(test, feature = "sdk"))]
use super::ingest;
use super::{discovery, openalex, Author, Error, PaperInput, Result, Store};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::{types::Json, PgConnection};
use uuid::Uuid;

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub struct ScanOptions {
    pub works_pages: usize,
    pub page_size: usize,
    pub bibliographies: usize,
    pub reference_limit: usize,
    pub year_from: Option<i32>,
    pub year_to: Option<i32>,
}

impl Default for ScanOptions {
    fn default() -> Self {
        Self {
            works_pages: 5,
            page_size: 50,
            bibliographies: 20,
            reference_limit: 50,
            year_from: None,
            year_to: None,
        }
    }
}

#[derive(Clone, Deserialize, Serialize, sqlx::FromRow)]
struct Seed {
    id: Uuid,
    doi: Option<String>,
    bibcode: Option<String>,
    revision: i64,
}

#[derive(Clone, Deserialize, Serialize)]
struct Progress {
    cursor: Option<String>,
    identity: Option<openalex::Identity>,
    pages: usize,
    seed: usize,
    failures: i32,
}

#[derive(sqlx::FromRow)]
struct Run {
    author_id: Uuid,
    author_revision: i64,
    seed_digest: String,
    options: Json<ScanOptions>,
    checkpoint: Json<Progress>,
    requests: i32,
    state: String,
    available: bool,
}

struct Claim {
    id: Uuid,
    lease: Uuid,
    author: Author,
    seeds: Vec<Seed>,
    dois: Vec<String>,
    run: Run,
}

#[cfg_attr(not(any(test, feature = "sdk")), allow(dead_code))]
enum Page {
    Works(openalex::Identity, Vec<PaperInput>, Option<String>),
    References(Vec<PaperInput>, bool),
    Skipped,
}

fn digest<T: Serialize + ?Sized>(value: &T) -> String {
    format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(value).expect("serializable scan record"))
    )
}

async fn seeds(conn: &mut PgConnection, author: Uuid, options: &ScanOptions) -> Result<Vec<Seed>> {
    Ok(sqlx::query_as(
        "SELECT r.id,r.doi,r.bibcode,l.revision
        FROM scholar_authorships l JOIN scholar_records r ON r.id=l.paper_id
        WHERE l.author_id=$1 AND l.status='confirmed'
        AND ($2::int IS NULL OR r.year >= $2) AND ($3::int IS NULL OR r.year <= $3)
        ORDER BY r.year DESC NULLS LAST,r.id",
    )
    .bind(author)
    .bind(options.year_from)
    .bind(options.year_to)
    .fetch_all(conn)
    .await?)
}

impl Run {
    fn step(&self) -> usize {
        self.checkpoint.pages + self.checkpoint.seed
    }
    fn stale(&self, author: &Author, seeds: &[Seed]) -> bool {
        self.author_revision != author.revision || self.seed_digest != digest(seeds)
    }
}

impl Claim {
    async fn fetch(&self) -> Result<Page> {
        let progress = &self.run.checkpoint;
        if let Some(cursor) = &progress.cursor {
            let (identity, works, next) = openalex::scan_page(
                &self.author,
                &self.dois,
                progress.identity.clone(),
                cursor,
                self.run.options.page_size,
            )
            .await?;
            return Ok(Page::Works(identity, works, next));
        }
        references(&self.seeds[progress.seed], self.run.options.reference_limit).await
    }
}

#[cfg(not(feature = "sdk"))]
async fn references(_: &Seed, _: usize) -> Result<Page> {
    Err(Error::Provider("ADS requires the SDK feature"))
}

#[cfg(feature = "sdk")]
async fn references(seed: &Seed, limit: usize) -> Result<Page> {
    let ads_error = |err: anyhow::Error| {
        // Only return a fixed message. ADS response details can echo identifiers.
        if err.to_string().starts_with("ADS daily request limit") {
            Error::Provider("ADS rate limit reached")
        } else {
            Error::Provider("ADS unavailable or record not found")
        }
    };
    let bibcode = if let Some(bib) = &seed.bibcode {
        bib.clone()
    } else if let Some(doi) = &seed.doi {
        let paper = crate::resolve(doi).await.map_err(ads_error)?;
        if !paper["doi"].as_array().is_some_and(|ids| {
            ids.iter()
                .any(|v| v.as_str().and_then(ingest::publication_doi).as_ref() == Some(doi))
        }) {
            return Err(Error::Conflict("ADS DOI mismatch".into()));
        }
        paper["bibcode"]
            .as_str()
            .ok_or(Error::Provider("ADS returned no bibcode"))?
            .to_owned()
    } else {
        return Ok(Page::Skipped);
    };
    if bibcode.len() != 19
        || !bibcode
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b".&+".contains(&b))
    {
        return Err(Error::Invalid("Invalid ADS seed bibcode".into()));
    }
    let result = crate::references(&bibcode, limit)
        .await
        .map_err(ads_error)?;
    ads_page(&result, limit)
}

#[cfg(any(feature = "sdk", test))]
fn ads_page(result: &Value, limit: usize) -> Result<Page> {
    let invalid = || Error::Provider("invalid ADS reference list");
    let docs = result["docs"].as_array().ok_or_else(invalid)?;
    let total = result["numFound"].as_u64().ok_or_else(invalid)? as usize;
    if docs.len() > limit || total < docs.len() {
        return Err(invalid());
    }
    let mut papers = Vec::new();
    let mut seen = std::collections::HashMap::new();
    for row in docs {
        let text = |key: &str| {
            row[key]
                .as_str()
                .or_else(|| row[key][0].as_str())
                .map(str::to_owned)
        };
        let mut paper = PaperInput {
            title: text("title").ok_or_else(invalid)?,
            doi: text("doi"),
            bibcode: text("bibcode"),
            arxiv_id: text("arxiv_id"),
            openalex_id: text("openalex_id"),
            year: text("year").and_then(|s| s.parse().ok()),
            journal: text("pub"),
            contributors: None,
            topics: None,
            external: None,
        };
        if row["doi"].as_array().is_some_and(|d| d.len() > 1) {
            return Err(Error::Conflict("Multiple DOIs on one ADS reference".into()));
        }
        paper.arxiv_id = ingest::normalize(&mut paper)?;
        let identifiers = (
            &paper.doi,
            &paper.arxiv_id,
            &paper.bibcode,
            &paper.openalex_id,
        );
        let signature = digest(&identifiers);
        for (scheme, value) in [
            &paper.doi,
            &paper.arxiv_id,
            &paper.bibcode,
            &paper.openalex_id,
        ]
        .into_iter()
        .enumerate()
        {
            if let Some(value) = value {
                if seen
                    .insert((scheme, value.clone()), signature.clone())
                    .is_some_and(|old| old != signature)
                {
                    return Err(Error::Conflict(
                        "Inconsistent identifiers on one ADS page".into(),
                    ));
                }
            }
        }
        papers.push(paper);
    }
    Ok(Page::References(papers, total > docs.len()))
}

impl Store {
    pub async fn start_scan(&self, author_id: Uuid, options: ScanOptions) -> Result<Value> {
        if options.works_pages > 5
            || options.bibliographies > 20
            || options.works_pages + options.bibliographies == 0
            || !(1..=50).contains(&options.page_size)
            || !(1..=50).contains(&options.reference_limit)
            || [options.year_from, options.year_to]
                .into_iter()
                .flatten()
                .any(|y| !(1..=9999).contains(&y))
            || options
                .year_from
                .zip(options.year_to)
                .is_some_and(|(a, b)| a > b)
        {
            return Err(Error::Invalid("Invalid discovery budget or years".into()));
        }
        let mut tx = self.pool.begin().await?;
        let author = discovery::locked_author(&mut tx, author_id).await?;
        let papers = seeds(&mut tx, author_id, &options).await?;
        let id = Uuid::new_v4();
        let progress = Progress {
            cursor: (options.works_pages > 0).then(|| "*".into()),
            identity: None,
            pages: 0,
            seed: 0,
            failures: 0,
        };
        let state = if progress.cursor.is_none() && papers.is_empty() {
            "complete"
        } else {
            "ready"
        };
        sqlx::query(
            "INSERT INTO scholar_discovery_runs(
                id,author_id,author_revision,seed_digest,options,checkpoint,state,seed_count)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8)",
        )
        .bind(id)
        .bind(author_id)
        .bind(author.revision)
        .bind(digest(&papers))
        .bind(Json(options))
        .bind(Json(progress))
        .bind(state)
        .bind(papers.len() as i32)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        self.scan(id).await
    }

    pub async fn scan(&self, id: Uuid) -> Result<Value> {
        let row = sqlx::query_scalar::<_, Value>(include_str!("scan_report.sql"))
            .bind(id)
            .fetch_optional(&self.pool)
            .await?;
        row.ok_or(Error::NotFound)
    }

    pub async fn cancel_scan(&self, id: Uuid) -> Result<Value> {
        sqlx::query("UPDATE scholar_discovery_runs SET state='cancelled',lease=NULL,expires_at=NULL,updated_at=now()
            WHERE id=$1 AND state IN ('ready','paused','running')")
            .bind(id)
            .execute(&self.pool).await?;
        self.scan(id).await
    }

    async fn claim_scan(&self, id: Uuid, step: usize) -> Result<Option<Claim>> {
        let mut tx = self.pool.begin().await?;
        let run: Run = sqlx::query_as(
            "SELECT *,coalesce(expires_at<=now(),true) AND coalesce(retry_at<=now(),true) AS available
            FROM scholar_discovery_runs WHERE id=$1 FOR UPDATE",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        if run.step() != step
            || !run.available
            || !matches!(run.state.as_str(), "ready" | "running" | "paused")
        {
            return Ok(None);
        }
        let author = discovery::locked_author(&mut tx, run.author_id).await?;
        let papers = seeds(&mut tx, author.id, &run.options).await?;
        let dois = discovery::seeds(&mut tx, author.id).await?;
        if run.stale(&author, &papers) {
            sqlx::query(
                "UPDATE scholar_discovery_runs SET state='stale',reason='profile_or_seeds_changed',
                lease=NULL,expires_at=NULL,updated_at=now() WHERE id=$1",
            )
            .bind(id)
            .execute(&mut *tx)
            .await?;
            tx.commit().await?;
            return Ok(None);
        }
        // Charge before network I/O, including worst-case identity lookups.
        let cost = if run.checkpoint.cursor.is_some() {
            if run.checkpoint.identity.is_some() {
                1
            } else if author.orcid.is_some() {
                2
            } else if author.openalex_id.is_some() {
                1
            } else {
                1 + dois.len() as i32
            }
        } else {
            let seed = &papers[run.checkpoint.seed];
            if seed.bibcode.is_some() {
                1
            } else if seed.doi.is_some() {
                2
            } else {
                0
            }
        };
        if run.requests + cost > 40 {
            sqlx::query("UPDATE scholar_discovery_runs SET state='paused',reason='budget',lease=NULL,expires_at=NULL,
                updated_at=now() WHERE id=$1").bind(id).execute(&mut *tx).await?;
            tx.commit().await?;
            return Ok(None);
        }
        let lease = Uuid::new_v4();
        sqlx::query("UPDATE scholar_discovery_runs SET state='running',requests=requests+$2,lease=$3,
            expires_at=now()+interval '90 seconds',reason=NULL,retry_at=NULL,updated_at=now() WHERE id=$1")
            .bind(id).bind(cost).bind(lease).execute(&mut *tx).await?;
        tx.commit().await?;
        Ok(Some(Claim {
            id,
            lease,
            run,
            author,
            seeds: papers,
            dois,
        }))
    }

    pub async fn advance_scan(&self, id: Uuid, step: usize) -> Result<Value> {
        let Some(claim) = self.claim_scan(id, step).await? else {
            return self.scan(id).await;
        };
        let page = tokio::time::timeout(std::time::Duration::from_secs(40), claim.fetch())
            .await
            .unwrap_or(Err(Error::Provider("provider timeout")));
        let outcome = match page {
            Ok(page) => self.commit_page(&claim, page).await,
            Err(err) => Err(err),
        };
        if let Err(err) = outcome {
            let (reason, stale) = match err {
                Error::Provider(msg) => (msg, false),
                Error::Invalid(_) => ("check provider configuration or record", false),
                Error::Conflict(_) => ("identity, checkpoint or seed conflict", true),
                other => return Err(other),
            };
            let failures = claim.run.checkpoint.failures + 1;
            sqlx::query(
                "UPDATE scholar_discovery_runs SET state=$3,reason=$4,lease=NULL,expires_at=NULL,
                checkpoint=jsonb_set(checkpoint,'{failures}',to_jsonb($5::int)),
                retry_at=now()+make_interval(secs=>$6),updated_at=now() WHERE id=$1 AND lease=$2",
            )
            .bind(id)
            .bind(claim.lease)
            .bind(if stale { "stale" } else { "paused" })
            .bind(reason)
            .bind(failures)
            .bind((5 << failures.min(6)) as f64)
            .execute(&self.pool)
            .await?;
        }
        self.scan(id).await
    }

    async fn commit_page(&self, claim: &Claim, page: Page) -> Result<()> {
        let mut tx = self.pool.begin().await?;
        let owned = sqlx::query_scalar::<_, Uuid>(
            "SELECT id FROM scholar_discovery_runs WHERE id=$1 AND lease=$2
            AND expires_at>clock_timestamp() FOR UPDATE",
        )
        .bind(claim.id)
        .bind(claim.lease)
        .fetch_optional(&mut *tx)
        .await?;
        if owned.is_none() {
            return Ok(());
        }
        discovery::lock_identities(&mut tx).await?;
        let author = discovery::locked_author(&mut tx, claim.author.id).await?;
        let run = &claim.run;
        if run.stale(&author, &seeds(&mut tx, author.id, &run.options).await?) {
            return Err(Error::Conflict("Changed discovery inputs".into()));
        }
        let mut checkpoint = run.checkpoint.0.clone();
        checkpoint.failures = 0;
        let page_id = Uuid::new_v4();
        let (op, subject, cursor, outcome, count, hash, records) = match page {
            Page::Works(identity, papers, next) => {
                let cursor = checkpoint
                    .cursor
                    .take()
                    .ok_or_else(|| Error::Conflict("Unexpected page".into()))?;
                if let Some(token) = &next {
                    if token == &cursor || sqlx::query_scalar::<_,bool>("SELECT EXISTS(SELECT FROM scholar_discovery_pages WHERE run_id=$1 AND operation='works' AND input_cursor=$2)")
                        .bind(claim.id).bind(token).fetch_one(&mut *tx).await? {
                        return Err(Error::Conflict("Repeated discovery cursor".into()));
                    }
                }
                let hash = digest(&papers);
                let n = papers.len();
                discovery::apply_page(&mut tx, &author, &claim.dois, identity.id.clone(), papers)
                    .await?;
                checkpoint.pages += 1;
                checkpoint.identity = Some(identity);
                let outcome = if next.is_none() {
                    "complete"
                } else if checkpoint.pages >= run.options.works_pages {
                    "capped"
                } else {
                    "partial"
                };
                if outcome == "partial" {
                    checkpoint.cursor = next;
                }
                ("works", author.id, cursor, outcome, n, hash, vec![])
            }
            refs => {
                let seed = &claim.seeds[checkpoint.seed];
                checkpoint.seed += 1;
                let (papers, outcome) = match refs {
                    Page::References(p, true) => (p, "partial"),
                    Page::References(p, false) => (p, "complete"),
                    _ => (vec![], "skipped"),
                };
                (
                    "references",
                    seed.id,
                    "first".into(),
                    outcome,
                    papers.len(),
                    digest(&papers),
                    papers,
                )
            }
        };
        sqlx::query(
            "INSERT INTO scholar_discovery_pages(id,run_id,operation,subject_id,input_cursor,
                response_digest,next_cursor,outcome,records)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
        )
        .bind(page_id)
        .bind(claim.id)
        .bind(op)
        .bind(subject)
        .bind(cursor)
        .bind(hash)
        .bind(&checkpoint.cursor)
        .bind(outcome)
        .bind(count as i32)
        .execute(&mut *tx)
        .await?;
        for (i, paper) in records.iter().enumerate() {
            let Some((scheme, key)) = [
                ("doi", &paper.doi),
                ("arxiv", &paper.arxiv_id),
                ("bibcode", &paper.bibcode),
                ("openalex", &paper.openalex_id),
            ]
            .into_iter()
            .find_map(|(s, k)| k.as_ref().map(|k| (s, k))) else {
                continue;
            };
            sqlx::query(
                "INSERT INTO scholar_reference_observations(
                    id,page_id,citing,scheme,identifier,record,position)
                VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(page_id,scheme,identifier) DO NOTHING",
            )
            .bind(Uuid::new_v4())
            .bind(page_id)
            .bind(subject)
            .bind(scheme)
            .bind(key)
            .bind(Json(paper))
            .bind((i + 1) as i32)
            .execute(&mut *tx)
            .await?;
        }
        let done = checkpoint.cursor.is_none()
            && checkpoint.seed >= run.options.bibliographies.min(claim.seeds.len());
        sqlx::query(
            "UPDATE scholar_discovery_runs SET state=$2,checkpoint=$3,
            lease=NULL,expires_at=NULL,updated_at=now()
            WHERE id=$1",
        )
        .bind(claim.id)
        .bind(if done { "complete" } else { "ready" })
        .bind(Json(checkpoint))
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::knowledge::{Decision, Status};
    use serde_json::json;
    use sqlx::PgPool;

    fn ads(count: u64) -> Value {
        json!({"numFound":count,"docs":[{"title":["Related paper"],"doi":["10.1234/REF"],"year":"2001"}]})
    }
    #[test]
    fn ads_normalizes_and_checks_coverage() {
        let Page::References(records, true) = ads_page(&ads(10), 1).unwrap() else {
            panic!()
        };
        assert_eq!(records[0].doi.as_deref(), Some("10.1234/ref"));
        assert!(ads_page(&ads(0), 1).is_err());
        assert!(ads_page(&ads(1), 0).is_err());
        let mut conflict = ads(2);
        conflict["docs"]
            .as_array_mut()
            .unwrap()
            .push(json!({"title":["Other"],"doi":["10.1234/ref"],"arxiv_id":"2501.12345"}));
        assert!(matches!(ads_page(&conflict, 2), Err(Error::Conflict(_))));
        let mut mixed = ads(1);
        mixed["docs"][0]["doi"] = json!(["10.1234/a", "10.1234/b"]);
        assert!(ads_page(&mixed, 1).is_err());
    }

    async fn run(db: &Store, n: usize) -> Result<Uuid> {
        let author = db
            .create_author(
                serde_json::from_value(json!({"name":"Alex Kim"})).unwrap(),
                "curator",
            )
            .await?;
        for i in 0..n {
            let paper = db
                .import(
                    serde_json::from_value(
                        json!({"title":format!("Seed {i}"),"doi":format!("10.1234/seed{i}")}),
                    )
                    .unwrap(),
                    "curator",
                )
                .await?;
            db.decide(
                paper.id,
                author.id,
                Decision {
                    status: Status::Confirmed,
                    expected_revision: 0,
                    evidence: None,
                },
                "curator",
            )
            .await?;
        }
        let report = db
            .start_scan(
                author.id,
                ScanOptions {
                    works_pages: 0,
                    ..Default::default()
                },
            )
            .await?;
        Ok(report["id"].as_str().unwrap().parse().unwrap())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn resume_and_resolve_without_confirming_citations(pool: PgPool) -> Result<()> {
        let db = Store::from_pool(pool);
        let id = run(&db, 3).await?;
        for i in 0..2 {
            let claim = db.claim_scan(id, i).await?.unwrap();
            assert!(db.claim_scan(id, i).await?.is_none());
            db.commit_page(&claim, ads_page(&ads(1 + i as u64), 1)?)
                .await?;
            db.commit_page(&claim, ads_page(&ads(1), 1)?).await?;
            assert!(db.claim_scan(id, i).await?.is_none());
        }
        let claim = db.claim_scan(id, 2).await?.unwrap();
        db.commit_page(&claim, Page::References(vec![], false))
            .await?;
        let summary = db.scan(id).await?;
        assert_eq!(summary["state"], "complete");
        assert_eq!(
            summary["coverage"],
            json!({"completed":2,"empty":1,"partial":1,"unscanned":0,"skipped":0,"failed":0})
        );
        let found = &summary["references"][0];
        assert_eq!(found["support"], 2);
        assert_eq!(found["resolution"], "missing");
        for _ in 0..2 {
            let saved = db
                .import(
                    serde_json::from_value(found["record"].clone()).unwrap(),
                    "curator",
                )
                .await?;
            let refreshed = db.scan(id).await?;
            let reference = &refreshed["references"][0];
            assert_eq!(reference["paper_id"], json!(saved.id));
            assert_eq!(reference["resolution"], "unconfirmed");
            assert_eq!(reference["sources"][0]["citation_confirmed"], false);
        }
        Ok(())
    }
    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn expiry_budget_staleness_and_cancel(pool: PgPool) -> Result<()> {
        let db = Store::from_pool(pool);
        let id = run(&db, 1).await?;
        let claim = db.claim_scan(id, 0).await?.unwrap();
        sqlx::query("UPDATE scholar_discovery_runs SET expires_at=now() WHERE id=$1")
            .bind(id)
            .execute(&db.pool)
            .await?;
        let next = db.claim_scan(id, 0).await?.unwrap();
        db.commit_page(&claim, Page::Skipped).await?;
        assert_eq!(db.scan(id).await?["requests"], 4);
        db.cancel_scan(id).await?;
        db.commit_page(&next, Page::Skipped).await?;
        assert_eq!(db.scan(id).await?["state"], "cancelled");
        assert_eq!(db.scan(id).await?["pages"], json!([]));
        sqlx::query("UPDATE scholar_discovery_runs SET state='ready', requests=39 WHERE id=$1")
            .bind(id)
            .execute(&db.pool)
            .await?;
        assert_eq!(db.advance_scan(id, 0).await?["reason"], "budget");
        sqlx::query("UPDATE scholar_authors SET revision=revision+1")
            .execute(&db.pool)
            .await?;
        assert_eq!(db.advance_scan(id, 0).await?["state"], "stale");
        Ok(())
    }
}
