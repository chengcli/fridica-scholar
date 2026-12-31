//! Curator-requested profile runs. A run is a saved plan for one person. Each
//! step leases the run, makes at most one provider request and commits one
//! task. A lost response is retried with the same step number.
use super::registry::{self, Fetched};
use super::{sections, sources, works};
use crate::knowledge::{discovery, Author, Error, Result, Store};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::{types::Json, PgConnection};
use std::time::Duration;
use uuid::Uuid;

const SOURCES: [(&str, i32); 3] = [("orcid", 10), ("openalex", 20), ("wikidata", 30)];
const PLAN: i32 = 90;
const LOOKUPS: i32 = 100;
const COMPARE: i32 = 1000;
/// Requests all runs together may make in a day.
const DAILY: i64 = 2000;

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub struct ProfileRunOptions {
    /// Registries to read: `orcid`, `openalex` and `wikidata`.
    pub sources: Vec<String>,
    /// The most provider requests this run may make.
    pub requests: i32,
    /// The most institution names to look up in ROR.
    pub institutions: usize,
}

impl Default for ProfileRunOptions {
    fn default() -> Self {
        Self {
            sources: SOURCES.iter().map(|s| s.0.to_owned()).collect(),
            requests: 20,
            institutions: 10,
        }
    }
}

#[derive(sqlx::FromRow)]
struct Run {
    author_id: Uuid,
    author_revision: i64,
    options: Json<ProfileRunOptions>,
    state: String,
    steps: i32,
    requests: i32,
    available: bool,
}

#[derive(sqlx::FromRow)]
struct Task {
    id: Uuid,
    seq: i32,
    subject: String,
    input: Json<Value>,
    attempts: i32,
}

struct Lease {
    run: Uuid,
    lease: Uuid,
    author: Author,
    options: ProfileRunOptions,
    task: Task,
}

fn network(subject: &str) -> bool {
    !matches!(subject, "plan" | "compare")
}

async fn plan(
    conn: &mut PgConnection,
    run: Uuid,
    seq: i32,
    kind: &str,
    subject: &str,
    input: &Value,
) -> Result<()> {
    let digest = format!(
        "{:x}",
        Sha256::digest(json!([subject, input]).to_string().as_bytes())
    );
    sqlx::query(
        "INSERT INTO scholar_profile_tasks(run_id,seq,kind,subject,input,input_digest)
         VALUES ($1,(SELECT greatest($2,coalesce(max(seq)+1,$2)) FROM scholar_profile_tasks
                     WHERE run_id=$1 AND seq>=$2 AND seq<$2+50),$3,$4,$5,$6)
         ON CONFLICT (run_id,input_digest) DO NOTHING",
    )
    .bind(run)
    .bind(seq)
    .bind(kind)
    .bind(subject)
    .bind(Json(input))
    .bind(digest)
    .execute(conn)
    .await?;
    Ok(())
}

impl Lease {
    async fn fetch(&self) -> Result<Fetched> {
        let input = &self.task.input.0;
        match self.task.subject.as_str() {
            "orcid" => registry::orcid(&self.author).await,
            "openalex" => registry::openalex(&self.author).await,
            "openalex:works" => registry::openalex_works(input).await,
            "wikidata" => registry::wikidata_search(&self.author).await,
            "wikidata:entity" => registry::wikidata_entity(&self.author, input).await,
            "wikidata:names" => registry::wikidata_names(input).await,
            "ror" => registry::ror(input).await,
            "ror:search" => registry::ror_search(input).await,
            // Planning and comparison read only the database.
            _ => Ok(Fetched::default()),
        }
    }
}

impl Store {
    /// Save a plan for one person. No request leaves the server yet.
    pub async fn start_profile_run(
        &self,
        author_id: Uuid,
        options: ProfileRunOptions,
    ) -> Result<Value> {
        let known = |s: &String| SOURCES.iter().any(|k| k.0 == s);
        let mut unique = options.sources.clone();
        unique.sort();
        unique.dedup();
        // No source at all only resolves institutions and compares what is saved.
        if unique.len() != options.sources.len()
            || !options.sources.iter().all(known)
            || !(1..=60).contains(&options.requests)
            || options.institutions > 25
        {
            return Err(Error::Invalid("Invalid profile sources or budget".into()));
        }
        let mut tx = self.pool.begin().await?;
        let author = discovery::locked_author(&mut tx, author_id).await?;
        super::removal::open(&mut tx, author_id).await?;
        if author.orcid.is_none() && author.openalex_id.is_none() {
            return Err(Error::Invalid(
                "verify an ORCID or OpenAlex ID on the profile before collecting".into(),
            ));
        }
        let id: Uuid = sqlx::query_scalar(
            "INSERT INTO scholar_profile_runs(author_id,author_revision,options,state)
             VALUES ($1,$2,$3,'ready') RETURNING id",
        )
        .bind(author_id)
        .bind(author.revision)
        .bind(Json(&options))
        .fetch_one(&mut *tx)
        .await
        .map_err(|err| match err.as_database_error() {
            Some(db) if db.is_unique_violation() => {
                Error::Conflict("a run for this person is already in progress".into())
            }
            _ => err.into(),
        })?;
        for (source, seq) in SOURCES {
            if options.sources.iter().any(|s| s == source) {
                plan(&mut tx, id, seq, "fetch", source, &json!({})).await?;
            }
        }
        plan(&mut tx, id, PLAN, "resolve", "plan", &json!({})).await?;
        plan(&mut tx, id, COMPARE, "compare", "compare", &json!({})).await?;
        sections::mark(&mut tx, author_id, "queued", None).await?;
        tx.commit().await?;
        self.profile_run(id).await
    }

    pub async fn profile_run(&self, id: Uuid) -> Result<Value> {
        sqlx::query_scalar(
            "SELECT jsonb_build_object('id',r.id,'author_id',r.author_id,'state',r.state,
                'reason',r.reason,'step',r.steps,'requests',r.requests,'tokens',r.tokens,
                'options',r.options,'retry_at',r.retry_at,'created_at',r.created_at,
                'updated_at',r.updated_at,
                'tasks',(SELECT coalesce(jsonb_agg(jsonb_build_object('seq',t.seq,
                        'kind',t.kind,'subject',t.subject,'state',t.state,
                        'attempts',t.attempts,'requests',t.requests,'outcome',t.outcome)
                        ORDER BY t.seq),'[]')
                    FROM scholar_profile_tasks t WHERE t.run_id=r.id))
             FROM scholar_profile_runs r WHERE r.id=$1",
        )
        .bind(id)
        .fetch_optional(&self.pool)
        .await?
        .ok_or(Error::NotFound)
    }

    pub async fn cancel_profile_run(&self, id: Uuid) -> Result<Value> {
        let mut tx = self.pool.begin().await?;
        let author: Option<Uuid> = sqlx::query_scalar(
            "UPDATE scholar_profile_runs SET state='cancelled',lease=NULL,expires_at=NULL,
                updated_at=now()
             WHERE id=$1 AND state IN ('ready','paused','running') RETURNING author_id",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some(author) = author {
            restore(&mut tx, author).await?;
        }
        tx.commit().await?;
        self.profile_run(id).await
    }

    async fn claim_profile_run(&self, id: Uuid, step: i32) -> Result<Option<Lease>> {
        let mut tx = self.pool.begin().await?;
        let run: Run = sqlx::query_as(
            "SELECT author_id,author_revision,options,state,steps,requests,
                coalesce(expires_at<=now(),true) AND coalesce(retry_at<=now(),true) AS available
             FROM scholar_profile_runs WHERE id=$1 FOR UPDATE",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        if run.steps != step
            || !run.available
            || !matches!(run.state.as_str(), "ready" | "running" | "paused")
        {
            return Ok(None);
        }
        let stop = |state: &'static str, reason: &'static str, wait: i32| {
            sqlx::query(
                "UPDATE scholar_profile_runs SET state=$2,reason=$3,lease=NULL,expires_at=NULL,
                    retry_at=CASE WHEN $4>0 THEN now()+make_interval(secs=>$4) END,
                    updated_at=now() WHERE id=$1",
            )
            .bind(id)
            .bind(state)
            .bind(reason)
            .bind(wait)
        };
        // A merge retires the profile. A changed identifier changes what to ask.
        let author = match discovery::locked_author(&mut tx, run.author_id).await {
            Ok(author) if author.revision == run.author_revision => author,
            Ok(_) | Err(Error::NotFound) => {
                stop("stale", "profile_changed", 0)
                    .execute(&mut *tx)
                    .await?;
                restore(&mut tx, run.author_id).await?;
                tx.commit().await?;
                return Ok(None);
            }
            Err(other) => return Err(other),
        };
        let task: Option<Task> = sqlx::query_as(
            "SELECT id,seq,subject,input,attempts FROM scholar_profile_tasks
             WHERE run_id=$1 AND state='pending' ORDER BY seq LIMIT 1",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?;
        let Some(task) = task else {
            stop("complete", "nothing left to do", 0)
                .execute(&mut *tx)
                .await?;
            tx.commit().await?;
            return Ok(None);
        };
        // Charge before network I/O.
        let cost = i32::from(network(&task.subject));
        let today: i64 = sqlx::query_scalar(
            "SELECT coalesce(sum(t.requests),0)::bigint FROM scholar_profile_tasks t
             JOIN scholar_profile_runs r ON r.id=t.run_id
             WHERE r.updated_at > now() - interval '1 day'",
        )
        .fetch_one(&mut *tx)
        .await?;
        let held = if run.requests + cost > run.options.requests {
            Some(("budget", 0))
        } else if cost > 0 && today >= DAILY {
            Some(("daily budget", 3600))
        } else {
            None
        };
        if let Some((reason, wait)) = held {
            stop("paused", reason, wait).execute(&mut *tx).await?;
            sections::mark(&mut tx, author.id, "blocked", Some("request budget used")).await?;
            tx.commit().await?;
            return Ok(None);
        }
        let lease = Uuid::new_v4();
        sqlx::query(
            "UPDATE scholar_profile_runs SET state='running',requests=requests+$2,lease=$3,
                expires_at=now()+interval '90 seconds',reason=NULL,retry_at=NULL,updated_at=now()
             WHERE id=$1",
        )
        .bind(id)
        .bind(cost)
        .bind(lease)
        .execute(&mut *tx)
        .await?;
        sqlx::query(
            "UPDATE scholar_profile_tasks SET attempts=attempts+1,requests=requests+$2 WHERE id=$1",
        )
        .bind(task.id)
        .bind(cost)
        .execute(&mut *tx)
        .await?;
        sections::mark(&mut tx, author.id, "collecting", None).await?;
        tx.commit().await?;
        Ok(Some(Lease {
            run: id,
            lease,
            author,
            options: run.options.0,
            task,
        }))
    }

    /// Run the next task when `step` is the number of tasks already finished.
    /// Any other number returns the current state without doing anything.
    pub async fn advance_profile_run(&self, id: Uuid, step: i32, actor: &str) -> Result<Value> {
        let Some(lease) = self.claim_profile_run(id, step).await? else {
            return self.profile_run(id).await;
        };
        let fetched = tokio::time::timeout(Duration::from_secs(40), lease.fetch())
            .await
            .unwrap_or(Err(Error::Provider("provider timeout")));
        self.finish_profile_task(&lease, fetched, actor).await?;
        self.profile_run(id).await
    }

    async fn finish_profile_task(
        &self,
        lease: &Lease,
        fetched: Result<Fetched>,
        actor: &str,
    ) -> Result<()> {
        let outcome = match fetched {
            Ok(fetched) => self.commit_profile_task(lease, fetched, actor).await,
            Err(err) => Err(err),
        };
        let (reason, verdict) = match outcome {
            Ok(()) => return Ok(()),
            // A provider that keeps failing stops holding up the other sources.
            // A rate limit is a request to slow down, so it gets more patience.
            Err(Error::Provider(msg))
                if lease.task.attempts + 1 >= if msg == registry::LIMITED { 6 } else { 3 } =>
            {
                (msg.to_owned(), "failed")
            }
            Err(Error::Provider(msg)) => (msg.to_owned(), "retry"),
            // A missing key or an unusable record is not worth retrying.
            Err(Error::Invalid(msg)) => (msg, "skipped"),
            Err(Error::Conflict(msg)) => (msg, "held"),
            Err(other) => return Err(other),
        };
        let mut tx = self.pool.begin().await?;
        let owned = sqlx::query_scalar::<_, Uuid>(
            "SELECT id FROM scholar_profile_runs WHERE id=$1 AND lease=$2 FOR UPDATE",
        )
        .bind(lease.run)
        .bind(lease.lease)
        .fetch_optional(&mut *tx)
        .await?;
        if owned.is_none() {
            return Ok(());
        }
        if matches!(verdict, "failed" | "skipped") {
            let key = if verdict == "failed" {
                "failed"
            } else {
                "skipped"
            };
            close(&mut tx, lease, verdict, &json!({ key: reason }), false).await?;
        } else {
            let wait = if verdict == "held" {
                300
            } else if reason == registry::LIMITED {
                30 << lease.task.attempts.min(4)
            } else {
                5 << lease.task.attempts.min(6)
            };
            sqlx::query(
                "UPDATE scholar_profile_runs SET state='paused',reason=$2,lease=NULL,
                    expires_at=NULL,retry_at=now()+make_interval(secs=>$3),updated_at=now()
                 WHERE id=$1",
            )
            .bind(lease.run)
            .bind(&reason)
            .bind(wait)
            .execute(&mut *tx)
            .await?;
            sections::mark(&mut tx, lease.author.id, "blocked", Some(&reason)).await?;
        }
        tx.commit().await?;
        Ok(())
    }

    async fn commit_profile_task(
        &self,
        lease: &Lease,
        fetched: Fetched,
        actor: &str,
    ) -> Result<()> {
        let mut tx = self.pool.begin().await?;
        let owned = sqlx::query_scalar::<_, Uuid>(
            "SELECT id FROM scholar_profile_runs WHERE id=$1 AND lease=$2 FOR UPDATE",
        )
        .bind(lease.run)
        .bind(lease.lease)
        .fetch_optional(&mut *tx)
        .await?;
        if owned.is_none() {
            // Another worker took over after this lease expired.
            return Ok(());
        }
        sources::curator(&mut tx).await?;
        // Serialize with a merge, a split and a curator decision.
        let author = discovery::locked_author(&mut tx, lease.author.id).await?;
        if author.revision != lease.author.revision {
            return Err(Error::Conflict(
                "the profile changed during the step".into(),
            ));
        }
        let mut note = fetched.note;
        for (organization, queried) in &fetched.organizations {
            sources::adopt(&mut tx, organization, queried.as_deref()).await?;
        }
        let (mut saved, mut discarded) = (0, 0);
        for record in fetched.records {
            let (kept, dropped) = sources::save(&mut tx, author.id, record).await?;
            saved += kept;
            discarded += dropped;
        }
        if saved + discarded > 0 {
            note["saved"] = json!(saved);
            note["discarded"] = json!(discarded);
        }
        if let Some((locator, listed)) = fetched.works {
            // Only a source this person already holds can list their works.
            let source: Option<Uuid> = sqlx::query_scalar(
                "SELECT id FROM scholar_profile_sources
                 WHERE author_id=$1 AND locator=$2 AND binding NOT IN ('unbound','rejected')",
            )
            .bind(author.id)
            .bind(&locator)
            .fetch_optional(&mut *tx)
            .await?;
            if let Some(source) = source {
                note["works"] = works::replace(&mut tx, source, listed).await?;
            }
        }
        for (i, next) in fetched.follow.iter().enumerate() {
            let seq = lease.task.seq + 1 + i as i32;
            let kind = if next.subject.starts_with("ror") {
                "resolve"
            } else {
                "fetch"
            };
            let mut input = next.input.clone();
            if next.subject == "openalex:works" && input["since"].is_null() {
                // The database clock dates every entry, so it also dates the list.
                let now: String = sqlx::query_scalar("SELECT now()::text")
                    .fetch_one(&mut *tx)
                    .await?;
                input["since"] = json!(now);
            }
            plan(&mut tx, lease.run, seq, kind, next.subject, &input).await?;
        }
        let mut done = false;
        match lease.task.subject.as_str() {
            "plan" => {
                // Ask the registry only about names nothing saved can resolve.
                let missing = sources::resolve(&mut tx, author.id, false).await?;
                let asked = missing.len().min(lease.options.institutions);
                for (name, country) in missing.iter().take(asked) {
                    let input = json!({"name":name,"country":country});
                    plan(&mut tx, lease.run, LOOKUPS, "resolve", "ror", &input).await?;
                }
                note = json!({"unresolved": missing.len(), "lookups": asked});
            }
            "compare" => {
                // A name the registry could not settle stays provisional.
                sources::resolve(&mut tx, author.id, true).await?;
                note = sources::reconcile(&mut tx, &author, actor, true).await?;
                done = true;
            }
            _ => {}
        }
        let state = if note.get("skipped").is_some() {
            "skipped"
        } else {
            "done"
        };
        close(&mut tx, lease, state, &note, done).await?;
        tx.commit().await?;
        Ok(())
    }

    /// Everyone with a profile in progress, for the processing dashboard.
    pub async fn profile_queue(&self) -> Result<Value> {
        Ok(sqlx::query_scalar(
            "SELECT coalesce(jsonb_agg(x.item ORDER BY x.waiting DESC,x.name,x.id),'[]') FROM (
                SELECT a.id,a.name,
                    (SELECT count(*) FROM scholar_positions p WHERE p.author_id=a.id
                        AND p.status IN ('reported','corroborated','conflicting'))
                  + (SELECT count(*) FROM scholar_person_ids i WHERE i.author_id=a.id
                        AND i.status IN ('reported','corroborated','conflicting')) AS waiting,
                    jsonb_build_object('author',jsonb_build_object('id',a.id,'name',a.name,
                            'orcid',a.orcid),
                        'sections',(SELECT jsonb_object_agg(s.section,s.state)
                            FROM scholar_profile_sections s WHERE s.author_id=a.id),
                        'waiting',jsonb_build_object(
                            'corroborated',(SELECT count(*) FROM scholar_positions p
                                WHERE p.author_id=a.id AND p.status='corroborated'),
                            'reported',(SELECT count(*) FROM scholar_positions p
                                WHERE p.author_id=a.id AND p.status='reported'),
                            'conflicting',(SELECT count(*) FROM scholar_positions p
                                WHERE p.author_id=a.id AND p.status='conflicting'),
                            'identifiers',(SELECT count(*) FROM scholar_person_ids i
                                WHERE i.author_id=a.id
                                  AND i.status IN ('reported','corroborated','conflicting'))),
                        'run',(SELECT jsonb_build_object('id',r.id,'state',r.state,
                                'reason',r.reason,'step',r.steps,'requests',r.requests,
                                'updated_at',r.updated_at)
                            FROM scholar_profile_runs r WHERE r.author_id=a.id
                            ORDER BY r.created_at DESC,r.id LIMIT 1)) AS item
                FROM scholar_authors a
                WHERE a.redirect_to IS NULL AND (
                    EXISTS (SELECT FROM scholar_profile_sections s WHERE s.author_id=a.id)
                    OR EXISTS (SELECT FROM scholar_profile_runs r WHERE r.author_id=a.id))
             ) x",
        )
        .fetch_one(&self.pool)
        .await?)
    }
}

/// Finish one task and count the step. The compare task completes the run.
async fn close(
    conn: &mut PgConnection,
    lease: &Lease,
    state: &str,
    outcome: &Value,
    done: bool,
) -> Result<()> {
    sqlx::query(
        "UPDATE scholar_profile_tasks SET state=$2,outcome=$3,finished_at=now() WHERE id=$1",
    )
    .bind(lease.task.id)
    .bind(state)
    .bind(Json(outcome))
    .execute(&mut *conn)
    .await?;
    sqlx::query(
        "UPDATE scholar_profile_runs SET steps=steps+1,lease=NULL,expires_at=NULL,
            state=CASE WHEN $2 THEN 'complete' ELSE 'ready' END,updated_at=now() WHERE id=$1",
    )
    .bind(lease.run)
    .bind(done)
    .execute(conn)
    .await?;
    Ok(())
}

/// Put the progress back to what the saved facts say after a run stops early.
async fn restore(conn: &mut PgConnection, author: Uuid) -> Result<()> {
    match discovery::locked_author(conn, author).await {
        Ok(author) => sources::evaluate(conn, &author, None, false).await,
        // A retired profile shows no progress of its own.
        Err(Error::NotFound) => Ok(()),
        Err(other) => Err(other),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::knowledge::AuthorInput;
    use sqlx::PgPool;

    async fn person(db: &Store) -> Result<Uuid> {
        Ok(db
            .create_author(
                serde_json::from_value::<AuthorInput>(json!({
                    "name":"Mira Chen","orcid":"0000-0002-1825-0097"}))
                .unwrap(),
                "curator",
            )
            .await?
            .id)
    }

    fn record(
        orcid: bool,
        body: &str,
        claims: Vec<(&'static str, Value, &str, compare::Origin)>,
    ) -> Fetched {
        Fetched {
            records: vec![sources::Record {
                kind: if orcid { "orcid" } else { "wikidata" },
                locator: if orcid {
                    "https://orcid.org/0000-0002-1825-0097".into()
                } else {
                    "https://www.wikidata.org/wiki/Q42".into()
                },
                origin: if orcid {
                    compare::Origin::Own
                } else {
                    compare::Origin::ThirdParty
                },
                access: "api",
                binding: Some(("identifier", "test chain".into())),
                body: body.into(),
                extractor: "test/1".into(),
                claims: claims
                    .into_iter()
                    .map(|(predicate, value, quote, origin)| sources::Draft {
                        predicate,
                        value,
                        quote: quote.into(),
                        location: None,
                        origin,
                        labels: json!({}),
                    })
                    .collect(),
            }],
            ..Fetched::default()
        }
    }

    use super::super::compare;

    /// Take the lease for the next step and commit a canned answer.
    async fn step(db: &Store, run: Uuid, fetched: Result<Fetched>) -> Result<Value> {
        let report = db.profile_run(run).await?;
        let lease = db
            .claim_profile_run(run, report["step"].as_i64().unwrap() as i32)
            .await?
            .expect("a claimable step");
        db.finish_profile_task(&lease, fetched, "curator").await?;
        db.profile_run(run).await
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn a_run_resumes_compares_two_origins_and_tracks_each_section(
        pool: PgPool,
    ) -> Result<()> {
        use compare::Origin::*;
        let db = Store::from_pool(pool.clone());
        let author = person(&db).await?;
        let options = ProfileRunOptions {
            sources: vec!["orcid".into(), "wikidata".into()],
            ..ProfileRunOptions::default()
        };
        let started = db.start_profile_run(author, options.clone()).await?;
        let run: Uuid = serde_json::from_value(started["id"].clone()).unwrap();
        assert_eq!(started["state"], "ready");
        let subjects = |report: &Value| -> Vec<String> {
            report["tasks"]
                .as_array()
                .unwrap()
                .iter()
                .map(|t| {
                    format!(
                        "{}:{}",
                        t["subject"].as_str().unwrap(),
                        t["state"].as_str().unwrap()
                    )
                })
                .collect()
        };
        assert_eq!(
            subjects(&started),
            [
                "orcid:pending",
                "wikidata:pending",
                "plan:pending",
                "compare:pending"
            ]
        );
        assert!(matches!(
            db.start_profile_run(author, options).await,
            Err(Error::Conflict(_))
        ));
        let profile = db.profile(author).await?;
        assert_eq!(
            profile["sections"][2],
            json!({"section":"employment","state":"queued",
            "reason":null,"detail":{},"acknowledged":false,"checked_at":null})
        );

        // A stale step number does nothing. The provider fails once, then answers.
        assert_eq!(db.advance_profile_run(run, 7, "curator").await?["step"], 0);
        let failed = step(&db, run, Err(Error::Provider("ORCID request failed"))).await?;
        assert_eq!(
            (
                failed["state"].as_str(),
                failed["reason"].as_str(),
                failed["step"].as_i64()
            ),
            (Some("paused"), Some("ORCID request failed"), Some(0))
        );
        assert!(
            db.claim_profile_run(run, 0).await?.is_none(),
            "waits for the retry time"
        );
        sqlx::query("UPDATE scholar_profile_runs SET retry_at=now()")
            .execute(&pool)
            .await?;

        let employer = json!({"institution":"University of Example","ror":"https://ror.org/05gq02987",
            "kind":"faculty","title":"Associate Professor","start_year":2019,"ongoing":true});
        let degree = json!({"institution":"Example Tech","kind":"doctoral","title":"PhD",
            "start_year":2006,"end_year":2011,"country":"US"});
        let orcid = || {
            record(
                true,
                "job line\ndegree line\nscopus line\nlink line",
                vec![
                    ("position", employer.clone(), "job line", Own),
                    ("position", degree.clone(), "degree line", Own),
                    ("position", degree.clone(), "not in the text", Own),
                    (
                        "identifier",
                        json!({"scheme":"scopus","value":"7007156898"}),
                        "scopus line",
                        Own,
                    ),
                    (
                        "link",
                        json!({"url":"https://example.edu/~chen","label":"Group"}),
                        "link line",
                        Own,
                    ),
                ],
            )
        };
        let after = step(&db, run, Ok(orcid())).await?;
        assert_eq!(
            after["tasks"][0]["outcome"],
            json!({"saved":4,"discarded":1})
        );
        assert_eq!(
            (after["step"].as_i64(), after["requests"].as_i64()),
            (Some(1), Some(2))
        );

        // Wikidata agrees on the doctorate within a year and names itself.
        let theirs =
            json!({"institution":"Example Tech","kind":"other","start_year":2007,"end_year":2011});
        let wikidata = record(
            false,
            "Wikidata entity Q42\neducated line",
            vec![
                (
                    "identifier",
                    json!({"scheme":"wikidata","value":"Q42"}),
                    "Wikidata entity Q42",
                    ThirdParty,
                ),
                ("position", theirs, "educated line", ThirdParty),
            ],
        );
        step(&db, run, Ok(wikidata)).await?;
        // Planning finds one name without a registry identifier and asks ROR once.
        let planned = step(&db, run, Ok(Fetched::default())).await?;
        assert_eq!(
            planned["tasks"][2]["outcome"],
            json!({"unresolved":1,"lookups":1})
        );
        assert_eq!(planned["tasks"][3]["subject"], "ror");
        let none = Fetched {
            note: json!({"skipped":"no single match"}),
            ..Fetched::default()
        };
        step(&db, run, Ok(none)).await?;
        let done = step(&db, run, Ok(Fetched::default())).await?;
        assert_eq!(done["state"], "complete");
        let summary = &done["tasks"][4]["outcome"];
        assert_eq!(summary["positions"]["corroborated"], 1);
        assert_eq!(summary["positions"]["reported"], 1);
        assert_eq!(summary["changed"]["added"], 2);

        let profile = db.profile(author).await?;
        let rows: Vec<_> = profile["positions"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| {
                (
                    p["institution"]["name"].as_str().unwrap(),
                    p["kind"].as_str().unwrap(),
                    p["status"].as_str().unwrap(),
                    p["start_year"].as_i64().unwrap(),
                )
            })
            .collect();
        assert_eq!(
            rows,
            [
                ("Example Tech", "doctoral", "corroborated", 2006),
                ("University of Example", "faculty", "reported", 2019),
            ]
        );
        assert_eq!(profile["positions"][1]["institution"]["ror"], "05gq02987");
        assert_eq!(profile["positions"][0]["institution"]["ror"], Value::Null);
        assert!(profile["positions"][1]["current_as_of"].is_string());
        let states: Vec<_> = profile["sections"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| (s["section"].as_str().unwrap(), s["state"].as_str().unwrap()))
            .collect();
        assert_eq!(
            states,
            [
                ("identity", "review"),
                ("sources", "blocked"),
                ("employment", "review"),
                ("education", "review"),
                ("publications", "empty"),
                ("corpus", "empty"),
                // A doctorate is reported and no advisor is accepted.
                ("lineage", "blocked")
            ]
        );
        assert_eq!(
            profile["sections"][1]["reason"],
            "1 bound sources not collected"
        );

        // A second run over unchanged sources adds no claim and no revision.
        let before: (i64, i64) = sqlx::query_as(
            "SELECT (SELECT count(*) FROM scholar_profile_claims),
                    (SELECT sum(revision)::bigint FROM scholar_positions)",
        )
        .fetch_one(&pool)
        .await?;
        let again = db
            .start_profile_run(
                author,
                ProfileRunOptions {
                    sources: vec!["orcid".into()],
                    ..ProfileRunOptions::default()
                },
            )
            .await?;
        let again: Uuid = serde_json::from_value(again["id"].clone()).unwrap();
        step(&db, again, Ok(orcid())).await?;
        step(&db, again, Ok(Fetched::default())).await?;
        let repeat = step(&db, again, Ok(Fetched::default())).await?;
        assert_eq!(repeat["state"], "complete");
        assert_eq!(
            repeat["tasks"][2]["outcome"]["changed"],
            json!({"added":0,"updated":0,"withdrawn":0,"reopened":0})
        );
        let after: (i64, i64) = sqlx::query_as(
            "SELECT (SELECT count(*) FROM scholar_profile_claims),
                    (SELECT sum(revision)::bigint FROM scholar_positions)",
        )
        .fetch_one(&pool)
        .await?;
        assert_eq!(before, after);

        let queue = db.profile_queue().await?;
        assert_eq!(
            queue[0]["waiting"],
            json!({"corroborated":1,"reported":1,"conflicting":0,"identifiers":2})
        );
        assert_eq!(queue[0]["run"]["state"], "complete");
        Ok(())
    }

    /// Run one registry to completion with a canned answer.
    async fn collect(db: &Store, author: Uuid, source: &str, fetched: Fetched) -> Result<Value> {
        let options = ProfileRunOptions {
            sources: vec![source.into()],
            ..ProfileRunOptions::default()
        };
        let run = db.start_profile_run(author, options).await?;
        let run: Uuid = serde_json::from_value(run["id"].clone()).unwrap();
        step(db, run, Ok(fetched)).await?;
        step(db, run, Ok(Fetched::default())).await?;
        let done = step(db, run, Ok(Fetched::default())).await?;
        assert_eq!(done["state"], "complete");
        Ok(done["tasks"][2]["outcome"].clone())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn rereading_unchanged_text_replaces_its_claims_and_name_variants_share_an_institution(
        pool: PgPool,
    ) -> Result<()> {
        use compare::Origin::*;
        let db = Store::from_pool(pool.clone());
        let author = person(&db).await?;
        let degree = |kind: &str, name: &str, ror: Option<&str>| json!({"institution":name,"ror":ror,"kind":kind,"title":"Ph. D.","end_year":1987});
        // An older extractor did not recognize the degree.
        let first = degree(
            "other",
            "University of Example, Springfield",
            Some("05gq02987"),
        );
        collect(
            &db,
            author,
            "orcid",
            record(true, "degree", vec![("position", first, "degree", Own)]),
        )
        .await?;
        assert_eq!(db.profile(author).await?["positions"][0]["kind"], "other");
        let better = degree(
            "doctoral",
            "University of Example, Springfield",
            Some("05gq02987"),
        );
        collect(
            &db,
            author,
            "orcid",
            record(true, "degree", vec![("position", better, "degree", Own)]),
        )
        .await?;
        let profile = db.profile(author).await?;
        assert_eq!(profile["positions"].as_array().unwrap().len(), 1);
        assert_eq!(profile["positions"][0]["kind"], "doctoral");
        let claims: i64 = sqlx::query_scalar("SELECT count(*) FROM scholar_profile_claims")
            .fetch_one(&pool)
            .await?;
        assert_eq!(claims, 1, "the superseded reading is withdrawn");

        // Another source prints the name without the comma and words the
        // degree differently. It is the same doctorate at the same place.
        let variant = json!({"institution":"university of example springfield","kind":"doctoral",
            "title":"Doctor of Philosophy","end_year":1987});
        let outcome = collect(
            &db,
            author,
            "wikidata",
            record(
                false,
                "educated",
                vec![("position", variant, "educated", ThirdParty)],
            ),
        )
        .await?;
        assert_eq!(outcome["unresolved"], 0);
        let profile = db.profile(author).await?;
        assert_eq!(profile["positions"].as_array().unwrap().len(), 1);
        assert_eq!(profile["positions"][0]["status"], "corroborated");
        assert_eq!(profile["positions"][0]["institution"]["ror"], "05gq02987");
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn a_curator_reviews_with_quotes_and_new_evidence_reopens_a_decision(
        pool: PgPool,
    ) -> Result<()> {
        use compare::Origin::*;
        let db = Store::from_pool(pool.clone());
        let author = person(&db).await?;
        let employer = json!({"institution":"University of Example","ror":"05gq02987",
            "kind":"faculty","title":"Associate Professor","start_year":2019,"ongoing":true});
        let degree = json!({"institution":"Example Tech","ror":"00b16m748","kind":"doctoral",
            "start_year":2006,"end_year":2011});
        let scopus = json!({"scheme":"scopus","value":"7007156898"});
        collect(
            &db,
            author,
            "orcid",
            record(
                true,
                "job\ndegree\nscopus",
                vec![
                    ("position", employer, "job", Own),
                    ("position", degree.clone(), "degree", Own),
                    ("identifier", scopus.clone(), "scopus", Own),
                ],
            ),
        )
        .await?;
        let theirs = |end: i32| {
            json!({"institution":"Example Tech","ror":"00b16m748",
            "kind":"other","start_year":2007,"end_year":end})
        };
        let wikidata = |end: i32| {
            record(
                false,
                &format!("entity\neducated until {end}\nscopus"),
                vec![
                    (
                        "identifier",
                        json!({"scheme":"wikidata","value":"Q42"}),
                        "entity",
                        ThirdParty,
                    ),
                    (
                        "position",
                        theirs(end),
                        &format!("educated until {end}"),
                        ThirdParty,
                    ),
                    ("identifier", scopus.clone(), "scopus", ThirdParty),
                ],
            )
        };
        collect(&db, author, "wikidata", wikidata(2011)).await?;

        // Every fact lists the statements behind it, with the quote and source.
        let evidence = db.profile_evidence(author).await?;
        assert_eq!(evidence["sources"].as_array().unwrap().len(), 2);
        assert_eq!(evidence["unused"], json!([]));
        let doctorate = &evidence["positions"][0];
        assert_eq!(doctorate["status"], "corroborated");
        let quotes: Vec<_> = doctorate["claims"]
            .as_array()
            .unwrap()
            .iter()
            .map(|c| {
                (
                    c["role"].as_str().unwrap(),
                    c["quote"].as_str().unwrap(),
                    c["source"]["kind"].as_str().unwrap(),
                )
            })
            .collect();
        assert_eq!(
            quotes,
            [
                ("support", "degree", "orcid"),
                ("support", "educated until 2011", "wikidata")
            ]
        );
        let ids: Vec<_> = evidence["identifiers"]
            .as_array()
            .unwrap()
            .iter()
            .map(|i| (i["scheme"].as_str().unwrap(), i["status"].as_str().unwrap()))
            .collect();
        assert_eq!(ids, [("scopus", "corroborated"), ("wikidata", "reported")]);

        // One decision accepts what two origins agree on. A reported fact is refused.
        let profile = db.profile(author).await?;
        let (phd, job) = (&profile["positions"][0], &profile["positions"][1]);
        let reviewed = |position: &Value| {
            json!({"positions":[{"id":position["id"],
            "expected_revision":position["revision"]}],
            "identifiers":[{"scheme":"scopus","value":"7007156898",
                "expected_revision":profile["identifiers"][1]["revision"]}],
            "evidence":"ORCID and Wikidata agree"})
        };
        assert!(matches!(
            db.accept_profile_facts(
                author,
                serde_json::from_value(reviewed(job)).unwrap(),
                "curator"
            )
            .await,
            Err(Error::Conflict(_))
        ));
        let accepted = db
            .accept_profile_facts(
                author,
                serde_json::from_value(reviewed(phd)).unwrap(),
                "curator",
            )
            .await?;
        assert_eq!(accepted["positions"][0]["status"], "accepted");
        assert_eq!(
            accepted["positions"][0]["evidence"],
            "ORCID and Wikidata agree"
        );
        assert_eq!(accepted["identifiers"][1]["status"], "accepted");
        assert!(matches!(
            db.accept_profile_facts(
                author,
                serde_json::from_value(reviewed(phd)).unwrap(),
                "curator"
            )
            .await,
            Err(Error::Conflict(_))
        ));
        let decision = |revision: i64| {
            serde_json::from_value::<crate::knowledge::FactDecision>(json!({
            "status":"rejected","expected_revision":revision,"evidence":"A different person"}))
            .unwrap()
        };
        use crate::knowledge::IdentifierScheme::Wikidata;
        assert!(matches!(
            db.decide_identifier(Wikidata, "Q42", decision(9), "curator")
                .await,
            Err(Error::Conflict(_))
        ));
        let rejected = db
            .decide_identifier(
                Wikidata,
                "https://www.wikidata.org/wiki/Q42",
                decision(1),
                "curator",
            )
            .await?;
        assert_eq!(
            (rejected["status"].as_str(), rejected["revision"].as_i64()),
            (Some("rejected"), Some(2))
        );
        let states = |profile: &Value| -> Vec<String> {
            profile["sections"]
                .as_array()
                .unwrap()
                .iter()
                .take(4)
                .map(|s| s["state"].as_str().unwrap().to_owned())
                .collect()
        };
        assert_eq!(
            states(&db.profile(author).await?),
            ["current", "current", "review", "current"]
        );

        // The same sources again change nothing. The rejection is not offered again.
        let same = collect(&db, author, "wikidata", wikidata(2011)).await?;
        assert_eq!(
            same["changed"],
            json!({"added":0,"updated":0,"withdrawn":0,"reopened":0})
        );
        assert_eq!(
            db.profile(author).await?["identifiers"]
                .as_array()
                .unwrap()
                .len(),
            2
        );

        // Wikidata now gives a different end. The accepted doctorate reopens
        // with its decision history, and names the new statement.
        let changed = collect(&db, author, "wikidata", wikidata(2015)).await?;
        assert_eq!(changed["changed"]["reopened"], 1);
        let reopened = &db.profile(author).await?["positions"][0];
        assert_eq!(
            (
                reopened["status"].as_str(),
                reopened["end_year"].as_i64(),
                reopened["evidence"].as_str()
            ),
            (
                Some("conflicting"),
                Some(2011),
                Some("ORCID and Wikidata agree")
            )
        );
        let against = &db.profile_evidence(author).await?["positions"][0]["claims"];
        assert_eq!(against[1]["role"], "contradiction");
        assert_eq!(against[1]["quote"], "educated until 2015");
        let actions: Vec<String> = sqlx::query_scalar(
            "SELECT action FROM scholar_events WHERE entity_id=$1 AND action LIKE 'position.%'
             ORDER BY id",
        )
        .bind(author)
        .fetch_all(&pool)
        .await?;
        assert_eq!(
            actions,
            [
                "position.reported",
                "position.reported",
                "position.compared",
                "position.reopened"
            ]
        );
        // The curator weighs it and accepts again. The same statement stays quiet.
        db.decide_position(
            serde_json::from_value(reopened["id"].clone()).unwrap(),
            serde_json::from_value(
                json!({"status":"accepted","expected_revision":reopened["revision"],
                "evidence":"Thesis title page says 2011"}),
            )
            .unwrap(),
            "curator",
        )
        .await?;
        let quiet = collect(&db, author, "wikidata", wikidata(2015)).await?;
        assert_eq!(quiet["changed"]["reopened"], 0);
        assert_eq!(
            db.profile(author).await?["positions"][0]["status"],
            "accepted"
        );

        // ORCID drops the job. Nobody decided it, so it is withdrawn.
        let gone = collect(
            &db,
            author,
            "orcid",
            record(true, "degree", vec![("position", degree, "degree", Own)]),
        )
        .await?;
        assert_eq!(gone["changed"]["withdrawn"], 1);
        let profile = db.profile(author).await?;
        assert_eq!(profile["positions"].as_array().unwrap().len(), 1);
        // No employment is known. A curator records that the sources were searched.
        assert_eq!(profile["sections"][2]["state"], "empty");
        assert!(matches!(
            db.acknowledge_section(author, "corpus", "n/a".into(), "curator")
                .await,
            Err(Error::Invalid(_))
        ));
        let noted = db
            .acknowledge_section(
                author,
                "employment",
                "Left academia in 2011".into(),
                "curator",
            )
            .await?;
        assert_eq!(noted["sections"][2]["state"], "current");
        assert_eq!(
            noted["sections"][2]["reason"],
            "acknowledged: Left academia in 2011"
        );
        assert_eq!(noted["sections"][2]["acknowledged"], true);

        // Snapshot text is readable only by curator work. The policy binds
        // the runtime role, which owns nothing. A test role that owns the
        // table is put under the policy. A superuser needs another role.
        let mut tx = pool.begin().await?;
        let superuser: bool =
            sqlx::query_scalar("SELECT rolsuper FROM pg_roles WHERE rolname=current_user")
                .fetch_one(&mut *tx)
                .await?;
        if superuser {
            let role = format!("reader_{}", Uuid::new_v4().simple());
            for statement in [
                format!("CREATE ROLE {role}"),
                format!("GRANT SELECT ON scholar_profile_snapshots TO {role}"),
                format!("SET LOCAL ROLE {role}"),
            ] {
                sqlx::query(&statement).execute(&mut *tx).await?;
            }
        } else {
            sqlx::query("ALTER TABLE scholar_profile_snapshots FORCE ROW LEVEL SECURITY")
                .execute(&mut *tx)
                .await?;
        }
        let count = "SELECT count(*) FROM scholar_profile_snapshots";
        assert_eq!(
            sqlx::query_scalar::<_, i64>(count)
                .fetch_one(&mut *tx)
                .await?,
            0
        );
        sources::curator(&mut tx).await?;
        // Two ORCID and two Wikidata bodies. A repeated body adds no copy.
        assert_eq!(
            sqlx::query_scalar::<_, i64>(count)
                .fetch_one(&mut *tx)
                .await?,
            4
        );
        tx.rollback().await?;
        let report = db.integrity(None).await?;
        assert!(report.ok, "{:?}", report.findings);
        assert_eq!(report.domains["profile_sources"].rows, 2);
        // The curator reads work under the policy too. They once returned no quotes.
        if !superuser {
            sqlx::query("ALTER TABLE scholar_profile_snapshots FORCE ROW LEVEL SECURITY")
                .execute(&pool)
                .await?;
            let evidence = db.profile_evidence(author).await?;
            let quoted: i64 = evidence["sources"]
                .as_array()
                .unwrap()
                .iter()
                .map(|s| s["claims"].as_i64().unwrap())
                .sum();
            assert!(quoted > 0, "{evidence}");
            db.lineage(author, None).await?;
            db.profile(author).await?;
        }
        Ok(())
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn budgets_changes_and_cancellation_stop_a_run_without_losing_state(
        pool: PgPool,
    ) -> Result<()> {
        let db = Store::from_pool(pool.clone());
        let author = person(&db).await?;
        let tight = ProfileRunOptions {
            requests: 1,
            ..ProfileRunOptions::default()
        };
        let run = db.start_profile_run(author, tight).await?;
        let run: Uuid = serde_json::from_value(run["id"].clone()).unwrap();
        step(
            &db,
            run,
            Ok(Fetched {
                note: json!({"skipped":"no record"}),
                ..Fetched::default()
            }),
        )
        .await?;
        let held = db.advance_profile_run(run, 1, "curator").await?;
        assert_eq!(
            (held["state"].as_str(), held["reason"].as_str()),
            (Some("paused"), Some("budget"))
        );
        assert_eq!(
            db.profile(author).await?["sections"][0]["reason"],
            "request budget used"
        );
        let cancelled = db.cancel_profile_run(run).await?;
        assert_eq!(cancelled["state"], "cancelled");
        // With the run gone the sections say what the saved facts say.
        assert_eq!(db.profile(author).await?["sections"][0]["state"], "stale");

        // Three failures give up on one source and let the others continue.
        let run = db
            .start_profile_run(author, ProfileRunOptions::default())
            .await?;
        let run: Uuid = serde_json::from_value(run["id"].clone()).unwrap();
        for _ in 0..3 {
            sqlx::query("UPDATE scholar_profile_runs SET retry_at=now()")
                .execute(&pool)
                .await?;
            step(&db, run, Err(Error::Provider("ORCID request failed"))).await?;
        }
        let report = db.profile_run(run).await?;
        assert_eq!(report["tasks"][0]["state"], "failed");
        assert_eq!(
            (report["state"].as_str(), report["step"].as_i64()),
            (Some("ready"), Some(1))
        );
        // A missing key skips the source.
        let skipped = step(
            &db,
            run,
            Err(Error::Invalid("set SCHOLAR_OPENALEX_API_KEY".into())),
        )
        .await?;
        assert_eq!(skipped["tasks"][1]["state"], "skipped");
        // A rate limit waits longer and survives more attempts than a failure.
        for attempt in 0..5 {
            let limited = step(&db, run, Err(Error::Provider(registry::LIMITED))).await?;
            assert_eq!(
                (limited["state"].as_str(), limited["reason"].as_str()),
                (Some("paused"), Some(registry::LIMITED))
            );
            assert_eq!(limited["tasks"][2]["state"], "pending");
            let wait: f64 = sqlx::query_scalar(
                "SELECT extract(epoch FROM retry_at-now())::float8 FROM scholar_profile_runs WHERE id=$1",
            )
            .bind(run)
            .fetch_one(&pool)
            .await?;
            let expected = f64::from(30 << attempt.min(4));
            assert!((expected - 2.0..=expected).contains(&wait), "{wait}");
            sqlx::query("UPDATE scholar_profile_runs SET retry_at=now()")
                .execute(&pool)
                .await?;
        }
        let given_up = step(&db, run, Err(Error::Provider(registry::LIMITED))).await?;
        assert_eq!(given_up["tasks"][2]["state"], "failed");
        assert_eq!(given_up["state"], "ready");

        // Changing the profile makes the saved plan stale.
        let mut profile = db.authors().await?.remove(0);
        profile.aliases.push("M. Chen".into());
        db.update_author(
            author,
            serde_json::from_value(json!({
                "expected_revision":profile.revision,"name":profile.name,"aliases":profile.aliases
            }))
            .unwrap(),
            "curator",
        )
        .await?;
        let stale = db.advance_profile_run(run, 3, "curator").await?;
        assert_eq!(
            (stale["state"].as_str(), stale["reason"].as_str()),
            (Some("stale"), Some("profile_changed"))
        );
        assert!(matches!(
            db.start_profile_run(Uuid::new_v4(), ProfileRunOptions::default())
                .await,
            Err(Error::NotFound)
        ));
        let bad = ProfileRunOptions {
            sources: vec!["linkedin".into()],
            ..ProfileRunOptions::default()
        };
        assert!(matches!(
            db.start_profile_run(author, bad).await,
            Err(Error::Invalid(_))
        ));
        Ok(())
    }
    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn listed_works_match_papers_by_identifier_and_never_by_title(
        pool: PgPool,
    ) -> Result<()> {
        use super::super::works::{Listed, Sweep, Work};
        use crate::knowledge::{Decision, Status};
        let db = Store::from_pool(pool.clone());
        let author = person(&db).await?;
        let import = |data: Value| db.import(serde_json::from_value(data).unwrap(), "curator");
        let decide = |paper, status, revision| {
            let decision = Decision {
                status,
                expected_revision: revision,
                evidence: Some("Publisher byline".into()),
            };
            db.decide(paper, author, decision, "curator")
        };
        let mine = import(json!({"title":"Cloud layers","year":2022,"doi":"10.1234/layers"}))
            .await?
            .id;
        decide(mine, Status::Confirmed, 0).await?;
        let other = import(json!({"title":"Ice clouds","year":2023,"doi":"10.1234/ice"}))
            .await?
            .id;
        // The same title as a listed work, with no identifier in common.
        import(json!({"title":"Deep winds","year":2024,"doi":"10.1234/other-winds"})).await?;
        assert_eq!(
            db.profile(author).await?["publications"]["known"],
            json!(null)
        );

        let work = |doi: Option<&str>, arxiv: Option<&str>, title: &str, year| Work {
            doi: doi.map(str::to_owned),
            arxiv: arxiv.map(str::to_owned),
            title: Some(title.into()),
            year: Some(year),
            ..Work::default()
        };
        let listed = |works: Vec<Work>| {
            let mut fetched = record(true, "ORCID record", vec![]);
            let locator = fetched.records[0].locator.clone();
            let sweep = Sweep::Now;
            fetched.works = Some((locator, Listed { works, sweep }));
            fetched
        };
        let first = collect(
            &db,
            author,
            "orcid",
            listed(vec![
                work(
                    Some("https://doi.org/10.1234/LAYERS"),
                    None,
                    "Cloud layers",
                    2022,
                ),
                work(Some("10.1234/ice"), None, "Ice clouds", 2023),
                work(Some("10.1234/winds"), None, "Deep winds", 2024),
                work(None, Some("arXiv:2501.12345v2"), "A draft", 2025),
                work(None, None, "A talk without an identifier", 2021),
                // Listed twice by the source.
                work(Some("10.1234/ice"), None, "Ice clouds", 2023),
            ]),
        )
        .await?;
        // The comparison ran after the list was saved.
        assert_eq!(first["positions"]["reported"], 0);
        let known = db.known_works(author).await?;
        assert_eq!(
            known["summary"],
            json!({"sources":["orcid"],"known":4,"confirmed":1,"rejected":0,"review":1,
                   "missing":2,"unlisted":0})
        );
        let state = |known: &Value, title: &str| {
            let works = known["works"].as_array().unwrap();
            let work = works.iter().find(|w| w["title"] == title).unwrap();
            (
                work["state"].as_str().unwrap().to_owned(),
                work["id"].clone(),
            )
        };
        assert_eq!(state(&known, "Cloud layers").0, "confirmed");
        assert_eq!(state(&known, "Ice clouds").0, "review");
        // The library holds a paper with this title. The DOI differs, so it stays missing.
        assert_eq!(state(&known, "Deep winds").0, "missing");
        assert_eq!(known["works"][0]["ids"], json!({"arxiv":"2501.12345"}));
        let profile = db.profile(author).await?;
        assert_eq!(profile["publications"]["known"]["missing"], 2);
        let part = |profile: &Value| {
            let rows = profile["sections"].as_array().unwrap();
            let row = rows
                .iter()
                .find(|s| s["section"] == "publications")
                .unwrap();
            (row["state"].clone(), row["reason"].clone())
        };
        assert_eq!(
            part(&profile),
            (
                json!("review"),
                json!("1 known works await an authorship decision")
            )
        );

        // A decision shows on the next read, before any new run.
        decide(other, Status::Rejected, 0).await?;
        assert_eq!(part(&db.profile(author).await?).0, "current");

        // Importing a listed work gives one paper, however often it is asked.
        let entry: Uuid = serde_json::from_value(state(&known, "Deep winds").1).unwrap();
        let imported = db.import_known_work(author, entry, "curator").await?;
        let again = db.import_known_work(author, entry, "curator").await?;
        assert_eq!(imported, again);
        let paper: Uuid = serde_json::from_value(imported["paper_id"].clone()).unwrap();
        let saved = db.paper(paper).await?;
        assert_eq!(saved.doi.as_deref(), Some("10.1234/winds"));
        assert_eq!(saved.authors[0].status, Status::Suggested);
        let known = db.known_works(author).await?;
        assert_eq!(state(&known, "Deep winds").0, "review");
        assert_eq!(known["summary"]["missing"], 1);
        decide(paper, Status::Confirmed, 1).await?;
        assert!(matches!(
            db.import_known_work(author, Uuid::new_v4(), "curator")
                .await,
            Err(Error::NotFound)
        ));

        // A second source lists the same work under another identifier too.
        let mut second = record(false, "Wikidata entity", vec![]);
        let both = Work {
            openalex: Some("https://openalex.org/W77".into()),
            ..work(Some("10.1234/winds"), None, "Deep Winds", 2024)
        };
        let alone = Work {
            openalex: Some("W78".into()),
            ..work(None, None, "Only here", 2020)
        };
        second.works = Some((
            second.records[0].locator.clone(),
            Listed {
                works: vec![both, alone],
                sweep: Sweep::Now,
            },
        ));
        collect(&db, author, "wikidata", second).await?;
        let known = db.known_works(author).await?;
        assert_eq!(known["summary"]["known"], 5);
        assert_eq!(known["summary"]["confirmed"], 2);
        let works = known["works"].as_array().unwrap();
        let winds = works.iter().find(|w| w["title"] == "Deep winds").unwrap();
        assert_eq!(winds["sources"], json!(["orcid", "wikidata"]));
        assert_eq!(
            winds["ids"],
            json!({"doi":"10.1234/winds","openalex":"W77"})
        );

        // A whole list replaces the earlier one. A page of a list only adds.
        collect(
            &db,
            author,
            "orcid",
            listed(vec![work(
                Some("10.1234/layers"),
                None,
                "Cloud layers",
                2022,
            )]),
        )
        .await?;
        let known = db.known_works(author).await?;
        assert_eq!(known["summary"]["known"], 3);
        // The confirmed paper the ORCID record no longer lists is still listed by Wikidata.
        assert_eq!(known["summary"]["unlisted"], 0);
        let mut page = listed(vec![work(Some("10.1234/new"), None, "New", 2026)]);
        page.works.as_mut().unwrap().1.sweep = Sweep::Keep;
        collect(&db, author, "orcid", page).await?;
        assert_eq!(db.known_works(author).await?["summary"]["known"], 4);

        // A rejected source lists nothing.
        let sources = db.profile_sources(author).await?;
        let wikidata = sources
            .as_array()
            .unwrap()
            .iter()
            .find(|s| s["kind"] == "wikidata")
            .unwrap()
            .clone();
        db.decide_profile_source(
            serde_json::from_value(wikidata["id"].clone()).unwrap(),
            serde_json::from_value(json!({"decision":"reject","evidence":"Another person",
                "expected_revision":wikidata["revision"]}))
            .unwrap(),
            "curator",
        )
        .await?;
        let known = db.known_works(author).await?;
        assert_eq!(known["summary"]["sources"], json!(["orcid"]));
        assert_eq!(known["summary"]["known"], 2);
        assert_eq!(known["summary"]["unlisted"], 1);
        Ok(())
    }
}
