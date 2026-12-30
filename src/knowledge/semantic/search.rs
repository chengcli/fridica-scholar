//! Scope candidates before ranking. One SQL snapshot covers retrieval and citations.
use super::super::{Filter, Match};
use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Search {
    query: String,
    #[serde(default)]
    filters: Filter,
    #[serde(default)]
    style: bool,
    #[serde(default)]
    rerank: bool,
    limit: Option<i64>,
    profile: Option<Value>,
    vector: Option<Vec<f32>>,
    /// Limit the search to papers where the one author in the filter holds
    /// one of these attribution tiers: A sole, B lead, C senior, D contributing.
    tiers: Option<Vec<String>>,
}

// Use the same stable identifier and case rules as metadata ingestion.
fn identifier(query: &str) -> (&'static str, String) {
    let lower = query.trim().to_ascii_lowercase();
    let value = [
        "https://doi.org/",
        "http://doi.org/",
        "https://dx.doi.org/",
        "http://dx.doi.org/",
        "doi:",
        "https://arxiv.org/abs/",
        "http://arxiv.org/abs/",
        "arxiv:",
    ]
    .iter()
    .find_map(|prefix| lower.strip_prefix(prefix))
    .unwrap_or(&lower)
    .trim();
    if let Some(arxiv) = crate::arxiv_id(value) {
        ("arxiv", arxiv)
    } else if value.starts_with("10.") && value.contains('/') {
        ("doi", value.to_owned())
    } else {
        ("bibcode", query.trim().to_owned())
    }
}

impl Search {
    fn prepare(&mut self) -> Result<i64> {
        let f = &mut self.filters;
        let limit = self.limit.or(f.limit).unwrap_or(10);
        if !(1..=50).contains(&limit) || f.offset < 0 || f.author_ids.len() > 100 {
            return Err(Error::Invalid(
                "expected limit 1..50, nonnegative offset and at most 100 authors".into(),
            ));
        }
        if f.year_from.zip(f.year_to).is_some_and(|(lo, hi)| lo > hi) {
            return Err(Error::Invalid("year_from must not exceed year_to".into()));
        }
        if self.vector.is_some() && self.profile.is_none() {
            return Err(Error::Invalid("query vector requires a profile".into()));
        }
        if let Some(tiers) = &mut self.tiers {
            tiers.sort_unstable();
            tiers.dedup();
            if f.author_ids.len() != 1
                || tiers.is_empty()
                || tiers
                    .iter()
                    .any(|t| !matches!(t.as_str(), "A" | "B" | "C" | "D"))
            {
                return Err(Error::Invalid(
                    "tiers need exactly one author and values from A to D".into(),
                ));
            }
        }
        super::super::ingest::clean(&mut self.query, 8192, "semantic query")?;
        f.author_ids.sort_unstable();
        f.author_ids.dedup();
        Ok(limit)
    }
}

// Only insert this static branch if pgvector is present. PostgreSQL resolves
// types and operators at parse time, even in unreachable CASE branches.
const VECTORS: &str = r#"
    UNION ALL
    SELECT s.paper_id, s.parse_id, u.unit_id,
           CASE WHEN u.kind IN ('article','style') THEN u.kind ELSE 'evidence' END,
           1.0 - (v.embedding::vector <=> $20::real[]::vector)
    FROM sources s
    JOIN scholar_generations g ON g.scope=$3 AND g.parse_id=s.parse_id
        AND g.profile_id=$19 AND g.ready
    JOIN scholar_vectors v ON v.scope=g.scope AND v.parse_id=g.parse_id AND v.profile_id=g.profile_id
    JOIN scholar_units u ON u.scope=$3 AND u.parse_id=s.parse_id AND u.unit_id=v.unit_id
    WHERE $13 OR u.kind <> 'style'
"#;

// The personal route builds the candidate set from the authorized membership
// and content views. Never rank a global result set and filter it afterwards.
const PERSONAL: &str = r#"
    WITH eligible AS (
        SELECT r.id AS paper_id,r.title,r.doi,r.bibcode,r.arxiv_id,
            to_tsvector('simple',concat_ws(' ',r.title,r.journal,r.doi,r.notes)) AS document
        FROM scholar_library_filter($1,$2,$4,$5,$6,$7,$8,$9,$10) r
        -- Tiers come from the shared library's reviewed bylines. A private
        -- library cannot ask for them.
        WHERE $18::text[] IS NULL
    ), sources AS (
        SELECT DISTINCT ON (e.paper_id) e.paper_id,s.parse_id,
            NULL::text AS source_sha256,NULL::text AS parent_key,
            NULL::text AS attachment_key,NULL::bigint AS version
        FROM eligible e JOIN scholar_library_parses s ON s.item_id=e.paper_id
        WHERE s.library_id=scholar_current_library()
          AND (s.profile_id=$19 OR s.profile_id IS NULL)
        ORDER BY e.paper_id,s.profile_id NULLS LAST
    ), matched AS (
        SELECT paper_id FROM eligible WHERE
            ($11='doi' AND doi=$12) OR ($11='bibcode' AND bibcode=$12)
            OR ($11='arxiv' AND (regexp_replace(arxiv_id,'v[0-9]+$','')=$12
                OR doi='10.48550/arxiv.'||$12))
    ), labels AS (
        SELECT paper_id AS id,title,doi FROM eligible
    )
"#;

const TEAM: &str = r#"
        WITH eligible AS (
            SELECT p.id AS paper_id, i.key AS parent_key,
                   coalesce(ix.document, to_tsvector('simple', concat_ws(' ',p.title,p.journal))) AS document
            FROM scholar_external_items i JOIN scholar_papers p ON p.id=i.paper_id
            LEFT JOIN scholar_index ix ON ix.paper_id=p.id
            WHERE i.manager=$1 AND i.library=$2
              AND ($4::integer IS NULL OR p.year >= $4)
              AND ($5::integer IS NULL OR p.year <= $5)
              AND (cardinality($6::uuid[]) = 0 OR
                  (SELECT count(*) FROM scholar_authorships a
                   WHERE a.paper_id=p.id AND a.author_id=ANY($6) AND a.status='confirmed')
                  >= CASE WHEN $7 THEN cardinality($6) ELSE 1 END)
              AND ($8::text IS NULL OR i.collections @> ARRAY[$8])
              AND ($9::text IS NULL OR i.tags @> ARRAY[$9])
              AND ($10::text IS NULL OR ix.document @@ plainto_tsquery('simple',$10))
              AND ($18::text[] IS NULL OR EXISTS (
                  SELECT FROM scholar_author_tiers t
                  WHERE t.paper_id=p.id AND t.author_id=($6::uuid[])[1] AND t.tier=ANY($18)))
        ), sources AS (
            SELECT a.id AS parse_id, a.paper_id, a.parent_key, a.attachment_key, a.version, a.source_sha256
            FROM scholar_parses a JOIN eligible e USING (paper_id, parent_key)
            WHERE a.scope=$3 AND a.manager=$1 AND a.library=$2 AND a.status='current'
        ), matched AS (
            SELECT e.paper_id FROM eligible e JOIN scholar_paper_ids i USING (paper_id)
            WHERE i.scheme=$11 AND i.value=$12
        ), labels AS (
            SELECT p.id,p.title,d.value AS doi FROM scholar_papers p
            LEFT JOIN scholar_paper_ids d ON d.paper_id=p.id AND d.scheme='doi'
        )
"#;

pub(super) async fn library_search(
    State(db): State<Store>,
    Extension(principal): Extension<crate::knowledge::libraries::Principal>,
    Json(input): Json<Search>,
) -> Result<Json<Value>> {
    let manager = input.filters.manager.clone();
    let library = input.filters.library.clone();
    rank(
        principal.begin(&db).await?,
        input,
        manager,
        library,
        "catalogue",
        true,
    )
    .await
}

pub(super) async fn search(
    State(db): State<Store>,
    Extension(grant): Extension<Grant>,
    Json(input): Json<Search>,
) -> Result<Json<Value>> {
    grant.reader()?;
    let f = &input.filters;
    if f.manager.as_ref().is_some_and(|x| x != &grant.manager)
        || f.library.as_ref().is_some_and(|x| x != &grant.library)
    {
        return Err(Error::Forbidden);
    }
    rank(
        grant.begin(&db).await?,
        input,
        Some(grant.manager),
        Some(grant.library),
        &grant.scope,
        false,
    )
    .await
}

async fn rank(
    mut tx: Tx<'_>,
    mut input: Search,
    manager: Option<String>,
    library: Option<String>,
    scope: &str,
    personal: bool,
) -> Result<Json<Value>> {
    let limit = input.prepare()?;
    if personal && input.tiers.is_some() {
        return Err(Error::Invalid(
            "tiers are available for the shared library only".into(),
        ));
    }
    let f = input.filters;
    let prefix = if personal { PERSONAL } else { TEAM };
    let (scheme, identifier) = identifier(&input.query);
    let profile = input.profile.as_ref().map(profile_id).transpose()?;
    if let (Some(profile), Some(vector)) = (&input.profile, &input.vector) {
        validate_vector(profile, vector)?;
    }
    let vectors = input.vector.is_some() && vector_enabled(&mut tx).await?;
    let vector_branch = if vectors { VECTORS } else { "" };
    let lexical = include_str!("lexical.sql");
    let sql = format!(
        r#"
        {prefix}, {lexical}, candidates AS (
            SELECT e.paper_id, NULL::uuid AS parse_id, NULL::text AS unit_id,
                   'exact' AS channel, 1::float8 AS relevance
            FROM matched e
            UNION ALL
            SELECT paper_id, parse_id, unit_id, 'lexical', relevance FROM lexical
            {vector_branch}
        ), ranks AS (
            SELECT paper_id, channel,
                   row_number() OVER (PARTITION BY channel ORDER BY max(relevance) DESC, paper_id) AS pos
            FROM candidates GROUP BY paper_id, channel
        ), shortlist AS (
            SELECT paper_id, bool_or(channel='exact') AS pinned,
                   CASE WHEN bool_or(channel='exact') THEN 'exact'
                        WHEN bool_and(channel='lexical') THEN 'lexical'
                        WHEN bool_or(channel='lexical') THEN 'hybrid'
                        ELSE 'semantic' END AS match_type,
                   sum(CASE WHEN channel='exact' THEN 0 ELSE 1.0 / (60 + pos) END) AS score
            FROM ranks WHERE pos <= 50 GROUP BY paper_id
            ORDER BY pinned DESC, score DESC, paper_id LIMIT $14 OFFSET $15
        ), regions AS (
            SELECT paper_id, parse_id, unit_id,
                   row_number() OVER (PARTITION BY paper_id, channel
                       ORDER BY relevance DESC, parse_id, unit_id) AS pos
            FROM candidates JOIN shortlist USING (paper_id)
            WHERE unit_id IS NOT NULL AND channel <> 'article'
        ), fused_regions AS (
            SELECT paper_id,parse_id,unit_id,sum(1.0 / (60 + pos)) AS score
            FROM regions GROUP BY paper_id,parse_id,unit_id
        ), ranked_regions AS (
            SELECT r.*,
                row_number() OVER (PARTITION BY r.paper_id ORDER BY score DESC,r.parse_id,r.unit_id) AS pos,
                row_number() OVER (PARTITION BY r.paper_id,u.kind ORDER BY score DESC,r.parse_id,r.unit_id) AS kind_pos
            FROM fused_regions r JOIN scholar_units u
              ON u.scope=$3 AND u.parse_id=r.parse_id AND u.unit_id=r.unit_id
        )
        SELECT coalesce(jsonb_agg(jsonb_build_object(
                   'paper_id', h.paper_id, 'doi', p.doi, 'title', p.title,
                   'pinned', h.pinned, 'score', h.score,
                   'match_type', h.match_type,
                   'evidence', coalesce((
                       SELECT jsonb_agg(u.evidence || jsonb_build_object(
                           'parse_id', s.parse_id, 'source_sha256', s.source_sha256,
                           'parent_key', s.parent_key, 'attachment_key', s.attachment_key,
                           'version', s.version) ORDER BY r.score DESC, r.parse_id, r.unit_id)
                       FROM ranked_regions r
                       JOIN sources s ON s.parse_id=r.parse_id
                       JOIN scholar_units u ON u.scope=$3 AND u.parse_id=r.parse_id AND u.unit_id=r.unit_id
                       WHERE u.evidence IS NOT NULL AND r.paper_id=h.paper_id
                         AND (r.pos<=2 OR ($17 AND NOT h.pinned AND r.kind_pos=1))
                   ), '[]'::jsonb)
               ) ORDER BY h.pinned DESC, h.score DESC, h.paper_id), '[]'::jsonb) AS results,
               EXISTS (SELECT 1 FROM ranks WHERE channel IN ('article','style','evidence')) AS indexed
        FROM shortlist h JOIN labels p ON p.id=h.paper_id
        "#,
    );
    let mut statement = sqlx::query(&sql)
        .bind(manager)
        .bind(library)
        .bind(scope)
        .bind(f.year_from)
        .bind(f.year_to)
        .bind(f.author_ids)
        .bind(matches!(f.mode, Match::All))
        .bind(f.collection)
        .bind(f.tag)
        .bind(f.text)
        .bind(scheme)
        .bind(identifier)
        .bind(input.style)
        .bind(limit)
        .bind(f.offset)
        .bind(&input.query)
        .bind(input.rerank)
        .bind(&input.tiers);
    if vectors || personal {
        statement = statement.bind(&profile);
    }
    if vectors {
        statement = statement.bind(&input.vector);
    }
    let row = statement.fetch_one(&mut *tx).await?;
    tx.commit().await?;
    let fallback = if input.vector.is_none() {
        Some("encoder_unavailable")
    } else if !vectors {
        Some("pgvector_unavailable")
    } else if !row.try_get::<bool, _>("indexed")? {
        Some("index_unavailable")
    } else {
        None
    };
    Ok(Json(json!({
        "results": row.try_get::<Value, _>("results")?,
        "profile_id": profile,
        "fallback": fallback,
    })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_identifiers_follow_import_rules() {
        for (query, scheme, id) in [
            ("https://doi.org/10.1000/Paper.A", "doi", "10.1000/paper.a"),
            (" doi: 10.1000/Paper.A ", "doi", "10.1000/paper.a"),
            (
                "https://doi.org/10.48550/arXiv.2301.12345v2",
                "arxiv",
                "2301.12345",
            ),
            ("arXiv:astro-ph/0101234v2", "arxiv", "astro-ph/0101234"),
            ("2025PSJ.....6..109S", "bibcode", "2025PSJ.....6..109S"),
        ] {
            assert_eq!(identifier(query), (scheme, id.to_owned()));
        }
    }

    #[test]
    fn validate_request_before_retrieval() {
        for value in [
            json!({"query":"   "}),
            json!({"query":"q", "vector":[0.5]}),
            json!({"query":"q", "limit":51}),
            json!({"query":"q", "filters":{"offset":-1}}),
            json!({"query":"q", "filters":{"year_from":2001,"year_to":2000}}),
            json!({"query":"q", "tiers":["A"]}),
            json!({"query":"q", "tiers":["E"], "filters":{"author_ids":[Uuid::nil()]}}),
            json!({"query":"q", "tiers":[], "filters":{"author_ids":[Uuid::nil()]}}),
        ] {
            assert!(serde_json::from_value::<Search>(value)
                .unwrap()
                .prepare()
                .is_err());
        }
        let author = Uuid::new_v4();
        let mut input = serde_json::from_value::<Search>(json!({
            "query":" q ", "filters":{"author_ids":[author, author], "limit":3}
        }))
        .unwrap();
        assert_eq!(input.prepare().unwrap(), 3);
        assert_eq!(input.query, "q");
        assert_eq!(input.filters.author_ids, vec![author]);
        assert!(!input.style);
    }

    #[sqlx::test]
    #[ignore = "requires PostgreSQL"]
    async fn scoped_lexical_search_without_pgvector(pool: sqlx::PgPool) -> Result<()> {
        let db = Store::from_pool(pool);
        let grant = Grant {
            manager: "zotero".into(),
            library: "lib".into(),
            role: Role::Reader,
            scope: "scope".into(),
            identity: "reader".into(),
        };
        let mut tx = grant.begin(&db).await?;
        sqlx::raw_sql(
            r#"
            INSERT INTO scholar_papers (id,title) VALUES
                ('00000000-0000-0000-0000-000000000001','Jovian winds'),
                ('00000000-0000-0000-0000-000000000002','Other library');
            INSERT INTO scholar_paper_ids VALUES
                ('00000000-0000-0000-0000-000000000001','doi','10.1234/winds');
            INSERT INTO scholar_external_items
                (manager,library,key,paper_id,version,collections,tags,snapshot) VALUES
                ('zotero','lib','A','00000000-0000-0000-0000-000000000001',1,'{C}','{T}','{}'),
                ('zotero','lib','B','00000000-0000-0000-0000-000000000001',1,'{D}','{S}','{}'),
                ('zotero','other','C','00000000-0000-0000-0000-000000000002',1,'{C}','{T}','{}');
            INSERT INTO scholar_parses
                (scope,id,manager,library,parent_key,attachment_key,version,paper_id,source_sha256,receipt,status)
                SELECT 'scope',paper_id,manager,library,key,'pdf',1,paper_id,'hash','{}','current'
                FROM scholar_external_items WHERE key <> 'B';
            INSERT INTO scholar_units (scope,parse_id,unit_id,kind,evidence,document)
                SELECT scope,id,unit,'text',jsonb_build_object('unit_id',unit),
                       to_tsvector('simple','cloud')
                FROM scholar_parses CROSS JOIN unnest(ARRAY['p1b1','p1b2','p1b3']) AS u(unit);
            "#,
        )
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        let run = |request| {
            search(
                State(db.clone()),
                Extension(grant.clone()),
                Json(serde_json::from_value(request).unwrap()),
            )
        };
        let Json(data) = run(json!({"query":"cloud"})).await?;
        assert_eq!(data["fallback"], "encoder_unavailable");
        assert_eq!(data["results"].as_array().unwrap().len(), 1);
        let hit = &data["results"][0];
        assert_eq!(hit["evidence"].as_array().unwrap().len(), 2);
        assert_eq!(hit["evidence"][0]["parent_key"], "A");
        assert_eq!(hit["score"].as_f64().unwrap(), 1.0 / 61.0);
        for filter in [json!({"tag":"S"}), json!({"collection":"C","tag":"S"})] {
            let Json(data) = run(json!({"query":"cloud","filters":filter})).await?;
            assert_eq!(data["results"], json!([]));
        }
        let Json(data) = run(json!({"query":"doi:10.1234/winds"})).await?;
        assert_eq!(data["results"][0]["pinned"], true);
        assert_eq!(data["results"][0]["evidence"], json!([]));
        // Two source keys for the same paper do not count as two matched terms.
        let Json(data) = run(json!({"query":"What drives Jovian precipitation?"})).await?;
        assert_eq!(data["results"], json!([]));
        let Json(data) = run(json!({"query":"What drives Jovian winds?"})).await?;
        assert_eq!(data["results"].as_array().unwrap().len(), 1);

        // A person's sole-author paper is found under tier A and not under tier B.
        sqlx::raw_sql(
            r#"
            INSERT INTO scholar_authors (id,name,revision) VALUES
                ('00000000-0000-0000-0000-0000000000aa','Mira Chen',1);
            INSERT INTO scholar_authorships (paper_id,author_id,status,revision,evidence) VALUES
                ('00000000-0000-0000-0000-000000000001','00000000-0000-0000-0000-0000000000aa',
                 'confirmed',1,'Byline');
            INSERT INTO scholar_observations (paper_id,source,contributors,topics,match_keys) VALUES
                ('00000000-0000-0000-0000-000000000001','test','[{"name":"Mira Chen"}]','{}','{}');
            "#,
        )
        .execute(&db.pool)
        .await?;
        let person = json!({"author_ids":["00000000-0000-0000-0000-0000000000aa"]});
        let tiered = |tiers: Value| run(json!({"query":"cloud","filters":person,"tiers":tiers}));
        // Without a reviewed position the paper has no tier.
        let Json(data) = tiered(json!(["A", "B", "C", "D"])).await?;
        assert_eq!(data["results"], json!([]));
        sqlx::query(
            "UPDATE scholar_byline_entries SET revision=1,evidence='Publisher page',
                author_id='00000000-0000-0000-0000-0000000000aa'",
        )
        .execute(&db.pool)
        .await?;
        let Json(data) = tiered(json!(["A"])).await?;
        assert_eq!(data["results"].as_array().unwrap().len(), 1);
        let Json(data) = tiered(json!(["B", "D"])).await?;
        assert_eq!(data["results"], json!([]));
        let Json(data) = run(json!({"query":"cloud","filters":person})).await?;
        assert_eq!(data["results"].as_array().unwrap().len(), 1);
        Ok(())
    }
}
