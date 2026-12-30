//! Owner-side verification of the trusted workspace and shared catalogue.
//! Never read personal libraries, credentials, article content or worker state.
use super::{authors, catalogue, openalex, publication_doi, Error, Result, Store};
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use std::collections::BTreeMap;
use uuid::Uuid;

const FORMAT: &str = "scholar.integrity/1";

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
#[serde(deny_unknown_fields)]
pub struct IntegrityDigest {
    pub rows: i64,
    pub sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct IntegrityFinding {
    pub check: String,
    pub count: i64,
    /// Up to five affected entity UUIDs. No names, source keys or evidence.
    pub examples: Vec<Uuid>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct IntegrityReport {
    pub format: String,
    pub schema: i64,
    pub ok: bool,
    pub domains: BTreeMap<String, IntegrityDigest>,
    pub findings: Vec<IntegrityFinding>,
    pub changed: Vec<String>,
}

// Stable projections allow comparisons across additive migrations. Registry
// reservations are included even when the corresponding source has retired.
const DOMAINS: &[(i64, &str, &str)] = &[
    (
        5,
        "identities",
        "SELECT * FROM scholar_entity_ids WHERE kind IN ('author','paper','byline')",
    ),
    (5, "papers", "SELECT * FROM scholar_papers"),
    (5, "identifiers", "SELECT * FROM scholar_paper_ids"),
    (5, "versions", "SELECT * FROM scholar_versions"),
    (5, "sources", "SELECT * FROM scholar_external_items"),
    (
        5,
        "observations",
        "SELECT paper_id,source,contributors,topics FROM scholar_observations",
    ),
    (5, "bylines", "SELECT * FROM scholar_byline_entries"),
    (
        5,
        "provisional",
        "SELECT id FROM scholar_byline_entries WHERE retired_at IS NULL AND author_id IS NULL",
    ),
    (
        5,
        "profiles",
        "SELECT id,name,aliases,orcid,openalex_id,revision,created_at FROM scholar_authors",
    ),
    (5, "decisions", "SELECT * FROM scholar_authorships"),
    (5, "institutions", "SELECT * FROM scholar_institutions"),
    (5, "affiliations", "SELECT * FROM scholar_affiliations"),
    (5, "citations", "SELECT * FROM scholar_citations"),
    (5, "events", "SELECT * FROM scholar_events"),
    (
        6,
        "catalogue_identities",
        "SELECT * FROM scholar_entity_ids WHERE kind IN ('article','journal')",
    ),
    (6, "articles", "SELECT * FROM scholar_articles"),
    (6, "journals", "SELECT * FROM scholar_journals"),
    (6, "issns", "SELECT * FROM scholar_journal_issns"),
    (
        6,
        "article_authors",
        "SELECT * FROM scholar_article_authors",
    ),
    (
        6,
        "article_citations",
        "SELECT * FROM scholar_article_citations",
    ),
    (
        10,
        "redirects",
        "SELECT id,redirect_to FROM scholar_authors WHERE redirect_to IS NOT NULL",
    ),
    (
        10,
        "corrections",
        "SELECT * FROM scholar_identity_corrections",
    ),
    (
        14,
        "profile_identities",
        "SELECT * FROM scholar_entity_ids WHERE kind IN ('institution','position')",
    ),
    (14, "person_ids", "SELECT * FROM scholar_person_ids"),
    (14, "positions", "SELECT * FROM scholar_positions"),
    (
        15,
        "institution_registry",
        "SELECT 'detail' AS kind,institution_id,to_jsonb(d) - 'checked_at' AS item
         FROM scholar_institution_details d UNION ALL
         SELECT 'id',institution_id,to_jsonb(i) FROM scholar_institution_ids i",
    ),
    (
        15,
        "profile_sources",
        "SELECT id,author_id,kind,locator,origin,access,binding,binding_evidence,revision
         FROM scholar_profile_sources",
    ),
    (
        15,
        "profile_claims",
        "SELECT c.id,n.source_id,n.sha256,c.predicate,c.value,c.quote,c.origin,c.digest
         FROM scholar_profile_claims c JOIN scholar_profile_snapshots n ON n.id=c.snapshot_id",
    ),
    (
        16,
        "known_works",
        "SELECT id,source_id,scheme,identifier,doi,arxiv,bibcode,openalex,record
         FROM scholar_known_works",
    ),
    (16, "corpus_gaps", "SELECT * FROM scholar_corpus_gaps"),
    (17, "mentorships", "SELECT * FROM scholar_mentorships"),
    (
        18,
        "profile_removals",
        "SELECT * FROM scholar_profile_removals",
    ),
];

// A missing domain or a previously failed report cannot become a successful
// comparison. A migration may introduce additional domains.
impl IntegrityReport {
    fn validate_baseline(&self, schema: i64) -> Result<()> {
        let mut expected = DOMAINS.iter().filter(|(since, ..)| *since <= self.schema);
        if self.format != FORMAT
            || !(5..=schema).contains(&self.schema)
            || !self.ok
            || !self.changed.is_empty()
            || !self.findings.is_empty()
            || self.domains.len() != expected.clone().count()
            || !expected.all(|(_, key, _)| {
                self.domains.get(*key).is_some_and(|v| {
                    v.rows >= 0
                        && v.sha256.len() == 64
                        && v.sha256
                            .bytes()
                            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
                })
            })
        {
            return Err(Error::Invalid(
                "expected a complete clean integrity baseline from a compatible schema".into(),
            ));
        }
        Ok(())
    }
}

// Require an exact migration prefix, including the pre-catalogue schema.
// Never create the migration table from this read-only command.
async fn schema_version(conn: &mut PgConnection) -> Result<i64> {
    if !sqlx::query_scalar::<_, bool>("SELECT to_regclass('_sqlx_migrations') IS NOT NULL")
        .fetch_one(&mut *conn)
        .await?
    {
        return Err(Error::Invalid("missing Scholar migration ledger".into()));
    }
    let applied: Vec<(i64, Vec<u8>, bool)> =
        sqlx::query_as("SELECT version, checksum, success FROM _sqlx_migrations ORDER BY version")
            .fetch_all(conn)
            .await?;
    let known = sqlx::migrate!("./migrations");
    let version = applied.last().map_or(0, |r| r.0);
    if version < 5
        || !known
            .iter()
            .take(applied.len())
            .map(|m| (m.version, m.checksum.as_ref(), true))
            .eq(applied
                .iter()
                .map(|(v, hash, ok)| (*v, hash.as_slice(), *ok)))
    {
        return Err(Error::Invalid(
            "expected a known Scholar schema at migration 0005 or later".into(),
        ));
    }
    Ok(version)
}

// Each check returns UUIDs, never raw content. A missing position is identified
// by its paper. Foreign keys alone cannot enforce these cross-table rules.
const CHECKS: &[(i64, &str, &str)] = &[
    (5, "entity_reservation", "
        SELECT e.id FROM (
            SELECT id,'paper' AS kind FROM scholar_papers
            UNION ALL SELECT id,'author' FROM scholar_authors
            UNION ALL SELECT id,'byline' FROM scholar_byline_entries
        ) e LEFT JOIN scholar_entity_ids r USING(id,kind) WHERE r.id IS NULL"),
    (5, "version_binding", "
        SELECT v.paper_id FROM scholar_versions v LEFT JOIN scholar_paper_ids d
          ON d.paper_id=v.paper_id AND d.scheme=CASE v.kind
            WHEN 'preprint' THEN 'arxiv' WHEN 'publication' THEN 'doi'
            WHEN 'record' THEN 'bibcode' WHEN 'openalex' THEN 'openalex' END
        WHERE d.value IS DISTINCT FROM CASE WHEN v.kind='preprint'
          THEN regexp_replace(v.identifier,'v[0-9]+$','') ELSE v.identifier END"),
    (5, "source_binding", "
        SELECT paper_id FROM scholar_external_items i
        WHERE NOT coalesce((snapshot->'external') @> jsonb_build_object(
            'manager',manager,'library',library,'key',key,'version',version),false)
           OR snapshot #> '{external,tags}' IS DISTINCT FROM to_jsonb(tags)
           OR snapshot #> '{external,collections}' IS DISTINCT FROM to_jsonb(collections)"),
    (5, "source_observation", "
        SELECT i.paper_id FROM scholar_external_items i LEFT JOIN scholar_observations o
          ON o.paper_id=i.paper_id AND o.source=format('[%s,%s,%s]',to_json(i.manager),to_json(i.library),to_json(i.key))
        WHERE (jsonb_typeof(i.snapshot->'contributors')='array'
               AND i.snapshot->'contributors' IS DISTINCT FROM o.contributors)
           OR (jsonb_typeof(i.snapshot->'topics')='array'
               AND i.snapshot->'topics' IS DISTINCT FROM to_jsonb(o.topics))"),
    (5, "source_positions", "
        WITH positions AS (
            SELECT paper_id,source,c.position,c.contributor FROM scholar_observations o
            CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(contributors)='array'
              THEN contributors ELSE '[]'::jsonb END) WITH ORDINALITY AS c(contributor,position)
        ) SELECT coalesce(b.id,p.paper_id) FROM positions p FULL JOIN
            (SELECT * FROM scholar_byline_entries WHERE retired_at IS NULL) b
            USING(paper_id,source,position)
        WHERE p.contributor IS DISTINCT FROM b.contributor
           OR coalesce(btrim(b.contributor->>'name'),'')=''
        UNION SELECT paper_id FROM scholar_observations WHERE jsonb_typeof(contributors)<>'array'"),
    (5, "verified_position", "
        SELECT b.id FROM scholar_byline_entries b
        LEFT JOIN scholar_authors a ON a.id=b.author_id
        LEFT JOIN scholar_authorships l ON l.paper_id=b.paper_id AND l.author_id=b.author_id
        WHERE b.retired_at IS NULL AND b.author_id IS NOT NULL AND (
             a.id IS NULL OR l.status IS DISTINCT FROM 'confirmed'
             OR NOT scholar_byline_matches(b,a.orcid,a.openalex_id)
             OR coalesce(btrim(b.evidence),'')='')"),
    (5, "authorship_decision", "
        SELECT l.paper_id FROM scholar_authorships l
        LEFT JOIN scholar_authors a ON a.id=l.author_id
        LEFT JOIN scholar_papers p ON p.id=l.paper_id
        WHERE a.id IS NULL OR p.id IS NULL OR btrim(l.evidence)=''
           OR (l.status='suggested' AND l.evidence IS NULL)
           OR (l.score IS NOT NULL AND l.status NOT IN ('suggested','withdrawn'))"),
    (5, "affiliation", "
        SELECT f.author_id FROM scholar_affiliations f
        LEFT JOIN scholar_institutions i ON f.institution_id=i.id
        LEFT JOIN scholar_authors a ON a.id=f.author_id
        WHERE a.id IS NULL OR coalesce(btrim(i.name),'')='' OR btrim(f.evidence)=''
           OR f.start_year NOT BETWEEN 1 AND 9999 OR f.end_year NOT BETWEEN f.start_year AND 9999"),
    (5, "directed_citation", "
        SELECT c.citing FROM scholar_citations c
        LEFT JOIN scholar_papers p ON p.id=c.citing LEFT JOIN scholar_papers q ON q.id=c.cited
        WHERE p.id IS NULL OR q.id IS NULL OR c.cited=c.citing OR btrim(c.evidence)=''"),
    (6, "catalogue_reservation", "
        SELECT e.id FROM (
            SELECT id,'article' AS kind FROM scholar_articles UNION ALL
            SELECT id,'journal' FROM scholar_journals
        ) e LEFT JOIN scholar_entity_ids r USING(id,kind) WHERE r.id IS NULL"),
    (6, "doi_binding", "
        SELECT d.paper_id FROM scholar_paper_ids d LEFT JOIN scholar_articles a
          ON a.paper_id=d.paper_id AND a.doi=d.value WHERE d.scheme='doi' AND a.id IS NULL
        UNION SELECT i.paper_id FROM scholar_external_items i WHERE i.snapshot->>'doi' IS NOT NULL
          AND NOT EXISTS (SELECT FROM scholar_articles a WHERE a.paper_id=i.paper_id
                            AND a.doi=i.snapshot->>'doi')
        UNION SELECT a.paper_id FROM scholar_articles a WHERE a.paper_id IS NOT NULL
          AND NOT EXISTS (SELECT FROM scholar_paper_ids d WHERE d.paper_id=a.paper_id
             AND ((d.scheme='doi' AND d.value=a.doi)
               OR (d.scheme='arxiv' AND '10.48550/arxiv.'||d.value=a.doi)))"),
    (6, "journal_assignment", "
        SELECT j.id FROM scholar_journals j LEFT JOIN scholar_journal_issns i
          ON i.journal_id=j.id AND j.issn_l=i.issn WHERE i.issn IS NULL
        UNION SELECT a.id FROM scholar_articles a LEFT JOIN scholar_journals j ON j.id=a.journal_id
          WHERE (a.journal_id IS NULL)<>(a.journal_title IS NULL)
             OR (a.journal_id IS NOT NULL AND j.id IS NULL)"),
    (6, "published_author", "
        SELECT v.article_id FROM scholar_article_authors v
        LEFT JOIN scholar_authors a ON a.id=v.author_id
        LEFT JOIN scholar_articles d ON d.id=v.article_id
        WHERE a.orcid IS DISTINCT FROM v.verified_orcid OR coalesce(d.revision,0)=0
        UNION SELECT article_id FROM scholar_article_authors
          GROUP BY article_id HAVING max(ordinal)<>count(*)"),
    (6, "article_citation", "
        SELECT c.citing FROM scholar_article_citations c
        LEFT JOIN scholar_articles p ON p.id=c.citing LEFT JOIN scholar_articles q ON q.id=c.cited
        WHERE coalesce(p.revision,0)=0 OR q.id IS NULL OR c.citing=c.cited"),
    (10, "redirect_cycle", "
        WITH RECURSIVE paths(origin,destination) AS (
            SELECT id,redirect_to FROM scholar_authors WHERE redirect_to IS NOT NULL
            UNION SELECT p.origin,a.redirect_to FROM paths p JOIN scholar_authors a
              ON a.id=p.destination WHERE a.redirect_to IS NOT NULL
        ) SELECT origin FROM paths WHERE destination=origin"),
    (10, "retired_profile", "
        SELECT a.id FROM scholar_authors a LEFT JOIN scholar_authors target ON a.redirect_to=target.id
        WHERE a.redirect_to IS NOT NULL AND (target.id IS NULL OR target.id=a.id
            OR a.orcid IS NOT NULL OR a.openalex_id IS NOT NULL
            OR EXISTS(SELECT FROM scholar_authorships WHERE author_id=a.id AND status<>'unlinked')
            OR EXISTS(SELECT FROM scholar_byline_entries WHERE author_id=a.id AND retired_at IS NULL)
            OR EXISTS(SELECT FROM scholar_affiliations WHERE author_id=a.id)
            OR EXISTS(SELECT FROM scholar_discovery_hints WHERE author_id=a.id)
            OR EXISTS(SELECT FROM scholar_article_authors WHERE author_id=a.id))"),
    (14, "profile_reservation", "
        SELECT e.id FROM (
            SELECT id,'institution' AS kind FROM scholar_institutions UNION ALL
            SELECT id,'position' FROM scholar_positions
        ) e LEFT JOIN scholar_entity_ids r USING(id,kind) WHERE r.id IS NULL"),
    (14, "profile_fact", "
        SELECT f.author_id FROM (
            SELECT author_id,status,evidence FROM scholar_positions UNION ALL
            SELECT author_id,status,evidence FROM scholar_person_ids
        ) f LEFT JOIN scholar_authors a ON a.id=f.author_id
        WHERE a.id IS NULL OR a.redirect_to IS NOT NULL
           OR (f.status IN ('accepted','rejected') AND coalesce(btrim(f.evidence),'')='')"),
    // A removed profile keeps nothing that was collected about the person.
    (18, "removed_profile", "
        SELECT r.author_id FROM scholar_profile_removals r
        JOIN scholar_authors a ON a.id=r.author_id
        WHERE a.redirect_to IS NOT NULL
           OR EXISTS (SELECT FROM scholar_profile_sources x WHERE x.author_id=a.id)
           OR EXISTS (SELECT FROM scholar_positions x WHERE x.author_id=a.id)
           OR EXISTS (SELECT FROM scholar_person_ids x WHERE x.author_id=a.id)
           OR EXISTS (SELECT FROM scholar_profile_runs x WHERE x.author_id=a.id)
           OR EXISTS (SELECT FROM scholar_profile_sections x WHERE x.author_id=a.id)
           OR EXISTS (SELECT FROM scholar_corpus_gaps x WHERE x.author_id=a.id)
           OR EXISTS (SELECT FROM scholar_mentorships x
                      WHERE a.id IN (x.mentor_id,x.mentee_id))"),
    (17, "lineage_link", "
        SELECT m.id FROM scholar_mentorships m
        LEFT JOIN scholar_entity_ids r ON r.id=m.id AND r.kind='mentorship'
        WHERE r.id IS NULL
           OR (m.status IN ('accepted','rejected') AND coalesce(btrim(m.evidence),'')='')
           -- Only a rejected link may stay with a retired profile.
           OR (m.status<>'rejected' AND EXISTS (SELECT FROM scholar_authors a
               WHERE a.id IN (m.mentor_id,m.mentee_id) AND a.redirect_to IS NOT NULL))
           -- Nobody is their own academic ancestor through accepted links.
           OR (m.status='accepted' AND EXISTS (
               WITH RECURSIVE up(id) AS (
                   SELECT m.mentor_id UNION
                   SELECT o.mentor_id FROM scholar_mentorships o JOIN up ON o.mentee_id=up.id
                   WHERE o.status='accepted')
               SELECT FROM up WHERE id=m.mentee_id))"),
    (10, "correction_history", "
        SELECT c.id FROM scholar_identity_corrections c
        LEFT JOIN scholar_identity_corrections prior ON prior.id=c.undo_of
        WHERE btrim(c.evidence)='' OR c.source=c.target
           OR (c.undo_of IS NULL AND
              (c.request->>'source',c.request->>'target') IS DISTINCT FROM
              (c.source::text,c.target::text))
           OR (c.undo_of IS NOT NULL AND (prior.id IS NULL OR prior.undo_of IS NOT NULL
               OR c.request->>'correction_id' IS DISTINCT FROM prior.id::text
               OR (c.source,c.target) IS DISTINCT FROM (prior.source,prior.target)
               OR c.before_state IS DISTINCT FROM prior.after_state))
           OR EXISTS (SELECT FROM unnest(ARRAY[c.source,c.target]) person
               WHERE NOT EXISTS (SELECT FROM scholar_events e WHERE e.entity_id=person
                    AND e.action='identity.corrected' AND e.actor=c.actor
                    AND e.details->>'correction_id'=c.id::text))
        UNION SELECT e.entity_id FROM scholar_events e WHERE e.action='identity.corrected'
           AND NOT EXISTS (SELECT FROM scholar_identity_corrections c
               WHERE c.id::text=e.details->>'correction_id' AND c.actor=e.actor)"),
    (10, "merge_redirect", "
        WITH active AS (
            SELECT source,target FROM scholar_identity_corrections c
            WHERE c.request->>'action'='merge'
            AND NOT EXISTS(SELECT FROM scholar_identity_corrections u WHERE u.undo_of=c.id)
        ) SELECT coalesce(m.source,a.id) FROM active m FULL JOIN
            (SELECT id,redirect_to FROM scholar_authors WHERE redirect_to IS NOT NULL) a
            ON a.id=m.source WHERE m.target IS DISTINCT FROM a.redirect_to"),
];

fn canonical(kind: &str, value: &str) -> bool {
    match kind {
        "doi" => publication_doi(value).as_deref() == Some(value),
        "orcid" => authors::orcid(value).ok().as_deref() == Some(value),
        "issn" => catalogue::issn(value).ok().as_deref() == Some(value),
        "arxiv" => crate::arxiv_id(value).as_deref() == Some(value),
        "openalex" => openalex::id(value, 'W').ok().as_deref() == Some(value),
        "person" => openalex::id(value, 'A').ok().as_deref() == Some(value),
        "bibcode" => {
            !value.is_empty() && value.len() <= 128 && !value.contains(char::is_whitespace)
        }
        _ => false,
    }
}

async fn identifiers(conn: &mut PgConnection, schema: i64) -> Result<Vec<Uuid>> {
    let mut query = String::from(
        "
        SELECT paper_id,scheme,value FROM scholar_paper_ids
        UNION ALL SELECT id,'orcid',orcid FROM scholar_authors WHERE orcid IS NOT NULL
        UNION ALL SELECT id,'person',openalex_id FROM scholar_authors WHERE openalex_id IS NOT NULL
        UNION ALL SELECT id,'orcid',contributor->>'orcid' FROM scholar_byline_entries
          WHERE retired_at IS NULL AND contributor->>'orcid' IS NOT NULL
        UNION ALL SELECT id,'person',contributor->>'openalex_id' FROM scholar_byline_entries
          WHERE retired_at IS NULL AND contributor->>'openalex_id' IS NOT NULL",
    );
    if schema >= 6 {
        query.push_str(
            "
          UNION ALL SELECT id,'doi',doi FROM scholar_articles
          UNION ALL SELECT journal_id,'issn',issn FROM scholar_journal_issns",
        );
    }
    let rows: Vec<(Uuid, String, String)> = sqlx::query_as(&query).fetch_all(conn).await?;
    Ok(rows
        .into_iter()
        .filter(|(_, kind, value)| !canonical(kind, value))
        .map(|(id, ..)| id)
        .collect())
}

impl Store {
    /// Inspect the trusted workspace at one point in time. No metadata from
    /// the caller's personal library is required or returned.
    pub async fn integrity(&self, baseline: Option<&IntegrityReport>) -> Result<IntegrityReport> {
        let mut tx = self.pool.begin().await?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            .execute(&mut *tx)
            .await?;
        sqlx::query("SET LOCAL TIME ZONE 'UTC'")
            .execute(&mut *tx)
            .await?;
        sqlx::query("SET LOCAL DateStyle = 'ISO, YMD'")
            .execute(&mut *tx)
            .await?;
        let schema = schema_version(&mut tx).await?;
        if let Some(old) = baseline {
            old.validate_baseline(schema)?;
        }
        let mut report = IntegrityReport {
            format: FORMAT.into(),
            schema,
            ok: true,
            domains: BTreeMap::new(),
            findings: vec![],
            changed: vec![],
        };
        let mut record = |check: &str, mut ids: Vec<Uuid>| {
            if !ids.is_empty() {
                ids.sort_unstable();
                ids.dedup();
                let count = ids.len() as i64;
                ids.truncate(5);
                report.findings.push(IntegrityFinding {
                    check: check.into(),
                    count,
                    examples: ids,
                });
            }
        };
        // Claims are digested with the checksum of the snapshot they came from.
        sqlx::query("SELECT set_config('scholar.profile_curator','on',true)")
            .execute(&mut *tx)
            .await?;
        record("canonical_identifier", identifiers(&mut tx, schema).await?);
        for &(since, check, query) in CHECKS {
            if since <= schema {
                record(check, sqlx::query_scalar(query).fetch_all(&mut *tx).await?);
            }
        }
        for &(since, name, projection) in DOMAINS {
            if since > schema {
                continue;
            }
            // Sort fixed-width row hashes instead of relying on locale, row
            // order, or a delimiter that could also occur inside the evidence.
            let query = format!("SELECT count(*) AS rows,
                encode(sha256(coalesce(string_agg(h,''::bytea ORDER BY h),''::bytea)), 'hex') AS sha256
                FROM (SELECT sha256(convert_to(to_jsonb(t)::text, 'UTF8')) h FROM ({projection}) t) s");
            let digest: IntegrityDigest = sqlx::query_as(&query).fetch_one(&mut *tx).await?;
            if baseline
                .and_then(|b| b.domains.get(name))
                .is_some_and(|old| old != &digest)
            {
                report.changed.push(name.into());
            }
            report.domains.insert(name.into(), digest);
        }
        tx.commit().await?;
        report.ok = report.changed.is_empty() && report.findings.is_empty();
        Ok(report)
    }
}
