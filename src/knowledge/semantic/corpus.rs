//! A person's writing corpus inside one content scope. An entry pins one
//! parsed copy of a confirmed paper and the person's attribution tier. It
//! copies no text. Passages are read from the pinned parse when asked for.
use super::*;
use axum::extract::Query;

/// The most parses one request reads to build missing entries.
const BUILD: usize = 12;
/// The most parses one request reads to serve passages.
const READ: usize = 8;

/// The person's papers in the grant's library that have a current parse in
/// its scope, one parse per paper, with the tier of the reviewed position.
const EXPECTED: &str = "
    SELECT DISTINCT ON (t.paper_id) t.paper_id,t.tier,p.id AS parse_id,
           jsonb_build_object('source',t.source,'position',t.position,'authors',t.authors) AS evidence
    FROM scholar_author_tiers t
    JOIN scholar_parses p ON p.paper_id=t.paper_id AND p.scope=$1 AND p.status='current'
    WHERE t.author_id=$2 AND EXISTS (
        SELECT FROM scholar_external_items i
        WHERE i.manager=$3 AND i.library=$4 AND i.paper_id=t.paper_id)
    ORDER BY t.paper_id,p.created_at DESC,p.id";

#[derive(Clone, Copy, PartialEq)]
enum Set {
    Prose,
    Equations,
    Captions,
}

struct Passage<'a> {
    page: u64,
    block: &'a str,
    role: &'a str,
    text: &'a str,
}

/// The blocks of one parsed article that belong to a set. Prose is abstract,
/// paragraph and list text whose wording was observed on a fully read page.
fn passages(doc: &Value, set: Set) -> Vec<Passage<'_>> {
    let mut out = Vec::new();
    for page in doc["pages"].as_array().into_iter().flatten() {
        if page["state"] != "ok" {
            continue;
        }
        let number = page["number"].as_u64().unwrap_or(0);
        for block in page["blocks"].as_array().into_iter().flatten() {
            let content = &block["content"];
            // A block with a guessed or unreadable part is not the author's wording.
            let uncertain = block["attributes"]
                .as_array()
                .into_iter()
                .flatten()
                .any(|a| a["status"] != "observed");
            let (role, text) = match (set, content["kind"].as_str()) {
                (Set::Prose, Some("text")) => match content["role"].as_str() {
                    Some(role @ ("abstract" | "paragraph" | "list")) => (role, &content["text"]),
                    _ => continue,
                },
                (Set::Equations, Some("equation")) => ("equation", &content["latex"]),
                (Set::Captions, Some("figure" | "table")) => ("caption", &content["caption"]),
                _ => continue,
            };
            let (Some(text), Some(id)) = (text.as_str(), block["id"].as_str()) else {
                continue;
            };
            if uncertain || text.trim().is_empty() {
                continue;
            }
            out.push(Passage {
                page: number,
                block: id,
                role,
                text,
            });
        }
    }
    out
}

fn count(doc: &Value) -> (i32, i32) {
    let prose = passages(doc, Set::Prose);
    let words: usize = prose
        .iter()
        .map(|p| p.text.split_whitespace().count())
        .sum();
    (prose.len() as i32, words.min(i32::MAX as usize) as i32)
}

async fn document(tx: &mut Tx<'_>, scope: &str, parse: Uuid) -> Result<Value> {
    let raw = upload::artifact(tx, scope, parse, 0).await?;
    tokio::task::spawn_blocking(move || serde_json::from_slice::<Value>(&raw))
        .await
        .map_err(|_| invalid("could not read the parsed article"))?
        .map_err(|_| invalid("could not read the parsed article"))
}

/// A removed profile has no corpus. Entries built before the removal are
/// dropped on the next read, because only a reader of the scope sees them.
async fn person<'a>(mut tx: Tx<'a>, scope: &str, author: Uuid) -> Result<Tx<'a>> {
    let removed: bool = sqlx::query_scalar(
        "SELECT EXISTS (SELECT FROM scholar_profile_removals r WHERE r.author_id=a.id)
         FROM scholar_authors a WHERE a.id=$1 AND a.redirect_to IS NULL",
    )
    .bind(author)
    .fetch_optional(&mut *tx)
    .await?
    .ok_or(Error::NotFound)?;
    if !removed {
        return Ok(tx);
    }
    sqlx::query("DELETE FROM scholar_corpus_entries WHERE scope=$1 AND author_id=$2")
        .bind(scope)
        .bind(author)
        .execute(&mut *tx)
        .await?;
    tx.commit().await?;
    Err(Error::Conflict(
        "this profile was removed and has no corpus".into(),
    ))
}

/// Drop entries that no longer describe a current parse, the reviewed tier or
/// a paper of this library, and build a bounded number of missing ones.
/// Returns how many are still to build.
async fn sync(tx: &mut Tx<'_>, grant: &Grant, author: Uuid) -> Result<usize> {
    // One reader builds at a time. Another waits and finds the work done.
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1,0))")
        .bind(format!("scholar:corpus:{}:{author}", grant.scope))
        .execute(&mut **tx)
        .await?;
    sqlx::query(&format!(
        "WITH expected AS ({EXPECTED})
         DELETE FROM scholar_corpus_entries e
         WHERE e.scope=$1 AND e.author_id=$2 AND (e.stale OR NOT EXISTS (
             SELECT FROM expected x WHERE x.parse_id=e.parse_id AND x.paper_id=e.paper_id
                AND x.tier=e.tier AND x.evidence=e.tier_evidence))"
    ))
    .bind(&grant.scope)
    .bind(author)
    .bind(&grant.manager)
    .bind(&grant.library)
    .execute(&mut **tx)
    .await?;
    let missing: Vec<(Uuid, String, Uuid, Value)> = sqlx::query_as(&format!(
        "WITH expected AS ({EXPECTED})
         SELECT x.paper_id,x.tier,x.parse_id,x.evidence FROM expected x
         WHERE NOT EXISTS (SELECT FROM scholar_corpus_entries e
             WHERE e.scope=$1 AND e.author_id=$2 AND e.parse_id=x.parse_id)
         ORDER BY x.paper_id"
    ))
    .bind(&grant.scope)
    .bind(author)
    .bind(&grant.manager)
    .bind(&grant.library)
    .fetch_all(&mut **tx)
    .await?;
    for (paper, tier, parse, evidence) in missing.iter().take(BUILD) {
        let doc = document(tx, &grant.scope, *parse).await?;
        let (blocks, words) = count(&doc);
        sqlx::query(
            "INSERT INTO scholar_corpus_entries
                (scope,author_id,paper_id,parse_id,tier,tier_evidence,blocks,words)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
        )
        .bind(&grant.scope)
        .bind(author)
        .bind(paper)
        .bind(parse)
        .bind(tier)
        .bind(evidence)
        .bind(blocks)
        .bind(words)
        .execute(&mut **tx)
        .await?;
    }
    Ok(missing.len().saturating_sub(BUILD))
}

/// Record where the corpus stands. The saved state carries no count and no
/// title, because the profile is metadata and the corpus is article content.
async fn progress(tx: &mut Tx<'_>, grant: &Grant, author: Uuid, pending: usize) -> Result<()> {
    let (confirmed, placed, lead, open): (i64, i64, i64, i64) = sqlx::query_as(
        "SELECT (SELECT count(*) FROM scholar_authorships
                 WHERE author_id=$2 AND status='confirmed'),
                count(*), count(*) FILTER (WHERE t.tier IN ('A','B')),
                count(*) FILTER (WHERE t.tier IN ('A','B')
                    AND NOT EXISTS (SELECT FROM scholar_corpus_entries e
                        WHERE e.scope=$1 AND e.author_id=$2 AND e.paper_id=t.paper_id)
                    AND NOT EXISTS (SELECT FROM scholar_corpus_gaps g
                        WHERE g.author_id=$2 AND g.paper_id=t.paper_id))
         FROM scholar_author_tiers t WHERE t.author_id=$2",
    )
    .bind(&grant.scope)
    .bind(author)
    .fetch_one(&mut **tx)
    .await?;
    let (state, reason) = if confirmed == 0 {
        ("empty", None)
    } else if pending > 0 {
        ("collecting", Some("the corpus is being built"))
    } else if placed < confirmed {
        (
            "review",
            Some("confirmed papers wait for a reviewed byline position"),
        )
    } else if open > 0 {
        (
            "blocked",
            Some("lead-author papers have no indexed copy in the library read and are not marked unobtainable"),
        )
    } else {
        ("current", None)
    };
    // The basis changes when the answer could. It lets an acknowledgement lapse.
    let basis = digest(format!("{confirmed}:{placed}:{lead}:{open}").as_bytes());
    sqlx::query(
        "INSERT INTO scholar_profile_sections AS s
            (author_id,section,state,reason,detail,basis,checked_at)
         VALUES ($1,'corpus',$2,$3,'{}',$4,now())
         ON CONFLICT (author_id,section) DO UPDATE SET state=excluded.state,
            reason=excluded.reason,detail=excluded.detail,basis=excluded.basis,
            checked_at=now(),updated_at=now()",
    )
    .bind(author)
    .bind(state)
    .bind(reason)
    .bind(basis)
    .execute(&mut **tx)
    .await?;
    Ok(())
}

/// The manifest: what the corpus holds per tier and year, the pinned parses
/// and the papers of this library that have no indexed copy.
pub(super) async fn manifest(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path(author): Path<Uuid>,
) -> Result<Json<Value>> {
    grant.reader()?;
    let tx = grant.begin(&db).await?;
    let mut tx = person(tx, &grant.scope, author).await?;
    let pending = sync(&mut tx, &grant, author).await?;
    progress(&mut tx, &grant, author, pending).await?;
    let body: Value = sqlx::query_scalar(
        "WITH mine AS (
            SELECT t.paper_id,t.tier,p.title,p.year,d.value AS doi,
                   e.parse_id,e.blocks,e.words,g.paper_id IS NOT NULL AS unobtainable,
                   (SELECT w.record->>'open_access' FROM scholar_known_work_papers k
                    JOIN scholar_known_works w ON w.id=k.work_id
                    WHERE k.author_id=t.author_id AND k.paper_id=t.paper_id
                      AND w.record->>'open_access' IS NOT NULL
                    ORDER BY w.id LIMIT 1) AS open_access
            FROM scholar_author_tiers t
            JOIN scholar_papers p ON p.id=t.paper_id
            LEFT JOIN scholar_paper_ids d ON d.paper_id=p.id AND d.scheme='doi'
            LEFT JOIN scholar_corpus_entries e
                ON e.scope=$1 AND e.author_id=t.author_id AND e.paper_id=t.paper_id
            LEFT JOIN scholar_corpus_gaps g ON g.author_id=t.author_id AND g.paper_id=t.paper_id
            WHERE t.author_id=$2 AND EXISTS (
                SELECT FROM scholar_external_items i
                WHERE i.manager=$3 AND i.library=$4 AND i.paper_id=t.paper_id)
        )
        SELECT jsonb_build_object(
            'tiers',(SELECT coalesce(jsonb_agg(jsonb_build_object('tier',x.tier,'papers',x.papers,
                        'indexed',x.indexed,'words',x.words) ORDER BY x.tier),'[]')
                     FROM (SELECT tier,count(*) AS papers,count(parse_id) AS indexed,
                                  coalesce(sum(words),0) AS words FROM mine GROUP BY tier) x),
            'years',(SELECT coalesce(jsonb_agg(jsonb_build_object('year',x.year,'tier',x.tier,
                        'papers',x.papers,'words',x.words) ORDER BY x.year NULLS LAST,x.tier),'[]')
                     FROM (SELECT year,tier,count(*) AS papers,sum(words) AS words
                           FROM mine WHERE parse_id IS NOT NULL GROUP BY year,tier) x),
            'entries',(SELECT coalesce(jsonb_agg(jsonb_build_object('paper_id',paper_id,
                        'parse_id',parse_id,'tier',tier,'year',year,'title',title,'doi',doi,
                        'blocks',blocks,'words',words) ORDER BY year NULLS LAST,paper_id),'[]')
                       FROM mine WHERE parse_id IS NOT NULL),
            'missing',(SELECT coalesce(jsonb_agg(jsonb_build_object('paper_id',paper_id,
                        'tier',tier,'year',year,'title',title,'doi',doi,
                        'unobtainable',unobtainable,'open_access',open_access)
                        ORDER BY tier,year NULLS LAST,paper_id),'[]')
                       FROM mine WHERE parse_id IS NULL))",
    )
    .bind(&grant.scope)
    .bind(author)
    .bind(&grant.manager)
    .bind(&grant.library)
    .fetch_one(&mut *tx)
    .await?;
    // Lead-author papers this library does not hold. They can have no copy here.
    let outside: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM scholar_author_tiers t
         WHERE t.author_id=$1 AND t.tier IN ('A','B') AND NOT EXISTS (
             SELECT FROM scholar_external_items i
             WHERE i.manager=$2 AND i.library=$3 AND i.paper_id=t.paper_id)",
    )
    .bind(author)
    .bind(&grant.manager)
    .bind(&grant.library)
    .fetch_one(&mut *tx)
    .await?;
    tx.commit().await?;
    let mut body = body;
    body["author_id"] = json!(author);
    body["pending"] = json!(pending);
    body["outside"] = json!(outside);
    Ok(Json(body))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Page {
    /// Comma-separated tiers. Sole and lead author when omitted.
    tiers: Option<String>,
    set: Option<String>,
    cursor: Option<String>,
    limit: Option<usize>,
}

/// Where a page of passages stopped: the paper's year and UUID, and how many
/// of its passages were already served.
fn resume(cursor: &str) -> Option<(i32, Uuid, usize)> {
    let mut parts = cursor.split(':');
    let place = (
        parts.next()?.parse().ok()?,
        parts.next()?.parse().ok()?,
        parts.next()?.parse().ok()?,
    );
    parts.next().is_none().then_some(place)
}

/// Passages of the corpus in a fixed order: by year, then paper, then the
/// order of the page. Each one names its paper, parse, page and block.
pub(super) async fn read(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Path(author): Path<Uuid>,
    Query(page): Query<Page>,
) -> Result<Json<Value>> {
    grant.reader()?;
    let tiers: Vec<String> = page
        .tiers
        .as_deref()
        .unwrap_or("A,B")
        .split(',')
        .map(|t| t.trim().to_owned())
        .collect();
    let set = match page.set.as_deref().unwrap_or("prose") {
        "prose" => Set::Prose,
        "equations" => Set::Equations,
        "captions" => Set::Captions,
        _ => return Err(invalid("expected set prose, equations or captions")),
    };
    let limit = page.limit.unwrap_or(50);
    let start = match page.cursor.as_deref() {
        None => (i32::MIN, Uuid::nil(), 0),
        Some(cursor) => resume(cursor).ok_or_else(|| invalid("invalid cursor"))?,
    };
    if !(1..=100).contains(&limit)
        || tiers.is_empty()
        || tiers
            .iter()
            .any(|t| !matches!(t.as_str(), "A" | "B" | "C" | "D"))
    {
        return Err(invalid("expected tiers from A to D and limit 1..100"));
    }
    let tx = grant.begin(&db).await?;
    let mut tx = person(tx, &grant.scope, author).await?;
    let pending = sync(&mut tx, &grant, author).await?;
    // A paper without a year sorts last.
    let entries: Vec<(i32, Uuid, Uuid, String)> = sqlx::query_as(
        "SELECT coalesce(p.year,9999),e.paper_id,e.parse_id,e.tier
         FROM scholar_corpus_entries e JOIN scholar_papers p ON p.id=e.paper_id
         WHERE e.scope=$1 AND e.author_id=$2 AND e.tier=ANY($3)
           AND (coalesce(p.year,9999),e.paper_id) >= ($4,$5)
         ORDER BY 1,2",
    )
    .bind(&grant.scope)
    .bind(author)
    .bind(&tiers)
    .bind(start.0)
    .bind(start.1)
    .fetch_all(&mut *tx)
    .await?;
    let mut out = Vec::new();
    let mut next = None;
    for (i, (year, paper, parse, tier)) in entries.iter().enumerate() {
        if i == READ {
            next = Some(format!("{year}:{paper}:0"));
            break;
        }
        let skip = if (*year, *paper) == (start.0, start.1) {
            start.2
        } else {
            0
        };
        let doc = document(&mut tx, &grant.scope, *parse).await?;
        let all = passages(&doc, set);
        for (n, passage) in all.iter().enumerate().skip(skip) {
            if out.len() == limit {
                next = Some(format!("{year}:{paper}:{n}"));
                break;
            }
            out.push(json!({
                "paper_id": paper, "parse_id": parse, "tier": tier,
                "year": (*year != 9999).then_some(year),
                "page": passage.page, "block": passage.block, "role": passage.role,
                "text": passage.text,
            }));
        }
        if next.is_some() {
            break;
        }
    }
    tx.commit().await?;
    Ok(Json(json!({
        "author_id": author, "passages": out, "next": next, "pending": pending,
    })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prose_is_observed_body_text_on_fully_read_pages() {
        let block = |id: &str, content: Value| json!({"id":id,"content":content});
        let text = |role: &str, text: &str| json!({"kind":"text","role":role,"text":text});
        let mut guessed = block("p1b6", text("paragraph", "A guessed 10^3 value."));
        guessed["attributes"] = json!([{"name":"exponent","status":"inferred"}]);
        let mut seen = block("p1b7", text("paragraph", "A checked value."));
        seen["attributes"] = json!([{"name":"exponent","status":"observed"}]);
        let doc = json!({"pages":[
            {"number":1,"state":"ok","blocks":[
                block("p1b1", text("title", "Cloud layers")),
                block("p1b2", text("author", "Mira Chen")),
                block("p1b3", text("abstract", "We study clouds.")),
                block("p1b4", text("paragraph", "Clouds form  in layers.")),
                block("p1b5", json!({"kind":"equation","latex":"a=b"})),
                guessed, seen,
                block("p1b8", text("list", "First item")),
                block("p1b9", json!({"kind":"figure","caption":"Figure 1. Layers."})),
                block("p1b10", text("reference", "Chen 2020")),
                block("p1b11", text("footnote", "A note")),
                block("p1b12", text("header", "Icarus 380")),
                block("p1b13", json!({"kind":"table","caption":null}))]},
            {"number":2,"state":"partial","blocks":[
                block("p2b1", text("paragraph", "Half a page."))]},
            {"number":3,"state":"blank","blocks":[]}]});
        let prose: Vec<_> = passages(&doc, Set::Prose)
            .iter()
            .map(|p| (p.block, p.role))
            .collect();
        assert_eq!(
            prose,
            [
                ("p1b3", "abstract"),
                ("p1b4", "paragraph"),
                ("p1b7", "paragraph"),
                ("p1b8", "list")
            ]
        );
        assert_eq!(count(&doc), (4, 3 + 4 + 3 + 2));
        assert_eq!(passages(&doc, Set::Equations)[0].text, "a=b");
        let captions = passages(&doc, Set::Captions);
        assert_eq!((captions.len(), captions[0].block), (1, "p1b9"));
    }

    #[test]
    fn a_cursor_names_a_year_a_paper_and_a_place() {
        let paper = Uuid::from_u128(7);
        assert_eq!(resume(&format!("2022:{paper}:14")), Some((2022, paper, 14)));
        for bad in [
            "",
            "2022",
            "x:y:z",
            &format!("2022:{paper}:1:2"),
            &format!("2022:{paper}:-1"),
        ] {
            assert_eq!(resume(bad), None, "{bad}");
        }
    }
    fn article(paragraphs: &[&str]) -> Vec<u8> {
        let blocks: Vec<Value> = paragraphs
            .iter()
            .enumerate()
            .map(|(i, text)| {
                json!({"id":format!("p1b{}", i + 1),
                       "content":{"kind":"text","role":"paragraph","text":text}})
            })
            .collect();
        json!({"pages":[{"number":1,"state":"ok","blocks":blocks}]})
            .to_string()
            .into_bytes()
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn the_corpus_pins_parses_by_tier_and_stays_inside_the_scope(
        pool: sqlx::PgPool,
    ) -> Result<()> {
        let db = Store::from_pool(pool);
        let grant = |library: &str, scope: &str, role| Grant {
            manager: "zotero".into(),
            library: library.into(),
            role,
            scope: scope.into(),
            identity: scope.into(),
        };
        let reader = grant("lib", "scope", Role::Reader);
        let person: Uuid = "00000000-0000-0000-0000-0000000000aa".parse().unwrap();
        let paper = |n: u8| -> Uuid {
            format!("00000000-0000-0000-0000-0000000000{n:02}")
                .parse()
                .unwrap()
        };
        let mut tx = reader.begin(&db).await?;
        sqlx::raw_sql(
            r#"
            INSERT INTO scholar_authors (id,name,revision) VALUES
                ('00000000-0000-0000-0000-0000000000aa','Mira Chen',1),
                ('00000000-0000-0000-0000-0000000000bb','A. Lee',1);
            -- 1 sole, 2 lead, 3 senior of three, 4 middle, 5 lead without a parse,
            -- 6 confirmed without a reviewed position, 7 lead in another library.
            INSERT INTO scholar_papers (id,title,year)
                SELECT ('00000000-0000-0000-0000-0000000000' || lpad(n::text,2,'0'))::uuid,
                       'Paper ' || n, 2018 + n FROM generate_series(1,7) n;
            UPDATE scholar_papers SET year=NULL WHERE title='Paper 4';
            INSERT INTO scholar_paper_ids SELECT id,'doi','10.1234/p' || right(id::text,1)
                FROM scholar_papers;
            INSERT INTO scholar_external_items
                (manager,library,key,paper_id,version,collections,tags,snapshot)
                SELECT 'zotero',CASE WHEN title='Paper 7' THEN 'other' ELSE 'lib' END,
                       right(id::text,2),id,1,'{}','{}','{}' FROM scholar_papers;
            INSERT INTO scholar_authorships (paper_id,author_id,status,revision,evidence)
                SELECT id,'00000000-0000-0000-0000-0000000000aa','confirmed',1,'Byline'
                FROM scholar_papers;
            INSERT INTO scholar_observations (paper_id,source,contributors,topics,match_keys)
                SELECT id,'test',CASE right(id::text,1)
                    WHEN '1' THEN '[{"name":"Mira Chen"}]'
                    WHEN '3' THEN '[{"name":"A"},{"name":"B"},{"name":"Mira Chen"}]'
                    WHEN '4' THEN '[{"name":"A"},{"name":"Mira Chen"},{"name":"B"}]'
                    ELSE '[{"name":"Mira Chen"},{"name":"B"}]' END::jsonb,'{}','{}'
                FROM scholar_papers;
            UPDATE scholar_byline_entries SET author_id='00000000-0000-0000-0000-0000000000aa',
                    revision=1,evidence='Publisher page'
                WHERE contributor->>'name'='Mira Chen' AND paper_id::text NOT LIKE '%06';
            INSERT INTO scholar_parses
                (scope,id,manager,library,parent_key,attachment_key,version,paper_id,source_sha256,receipt,status)
                SELECT CASE WHEN i.library='lib' THEN 'scope' ELSE 'elsewhere' END,
                       i.paper_id,i.manager,i.library,i.key,'pdf',1,i.paper_id,'hash','{}','current'
                FROM scholar_external_items i WHERE i.key NOT IN ('05');
            "#,
        )
        .execute(&mut *tx)
        .await?;
        for n in [1, 2, 3, 4, 6] {
            sqlx::query("INSERT INTO scholar_parts VALUES ('scope',$1,0,0,$2)")
                .bind(paper(n))
                .bind(article(
                    &["One two three.", "Four five."][..(n as usize).min(2)],
                ))
                .execute(&mut *tx)
                .await?;
        }
        tx.commit().await?;

        let read =
            |grant: &Grant| manifest(State(db.clone()), Extension(grant.clone()), Path(person));
        let Json(body) = read(&reader).await?;
        assert_eq!(body["pending"], 0);
        assert_eq!(
            body["tiers"],
            json!([{"tier":"A","papers":1,"indexed":1,"words":3},
                   {"tier":"B","papers":2,"indexed":1,"words":5},
                   {"tier":"C","papers":1,"indexed":1,"words":5},
                   {"tier":"D","papers":1,"indexed":1,"words":5}])
        );
        // Paper 6 has no reviewed position, so it has no tier and no entry.
        let papers = |key: &str| -> Vec<Uuid> {
            body[key]
                .as_array()
                .unwrap()
                .iter()
                .map(|e| serde_json::from_value(e["paper_id"].clone()).unwrap())
                .collect()
        };
        assert_eq!(papers("entries"), [paper(1), paper(2), paper(3), paper(4)]);
        assert_eq!(papers("missing"), [paper(5)]);
        // Paper 7 is a lead-author paper of another library. Only its existence shows.
        assert_eq!(body["outside"], 1);
        assert_eq!(body["missing"][0]["doi"], "10.1234/p5");
        assert_eq!(
            body["years"][0],
            json!({"year":2019,"tier":"A","papers":1,"words":3})
        );
        let state = || async {
            let row: (String, Option<String>, Value) = sqlx::query_as(
                "SELECT state,reason,detail FROM scholar_profile_sections
                 WHERE author_id=$1 AND section='corpus'",
            )
            .bind(person)
            .fetch_one(&db.pool)
            .await?;
            Ok::<_, Error>(row)
        };
        // The saved state carries no count.
        let (now, reason, detail) = state().await?;
        assert_eq!((now.as_str(), detail), ("review", json!({})));
        assert!(!reason.unwrap().chars().any(|c| c.is_ascii_digit()));

        // Passages come in a fixed order and a cursor continues exactly.
        let page = |tiers: &'static str, cursor: Option<String>, limit| {
            read_passages(&db, &reader, person, tiers, cursor, limit)
        };
        let first = page("A,B", None, 2).await?;
        let texts = |body: &Value| -> Vec<String> {
            body["passages"]
                .as_array()
                .unwrap()
                .iter()
                .map(|p| {
                    format!(
                        "{}:{}",
                        p["block"].as_str().unwrap(),
                        p["tier"].as_str().unwrap()
                    )
                })
                .collect()
        };
        assert_eq!(texts(&first), ["p1b1:A", "p1b1:B"]);
        assert_eq!(first["passages"][0]["text"], "One two three.");
        assert_eq!(first["passages"][0]["page"], 1);
        let rest = page(
            "A,B",
            serde_json::from_value(first["next"].clone()).unwrap(),
            2,
        )
        .await?;
        assert_eq!(texts(&rest), ["p1b2:B"]);
        assert_eq!(rest["next"], json!(null));
        // The undated paper comes last.
        let all = page("A,B,C,D", None, 100).await?;
        assert_eq!(texts(&all).len(), 7);
        assert_eq!(all["passages"][6]["year"], json!(null));
        assert!(page("E", None, 10).await.is_err());
        assert!(page("A", Some("nonsense".into()), 10).await.is_err());

        // A reader of another library gets no entry, no count and no title.
        let stranger = grant("elsewhere", "elsewhere", Role::Reader);
        let Json(other) = read(&stranger).await?;
        assert_eq!(
            (&other["tiers"], &other["entries"], &other["missing"]),
            (&json!([]), &json!([]), &json!([]))
        );
        let none = read_passages(&db, &stranger, person, "A,B,C,D", None, 100).await?;
        assert_eq!(none["passages"], json!([]));
        // The library that holds paper 7 sees it, and only it.
        let holder = grant("other", "elsewhere", Role::Reader);
        let mut tx = holder.begin(&db).await?;
        sqlx::query("INSERT INTO scholar_parts VALUES ('elsewhere',$1,0,0,$2)")
            .bind(paper(7))
            .bind(article(&["Seven."]))
            .execute(&mut *tx)
            .await?;
        tx.commit().await?;
        let Json(theirs) = read(&holder).await?;
        assert_eq!(theirs["entries"].as_array().unwrap().len(), 1);
        assert_eq!(
            theirs["tiers"],
            json!([{"tier":"B","papers":1,"indexed":1,"words":1}])
        );
        // A worker never reads a corpus.
        assert!(matches!(
            read(&grant("lib", "scope", Role::Worker)).await,
            Err(Error::Forbidden)
        ));

        // Replacing a parse marks its entry stale. The next read pins the new parse.
        let fresh = Uuid::from_u128(99);
        let mut tx = reader.begin(&db).await?;
        sqlx::query("UPDATE scholar_parses SET status='retired' WHERE scope='scope' AND id=$1")
            .bind(paper(2))
            .execute(&mut *tx)
            .await?;
        sqlx::query(
            "INSERT INTO scholar_parses
                (scope,id,manager,library,parent_key,attachment_key,version,paper_id,source_sha256,receipt,status)
             VALUES ('scope',$1,'zotero','lib','02','pdf',2,$2,'hash2','{}','current')",
        )
        .bind(fresh)
        .bind(paper(2))
        .execute(&mut *tx)
        .await?;
        sqlx::query("INSERT INTO scholar_parts VALUES ('scope',$1,0,0,$2)")
            .bind(fresh)
            .bind(article(&["A longer rewritten paragraph of seven words."]))
            .execute(&mut *tx)
            .await?;
        let stale: bool = sqlx::query_scalar(
            "SELECT stale FROM scholar_corpus_entries WHERE scope='scope' AND parse_id=$1",
        )
        .bind(paper(2))
        .fetch_one(&mut *tx)
        .await?;
        assert!(stale);
        tx.commit().await?;
        let Json(body) = read(&reader).await?;
        let entry = &body["entries"][1];
        assert_eq!(
            (&entry["parse_id"], &entry["words"]),
            (&json!(fresh), &json!(7))
        );
        // Deleting a parse removes its entry with it.
        let mut tx = reader.begin(&db).await?;
        sqlx::query("DELETE FROM scholar_parses WHERE scope='scope' AND id=$1")
            .bind(paper(1))
            .execute(&mut *tx)
            .await?;
        tx.commit().await?;
        let Json(body) = read(&reader).await?;
        assert_eq!(
            body["tiers"][0],
            json!({"tier":"A","papers":1,"indexed":0,"words":0})
        );

        // A linked position gives paper 6 its tier. Then two lead papers lack a copy.
        sqlx::query(
            "UPDATE scholar_byline_entries SET author_id=$1,revision=1,evidence='Publisher page'
             WHERE paper_id=$2 AND position=1",
        )
        .bind(person)
        .bind(paper(6))
        .execute(&db.pool)
        .await?;
        let Json(body) = read(&reader).await?;
        assert_eq!(body["tiers"][1]["papers"], 3);
        assert_eq!(state().await?.0, "blocked");
        // A curator records that nobody can obtain them. Paper 7 is held by
        // another library, so this one has no copy of it either.
        for n in [1, 5, 7] {
            let gap =
                serde_json::from_value(json!({"unobtainable":true,"evidence":"Out of print"}));
            db.mark_corpus_gap(person, paper(n), gap.unwrap(), "curator")
                .await?;
        }
        let Json(body) = read(&reader).await?;
        assert_eq!(body["missing"][0]["unobtainable"], true);
        assert_eq!(state().await?.0, "current");
        let back = serde_json::from_value(json!({"unobtainable":false,"evidence":"Found a copy"}));
        db.mark_corpus_gap(person, paper(5), back.unwrap(), "curator")
            .await?;
        let Json(body) = read(&reader).await?;
        assert_eq!(body["missing"][1]["unobtainable"], false);
        assert_eq!(state().await?.0, "blocked");
        // Only a confirmed paper of this person can be marked.
        let gap = serde_json::from_value(json!({"unobtainable":true,"evidence":"x"})).unwrap();
        let other: Uuid = "00000000-0000-0000-0000-0000000000bb".parse().unwrap();
        assert!(matches!(
            db.mark_corpus_gap(other, paper(5), gap, "curator").await,
            Err(Error::NotFound)
        ));
        let events: Vec<String> = sqlx::query_scalar(
            "SELECT action FROM scholar_events WHERE entity_id=$1 AND action LIKE 'corpus.%' ORDER BY id",
        )
        .bind(person)
        .fetch_all(&db.pool)
        .await?;
        assert_eq!(
            events,
            [
                "corpus.unobtainable",
                "corpus.unobtainable",
                "corpus.unobtainable",
                "corpus.obtainable"
            ]
        );
        // A removed profile has no corpus. Row security hides other scopes
        // from the removal, so each scope drops its entries at its next read.
        // That read is refused and saves no progress.
        let built = || async {
            sqlx::query_as::<_, (i64, i64)>(
                "SELECT (SELECT count(*) FROM scholar_corpus_entries
                         WHERE author_id=$1 AND scope='scope'),
                        (SELECT count(*) FROM scholar_profile_sections WHERE author_id=$1)",
            )
            .bind(person)
            .fetch_one(&db.pool)
            .await
        };
        assert!(built().await?.0 > 0);
        let removal = json!({"removed":true,"evidence":"Asked by the person"});
        db.set_profile_removal(person, serde_json::from_value(removal).unwrap(), "curator")
            .await?;
        assert!(matches!(read(&reader).await, Err(Error::Conflict(_))));
        assert_eq!(built().await?, (0, 0));
        assert!(matches!(
            read_passages(&db, &reader, person, "A,B", None, 10).await,
            Err(Error::Conflict(_))
        ));
        Ok(())
    }

    async fn read_passages(
        db: &Store,
        grant: &Grant,
        person: Uuid,
        tiers: &str,
        cursor: Option<String>,
        limit: usize,
    ) -> Result<Value> {
        let page = Page {
            tiers: Some(tiers.into()),
            set: None,
            cursor,
            limit: Some(limit),
        };
        let Json(body) = read(
            State(db.clone()),
            Extension(grant.clone()),
            Path(person),
            Query(page),
        )
        .await?;
        Ok(body)
    }
}
