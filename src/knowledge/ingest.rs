//! Resolve library and provider identifiers before changing any paper metadata.
use super::{Error, PaperInput, Result, Store};
use chrono::NaiveDateTime;
use serde_json::{json, Value};
use uuid::Uuid;

pub(super) fn clean(value: &mut String, limit: usize, field: &str) -> Result<()> {
    *value = value.trim().to_owned();
    if value.is_empty() || value.len() > limit || value.contains('\0') {
        return Err(Error::Invalid(format!("invalid {field}")));
    }
    Ok(())
}

const ARXIV_DOI: &str = "10.48550/arxiv.";

fn normalize_doi(raw: &str) -> Result<String> {
    let raw = raw.trim().to_ascii_lowercase();
    let doi = [
        "https://doi.org/",
        "http://doi.org/",
        "https://dx.doi.org/",
        "http://dx.doi.org/",
        "doi:",
    ]
    .iter()
    .find_map(|prefix| raw.strip_prefix(prefix))
    .unwrap_or(&raw)
    .trim();
    let valid = doi
        .strip_prefix("10.")
        .and_then(|s| s.split_once('/'))
        .is_some_and(|(prefix, suffix)| {
            (4..=9).contains(&prefix.len())
                && prefix.bytes().all(|b| b.is_ascii_digit())
                && !suffix.is_empty()
        });
    if !valid || doi.len() > 2048 || doi.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err(Error::Invalid("invalid DOI".into()));
    }
    Ok(doi.to_owned())
}

/// Return the canonical publication DOI that ingest would store, if any.
pub fn publication_doi(raw: &str) -> Option<String> {
    normalize_doi(raw)
        .ok()
        .filter(|doi| !doi.starts_with(ARXIV_DOI))
}

// The input snapshot retains the arXiv revision. Only its stable base ID
// participates in matching, including for papers identified by an arXiv DOI.
fn normalize(input: &mut PaperInput) -> Result<Option<String>> {
    clean(&mut input.title, 32768, "title")?;
    if let Some(id) = &mut input.openalex_id {
        *id = super::openalex::id(id, 'W')?;
    }
    if input.contributors.as_ref().is_some_and(|v| v.len() > 500)
        || input.topics.as_ref().is_some_and(|v| v.len() > 100)
    {
        return Err(Error::Invalid("too many contributors or topics".into()));
    }
    for c in input.contributors.iter_mut().flatten() {
        clean(&mut c.name, 512, "contributor name")?;
        if let Some(id) = &mut c.openalex_id {
            *id = super::openalex::id(id, 'A')?;
        }
        if let Some(id) = &mut c.orcid {
            *id = super::authors::orcid(id)?;
        }
        if c.affiliations.len() > 64 {
            return Err(Error::Invalid("too many institutions".into()));
        }
        for org in &mut c.affiliations {
            clean(org, 512, "institution")?;
        }
        c.affiliations.sort_unstable();
        c.affiliations.dedup();
    }
    if let Some(topics) = &mut input.topics {
        for topic in topics.iter_mut() {
            clean(topic, 512, "topic")?;
        }
        topics.sort_unstable();
        topics.dedup();
    }
    if let Some(journal) = &mut input.journal {
        clean(journal, 4096, "journal")?;
    }
    if input.year.is_some_and(|y| !(1..=9999).contains(&y)) {
        return Err(Error::Invalid("invalid publication year".into()));
    }
    if let Some(bibcode) = &mut input.bibcode {
        clean(bibcode, 128, "bibcode")?;
        if bibcode.contains(char::is_whitespace) {
            return Err(Error::Invalid("invalid bibcode".into()));
        }
    }
    if let Some(raw) = &input.doi {
        let doi = normalize_doi(raw)?;
        if let Some(preprint) = doi.strip_prefix(ARXIV_DOI) {
            if input
                .arxiv_id
                .as_ref()
                .is_some_and(|id| crate::arxiv_id(id) != crate::arxiv_id(preprint))
            {
                return Err(Error::Conflict("arXiv DOI and identifier disagree".into()));
            }
            input.arxiv_id.get_or_insert_with(|| preprint.to_owned());
            input.doi = None;
        } else {
            input.doi = Some(doi);
        }
    }
    let mut arxiv = None;
    if let Some(raw) = &mut input.arxiv_id {
        clean(raw, 256, "arXiv identifier")?;
        raw.make_ascii_lowercase();
        let base = crate::arxiv_id(raw)
            .ok_or_else(|| Error::Invalid("invalid arXiv identifier".into()))?;
        // Remove arXiv: and DOI prefixes while retaining an explicit vN.
        *raw = raw
            .trim_start_matches("arxiv:")
            .trim_start_matches("10.48550/arxiv.")
            .to_owned();
        arxiv = Some(base);
    }
    if let Some(item) = &mut input.external {
        clean(&mut item.manager, 64, "manager")?;
        item.manager.make_ascii_lowercase();
        clean(&mut item.library, 512, "library")?;
        clean(&mut item.key, 512, "item key")?;
        if item.version < 0 {
            return Err(Error::Invalid("negative item version".into()));
        }
        if let Some(value) = &item.modified_at {
            const FORMAT: &str = "%Y-%m-%d %H:%M:%S";
            let parsed = NaiveDateTime::parse_from_str(value, FORMAT);
            if value.len() != 19 || !parsed.is_ok_and(|dt| dt.format(FORMAT).to_string() == *value)
            {
                return Err(Error::Invalid(
                    "modified_at must be UTC YYYY-MM-DD HH:MM:SS".into(),
                ));
            }
        }
        for entries in [&mut item.collections, &mut item.tags] {
            for entry in entries.iter_mut() {
                clean(entry, 2048, "collection or tag")?;
            }
            entries.sort_unstable();
            entries.dedup();
        }
    } else if input.doi.is_none()
        && input.bibcode.is_none()
        && arxiv.is_none()
        && input.openalex_id.is_none()
    {
        return Err(Error::Invalid(
            "a stable identifier or external item is required".into(),
        ));
    }
    Ok(arxiv)
}

// Unsynced Zotero edits can share a version. Only strictly newer UTC
// timestamps can disambiguate different snapshots at the same version.
fn require_newer(version: i64, old: &Value, incoming: i64, new: &Value) -> Result<()> {
    let modified = old["external"]["modified_at"]
        .as_str()
        .zip(new["external"]["modified_at"].as_str())
        .is_some_and(|(a, b)| a < b);
    if incoming < version || (incoming == version && !modified) {
        return Err(Error::Conflict(
            "stale or divergent library item, refresh before retrying".into(),
        ));
    }
    Ok(())
}

pub(super) async fn ingest(store: &Store, input: PaperInput, actor: &str) -> Result<Uuid> {
    let mut tx = store.pool.begin().await?;
    let id = write(&mut tx, input, actor).await?;
    tx.commit().await?;
    Ok(id)
}

pub(super) async fn write(
    tx: &mut sqlx::PgConnection,
    mut input: PaperInput,
    actor: &str,
) -> Result<Uuid> {
    let arxiv = normalize(&mut input)?;
    let item = input.external.as_ref();
    let ids = [
        ("doi", input.doi.as_deref(), "publication"),
        ("bibcode", input.bibcode.as_deref(), "record"),
        ("arxiv", arxiv.as_deref(), "preprint"),
        ("openalex", input.openalex_id.as_deref(), "openalex"),
    ];
    let snapshot = json!(input);

    // Lock absent keys too, so simultaneous first imports cannot create two
    // papers. Sorting the locks allows overlapping imports in either order.
    let mut keys: Vec<_> = ids
        .iter()
        .filter_map(|(scheme, value, _)| value.map(|id| format!("scholar:{scheme}:{id}")))
        .collect();
    if let Some(e) = item {
        keys.push(format!(
            "scholar:external:{}",
            json!([e.manager, e.library, e.key])
        ));
    }
    sqlx::query(
        "SELECT pg_advisory_xact_lock(k) FROM
           (SELECT DISTINCT hashtextextended(id, 0) AS k FROM unnest($1::text[]) AS ids(id)
            ORDER BY k) locks",
    )
    .bind(keys)
    .execute(&mut *tx)
    .await?;

    let targets: Vec<Uuid> = sqlx::query_scalar(
        "SELECT paper_id FROM scholar_paper_ids WHERE
           (scheme = 'doi' AND value = $1) OR (scheme = 'bibcode' AND value = $2)
           OR (scheme = 'arxiv' AND value = $3) OR (scheme = 'openalex' AND value = $7)
         UNION SELECT paper_id FROM scholar_external_items
           WHERE manager = $4 AND library = $5 AND key = $6",
    )
    .bind(&input.doi)
    .bind(&input.bibcode)
    .bind(&arxiv)
    .bind(item.map(|e| &e.manager))
    .bind(item.map(|e| &e.library))
    .bind(item.map(|e| &e.key))
    .bind(&input.openalex_id)
    .fetch_all(&mut *tx)
    .await?;
    if targets.len() > 1 {
        return Err(Error::Conflict(
            "identifiers belong to different papers".into(),
        ));
    }
    let created = targets.is_empty();
    let id = targets.first().copied().unwrap_or_else(Uuid::new_v4);
    if created {
        sqlx::query("INSERT INTO scholar_papers(id,title,year,journal) VALUES ($1,$2,$3,$4)")
            .bind(id)
            .bind(&input.title)
            .bind(input.year)
            .bind(&input.journal)
            .execute(&mut *tx)
            .await?;
    } else {
        // Different known IDs can lead to this same paper.
        sqlx::query("SELECT id FROM scholar_papers WHERE id = $1 FOR NO KEY UPDATE")
            .bind(id)
            .execute(&mut *tx)
            .await?;
    }

    let mut canonical = created;
    if let Some(e) = item {
        let previous: Option<(i64, Value, bool, i64)> = sqlx::query_as(
            "SELECT version,snapshot,canonical,revision FROM scholar_external_items
             WHERE manager=$1 AND library=$2 AND key=$3",
        )
        .bind(&e.manager)
        .bind(&e.library)
        .bind(&e.key)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some((version, mut previous, owner, revision)) = previous {
            // P1 clients omit bylines. Ignore absent fields on replay, and
            // allow one-time enrichment without changing the native timestamp.
            let mut added = false;
            for key in ["contributors", "topics", "openalex_id"] {
                if previous[key].is_null() || snapshot[key].is_null() {
                    added |= previous[key].is_null() && !snapshot[key].is_null();
                    previous[key] = snapshot[key].clone();
                }
            }
            if previous == snapshot && !added {
                return Ok(id);
            }
            let upgrade = added && previous == snapshot;
            if e.expected_revision.is_some_and(|r| r != revision) {
                return Err(Error::Conflict(
                    "item changed again, refresh before retrying".into(),
                ));
            }
            for field in ["collections", "tags"] {
                previous["external"][field] = snapshot["external"][field].clone();
            }
            if previous == snapshot {
                if !upgrade && e.expected_revision.is_none() {
                    return Err(Error::MembershipConflict(revision));
                }
            } else {
                require_newer(version, &previous, e.version, &snapshot)?;
            }
            canonical = owner;
        } else if e.expected_revision.is_some() {
            return Err(Error::Conflict("no previous membership to replace".into()));
        }
    }

    let known: Vec<(String, String)> =
        sqlx::query_as("SELECT scheme,value FROM scholar_paper_ids WHERE paper_id=$1")
            .bind(id)
            .fetch_all(&mut *tx)
            .await?;
    let mut changed = created;
    let mut publication_added = false;
    for (scheme, value, kind) in ids {
        let Some(value) = value else { continue };
        if let Some((_, old)) = known.iter().find(|(s, _)| s == scheme) {
            if old != value {
                return Err(Error::Conflict(format!(
                    "paper already has a different {scheme}"
                )));
            }
        } else {
            sqlx::query("INSERT INTO scholar_paper_ids(paper_id,scheme,value) VALUES ($1,$2,$3)")
                .bind(id)
                .bind(scheme)
                .bind(value)
                .execute(&mut *tx)
                .await?;
            changed = true;
            publication_added |= scheme == "doi";
        }
        let version = if scheme == "arxiv" {
            input.arxiv_id.as_deref().unwrap_or(value)
        } else {
            value
        };
        changed |= sqlx::query(
            "INSERT INTO scholar_versions(paper_id,kind,identifier) VALUES ($1,$2,$3)
             ON CONFLICT DO NOTHING",
        )
        .bind(id)
        .bind(kind)
        .bind(version)
        .execute(&mut *tx)
        .await?
        .rows_affected()
            > 0;
    }

    // The first library owns canonical metadata unless a publication
    // supersedes the preprint. Other libraries only supply missing fields.
    if !created {
        if publication_added && !canonical {
            sqlx::query(
                "UPDATE scholar_external_items SET canonical=false WHERE paper_id=$1 AND canonical",
            )
            .bind(id)
            .execute(&mut *tx)
            .await?;
            canonical = true;
        } else if item.is_some()
            && !canonical
            && (input.doi.is_some() || !known.iter().any(|(scheme, _)| scheme == "doi"))
        {
            // A search hit can predate its first local copy. Let the first
            // matching library own corrections, without letting a preprint
            // take over a published record. The paper row is locked above.
            canonical = sqlx::query_scalar(
                "SELECT NOT EXISTS (SELECT 1 FROM scholar_external_items
                                    WHERE paper_id=$1 AND canonical)",
            )
            .bind(id)
            .fetch_one(&mut *tx)
            .await?;
        }
        let result = sqlx::query(
            "UPDATE scholar_papers SET
                title = CASE WHEN $2 THEN $3 ELSE title END,
                year = CASE WHEN $2 OR year IS NULL THEN COALESCE($4, year) ELSE year END,
                journal = CASE WHEN $2 OR journal IS NULL THEN COALESCE($5, journal) ELSE journal END
             WHERE id=$1 AND (($2 AND title <> $3)
                OR ($4::integer IS NOT NULL AND (year IS NULL OR ($2 AND year <> $4)))
                OR ($5::text IS NOT NULL AND (journal IS NULL OR ($2 AND journal <> $5))))"
        ).bind(id).bind(canonical).bind(&input.title).bind(input.year).bind(&input.journal)
            .execute(&mut *tx).await?;
        changed |= result.rows_affected() > 0;
    }
    if let Some(e) = item {
        sqlx::query(
            "INSERT INTO scholar_external_items
             (paper_id,manager,library,key,version,collections,tags,snapshot,canonical)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
             ON CONFLICT(manager,library,key) DO UPDATE SET version=EXCLUDED.version,
                collections=EXCLUDED.collections, tags=EXCLUDED.tags,
                snapshot=EXCLUDED.snapshot, canonical=EXCLUDED.canonical,
                revision=scholar_external_items.revision+1",
        )
        .bind(id)
        .bind(&e.manager)
        .bind(&e.library)
        .bind(&e.key)
        .bind(e.version)
        .bind(&e.collections)
        .bind(&e.tags)
        .bind(&snapshot)
        .bind(canonical)
        .execute(&mut *tx)
        .await?;
    }
    let source = match item {
        Some(e) => json!([e.manager, e.library, e.key]).to_string(),
        None if actor == "openalex" => "OpenAlex".into(),
        None => "Import".into(),
    };
    // Preserve metadata an older client cannot send. Explicit [] replaces
    // just the supplied field, including when clearing a deleted byline.
    let observed =
        if input.contributors.is_none() && input.topics.is_none() {
            false
        } else {
            let contributors = input.contributors.as_deref().unwrap_or_default();
            sqlx::query(
            "INSERT INTO scholar_observations AS o(paper_id,source,contributors,topics,match_keys)
             VALUES($1,$2,coalesce($3,'[]'::jsonb),coalesce($4,'{}'::text[]),$5)
             ON CONFLICT(paper_id,source) DO UPDATE
             SET contributors=coalesce($3,o.contributors), topics=coalesce($4,o.topics),
                 match_keys=CASE WHEN $3 IS NULL THEN o.match_keys ELSE excluded.match_keys END,
                 observed_at=now()
             WHERE ($3 IS NOT NULL AND o.contributors IS DISTINCT FROM $3)
                OR ($4 IS NOT NULL AND o.topics IS DISTINCT FROM $4)"
        ).bind(id).bind(&source).bind(input.contributors.as_ref().map(sqlx::types::Json))
            .bind(&input.topics).bind(super::discovery::contributor_keys(contributors))
            .execute(&mut *tx).await?.rows_affected()>0
        };
    if changed {
        sqlx::query("INSERT INTO scholar_jobs(paper_id,kind) VALUES ($1,'index')
                     ON CONFLICT(paper_id,kind) DO UPDATE SET requested_at=now(), completed_at=NULL")
            .bind(id).execute(&mut *tx).await?;
    }
    if changed || observed || item.is_some() {
        sqlx::query(
            "INSERT INTO scholar_events(actor,action,entity_id,details) VALUES ($1,$2,$3,$4)",
        )
        .bind(actor)
        .bind(if created {
            "paper.created"
        } else {
            "paper.updated"
        })
        .bind(id)
        .bind(snapshot)
        .execute(&mut *tx)
        .await?;
    }
    if observed && actor != "openalex" {
        super::discovery::observed(tx, id).await?;
    }
    Ok(id)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn paper() -> PaperInput {
        serde_json::from_value(json!({"title":"Jupiter"})).unwrap()
    }

    #[test]
    fn normalized_ids_preserve_publication_and_preprint_revision() {
        let mut p = paper();
        p.doi = Some(" HTTPS://doi.org/10.1000/AbC ".into());
        p.arxiv_id = Some("arXiv:2501.12345v2".into());
        p.bibcode = Some(" 2025PSJ.....6..109S  ".into());
        assert_eq!(normalize(&mut p).unwrap().as_deref(), Some("2501.12345"));
        assert_eq!(p.doi.as_deref(), Some("10.1000/abc"));
        assert_eq!(p.arxiv_id.as_deref(), Some("2501.12345v2"));
        assert_eq!(p.bibcode.as_deref(), Some("2025PSJ.....6..109S"));
        p.doi = Some("doi:10.48550/arXiv.2501.12345".into());
        assert_eq!(normalize(&mut p).unwrap().as_deref(), Some("2501.12345"));
        assert!(p.doi.is_none());
        p.doi = Some("10.48550/arXiv.2601.11111".into());
        assert!(matches!(normalize(&mut p), Err(Error::Conflict(_))));
    }

    #[test]
    fn weak_or_malformed_identifiers_are_rejected() {
        assert!(normalize(&mut paper()).is_err());
        for doi in [
            "10.0000/",
            "10.0000/two words",
            "10.48550/arxiv.bad",
            "1.0123/not-a-doi",
        ] {
            let mut p = paper();
            p.doi = Some(doi.into());
            assert!(matches!(normalize(&mut p), Err(Error::Invalid(_))));
        }
    }

    #[test]
    fn external_item_replay_uses_normalized_sets_and_monotone_revisions() {
        let mut p: PaperInput = serde_json::from_value(json!({
            "title":"Paper",
            "external":{"manager":"Zotero","library":"group:7","key":"TEST","version":0,
                "modified_at":"2025-12-11 08:40:15",
                "collections":["DEF","ABC","ABC"],"tags":["B","A"]}
        }))
        .unwrap();
        normalize(&mut p).unwrap();
        let old = json!(p);
        assert_eq!(old["external"]["manager"], "zotero");
        assert_eq!(old["external"]["collections"], json!(["ABC", "DEF"]));
        p.external.as_mut().unwrap().tags.reverse();
        normalize(&mut p).unwrap();
        assert_eq!(old, json!(p));
        p.title = "Changed".into();
        assert!(require_newer(0, &old, 0, &json!(p)).is_err());
        p.external.as_mut().unwrap().modified_at = Some("2025-12-11 09:10:15".into());
        normalize(&mut p).unwrap();
        let updated = json!(p);
        require_newer(0, &old, 0, &updated).unwrap();
        assert!(require_newer(0, &updated, 0, &old).is_err());
        assert!(require_newer(1, &old, 0, &updated).is_err());
        require_newer(0, &old, 1, &updated).unwrap();
        p.external.as_mut().unwrap().modified_at = Some("2025-02-31 00:00:00".into());
        assert!(normalize(&mut p).is_err());
    }
}
