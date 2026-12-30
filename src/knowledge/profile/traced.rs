//! Sources a person or a companion brings: public pages, CVs and saved copies.
//! The service never fetches them. It checks who a text is about before any
//! of its claims may support a fact, and it checks every quote.
use super::compare::{words, Origin};
use super::sources::{self, Draft, Record};
use crate::knowledge::{discovery, Error, Result, Store};
use reqwest::Url;
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::PgConnection;
use std::collections::BTreeSet;
use uuid::Uuid;

const MAX_SOURCES: i64 = 40;
const MAX_CLAIMS: usize = 200;
const MAX_TEXT: usize = 512 * 1024;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SourceInput {
    pub kind: String,
    pub locator: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClaimInput {
    pub predicate: String,
    pub value: Value,
    pub quote: String,
    #[serde(default)]
    pub location: Option<String>,
    #[serde(default)]
    pub labels: Option<Value>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SnapshotInput {
    /// `agent`, `assisted` or `upload`.
    pub method: String,
    pub text: String,
    pub extractor: String,
    #[serde(default)]
    pub claims: Vec<ClaimInput>,
}

#[derive(Debug, Clone, Copy, PartialEq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SourceVerdict {
    /// The source is about this person.
    Bind,
    /// The source is about someone else. Its claims support nothing.
    Reject,
    /// Nobody can read the source. It stops counting as pending.
    Unreachable,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SourceDecision {
    pub decision: SourceVerdict,
    pub expected_revision: i64,
    pub evidence: String,
    /// A curator may say who wrote the source. An agent never can.
    #[serde(default)]
    pub origin: Option<Origin>,
}

fn assisted_host(host: &str) -> Option<&'static str> {
    if host == "linkedin.com" || host.ends_with(".linkedin.com") {
        Some("linkedin")
    } else if host.starts_with("scholar.google.") {
        Some("google_scholar")
    } else {
        None
    }
}

/// Check where a source lives. Returns the saved locator, kind and how it is
/// collected. Google Scholar and LinkedIn are read only from a copy a person
/// saved, so no automated request goes to them.
fn locate(kind: &str, raw: &str) -> Result<(String, &'static str, &'static str)> {
    let invalid = |why: &str| Error::Invalid(why.to_owned());
    let raw = raw.trim();
    if matches!(kind, "cv" | "thesis") {
        if let Some(digest) = raw.strip_prefix("upload:") {
            let hex = digest.len() == 64
                && digest
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
            return if hex {
                Ok((raw.to_owned(), fixed(kind), "upload"))
            } else {
                Err(invalid("an uploaded document is named upload:<sha256>"))
            };
        }
    }
    let mut url = Url::parse(raw).map_err(|_| invalid("the locator is not a URL"))?;
    url.set_fragment(None);
    let host = url.host_str().unwrap_or_default().to_ascii_lowercase();
    let public = matches!(url.scheme(), "http" | "https")
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
        && host.parse::<std::net::IpAddr>().is_err()
        && !host.starts_with('[')
        && host.contains('.')
        && ![".local", ".localhost", ".internal", ".invalid"]
            .iter()
            .any(|end| host.ends_with(end))
        && url.as_str().len() <= 2048;
    if !public {
        return Err(invalid("the locator must be a public web address"));
    }
    let found = match (kind, assisted_host(&host)) {
        ("page", None) => ("page", "agent"),
        ("cv", None) => ("cv", "agent"),
        // A thesis record names the advisor. A genealogy page names advisors
        // and students. A curator says who published each.
        ("thesis", None) => ("thesis", "agent"),
        ("genealogy", None) => ("genealogy", "agent"),
        ("linkedin", Some("linkedin")) if url.path().starts_with("/in/") => {
            ("linkedin", "assisted")
        }
        ("google_scholar", Some("google_scholar"))
            if url.path() == "/citations" && url.query_pairs().any(|(k, _)| k == "user") =>
        {
            ("google_scholar", "assisted")
        }
        ("page" | "cv" | "thesis" | "genealogy", Some(_)) => {
            return Err(invalid(
                "register a LinkedIn or Google Scholar profile under its own kind",
            ))
        }
        ("linkedin" | "google_scholar", _) => {
            return Err(invalid("the address is not a profile on that site"))
        }
        _ => return Err(invalid("unknown source kind")),
    };
    Ok((url.to_string(), found.0, found.1))
}

/// ORCID iDs printed in a text.
fn orcids(text: &str) -> BTreeSet<String> {
    let bytes = text.as_bytes();
    let digit = |i: usize| bytes.get(i).is_some_and(u8::is_ascii_digit);
    let mut found = BTreeSet::new();
    for start in 0..bytes.len().saturating_sub(18) {
        let shaped = (0..19).all(|k| match k {
            4 | 9 | 14 => bytes[start + k] == b'-',
            18 => digit(start + k) || bytes[start + k] == b'X',
            _ => digit(start + k),
        });
        let bounded = (start == 0 || !(digit(start - 1) || bytes[start - 1] == b'-'))
            && !(digit(start + 19) || bytes.get(start + 19) == Some(&b'-'));
        if shaped && bounded {
            found.insert(text[start..start + 19].to_owned());
        }
    }
    found
}

/// Decide from the text alone whether it is about this person. An ORCID that
/// belongs to someone else stops both rules. A name is never enough.
fn bind(
    text: &str,
    orcid: Option<&str>,
    works: &[(String, Vec<String>)],
) -> Option<(&'static str, String)> {
    let printed = orcids(text);
    if printed.iter().any(|id| Some(id.as_str()) != orcid) {
        return None;
    }
    if let Some(id) = orcid.filter(|id| printed.contains(*id)) {
        return Some(("identifier", format!("The text states the ORCID {id}")));
    }
    let lower = text.to_lowercase();
    let phrase = format!(" {} ", words(text));
    let listed: Vec<&str> = works
        .iter()
        .filter_map(|(title, dois)| {
            if let Some(doi) = dois.iter().find(|doi| lower.contains(doi.as_str())) {
                return Some(doi.as_str());
            }
            // A short title can occur in any text by chance.
            let key = words(title);
            (key.len() >= 25 && key.split(' ').count() >= 4 && phrase.contains(&format!(" {key} ")))
                .then_some(title.as_str())
        })
        .collect();
    (listed.len() >= 3).then(|| {
        (
            "fingerprint",
            format!(
                "The text lists {} confirmed works, including {}",
                listed.len(),
                listed[..3].join("; ")
            ),
        )
    })
}

const SOURCE: &str = "jsonb_build_object('id',s.id,'author_id',s.author_id,'kind',s.kind,
    'locator',s.locator,'origin',s.origin,'access',s.access,'binding',s.binding,
    'state',s.state,'revision',s.revision,'checked_at',s.checked_at)";

async fn source(conn: &mut PgConnection, id: Uuid) -> Result<Value> {
    sqlx::query_scalar(&format!(
        "SELECT {SOURCE} FROM scholar_profile_sources s WHERE s.id=$1"
    ))
    .bind(id)
    .fetch_optional(conn)
    .await?
    .ok_or(Error::NotFound)
}

fn fixed(kind: &str) -> &'static str {
    match kind {
        "cv" => "cv",
        "thesis" => "thesis",
        "genealogy" => "genealogy",
        "linkedin" => "linkedin",
        "google_scholar" => "google_scholar",
        _ => "page",
    }
}

impl Store {
    /// Register a place that may describe this person. It supports nothing
    /// until a text from it passes a binding check or a curator decides.
    pub async fn add_profile_source(
        &self,
        author_id: Uuid,
        input: SourceInput,
        actor: &str,
    ) -> Result<Value> {
        let (locator, kind, access) = locate(&input.kind, &input.locator)?;
        let mut tx = self.pool.begin().await?;
        let author = discovery::locked_author(&mut tx, author_id).await?;
        super::removal::open(&mut tx, author_id).await?;
        if author.orcid.is_none() && author.openalex_id.is_none() {
            return Err(Error::Invalid(
                "verify an ORCID or OpenAlex ID on the profile before collecting".into(),
            ));
        }
        let existing: Option<Uuid> = sqlx::query_scalar(
            "SELECT id FROM scholar_profile_sources WHERE author_id=$1 AND locator=$2",
        )
        .bind(author_id)
        .bind(&locator)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some(id) = existing {
            return source(&mut tx, id).await;
        }
        let held: i64 =
            sqlx::query_scalar("SELECT count(*) FROM scholar_profile_sources WHERE author_id=$1")
                .bind(author_id)
                .fetch_one(&mut *tx)
                .await?;
        if held >= MAX_SOURCES {
            return Err(Error::Conflict("this profile has too many sources".into()));
        }
        let id: Uuid = sqlx::query_scalar(
            "INSERT INTO scholar_profile_sources(author_id,kind,locator,origin,access)
             VALUES ($1,$2,$3,'self',$4) RETURNING id",
        )
        .bind(author_id)
        .bind(kind)
        .bind(&locator)
        .bind(access)
        .fetch_one(&mut *tx)
        .await?;
        super::event(
            &mut tx,
            actor,
            "source.added",
            author_id,
            &json!({"source":id,"kind":kind,"locator":locator}),
        )
        .await?;
        sources::evaluate(&mut tx, &author, None, false).await?;
        let saved = source(&mut tx, id).await?;
        tx.commit().await?;
        Ok(saved)
    }

    /// The sources of one person and what each still needs. No text and no evidence.
    pub async fn profile_sources(&self, author_id: Uuid) -> Result<Value> {
        let mut conn = self.pool.acquire().await?;
        sqlx::query_scalar::<_, Uuid>(
            "SELECT id FROM scholar_authors WHERE id=$1 AND redirect_to IS NULL",
        )
        .bind(author_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or(Error::NotFound)?;
        Ok(sqlx::query_scalar(&format!(
            "SELECT coalesce(jsonb_agg({SOURCE} ORDER BY s.kind,s.locator),'[]')
             FROM scholar_profile_sources s WHERE s.author_id=$1"
        ))
        .bind(author_id)
        .fetch_one(&mut *conn)
        .await?)
    }

    /// Save one reading of a source with the claims extracted from it. A claim
    /// whose quote is not in the text is discarded. An unbound source is bound
    /// only by what the text itself shows.
    pub async fn submit_profile_snapshot(
        &self,
        source_id: Uuid,
        input: SnapshotInput,
        actor: &str,
    ) -> Result<Value> {
        let invalid = |why: &str| Error::Invalid(why.to_owned());
        let named = |s: &str| {
            s.split_once('/').is_some_and(|(name, version)| {
                !name.is_empty()
                    && name.len() <= 48
                    && name.bytes().all(|b| {
                        b.is_ascii_lowercase() || b.is_ascii_digit() || b"-_.".contains(&b)
                    })
                    && !version.is_empty()
                    && version.len() <= 8
                    && version.bytes().all(|b| b.is_ascii_digit())
            })
        };
        if !named(&input.extractor) {
            return Err(invalid("name the extractor as name/version"));
        }
        if input.claims.len() > MAX_CLAIMS {
            return Err(invalid("too many claims for one text"));
        }
        if input.text.trim().is_empty() || input.text.len() > MAX_TEXT {
            return Err(invalid("the text is empty or longer than 512 KiB"));
        }
        if input
            .text
            .chars()
            .any(|c| c.is_control() && !matches!(c, '\n' | '\t'))
        {
            return Err(invalid("the text holds control characters"));
        }
        let mut tx = self.pool.begin().await?;
        let (author_id, kind, locator, origin, access, binding): (
            Uuid,
            String,
            String,
            Origin,
            String,
            String,
        ) = sqlx::query_as(
            "SELECT author_id,kind,locator,origin,access,binding FROM scholar_profile_sources
             WHERE id=$1",
        )
        .bind(source_id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or(Error::NotFound)?;
        // Serialize with a run, a merge and a curator decision.
        let author = discovery::locked_author(&mut tx, author_id).await?;
        super::removal::open(&mut tx, author_id).await?;
        let method = match (input.method.as_str(), access.as_str()) {
            // Only a page that may be fetched is read by an agent.
            ("agent", "agent") => "agent",
            ("assisted", "agent" | "assisted") => "assisted",
            ("upload", "upload") => "upload",
            _ => return Err(invalid("this source is not collected that way")),
        };
        if binding == "rejected" {
            return Err(Error::Conflict(
                "a curator decided this source is about someone else".into(),
            ));
        }
        sources::curator(&mut tx).await?;
        // Who published a thesis record or a genealogy page decides how much
        // it proves. A curator binds those and names the origin.
        let found = if binding == "unbound" && !matches!(kind.as_str(), "thesis" | "genealogy") {
            let works: Vec<(String, Vec<String>)> = sqlx::query_as(
                "SELECT p.title,
                    coalesce(array_agg(lower(i.value)) FILTER (WHERE i.scheme='doi'),'{}')
                 FROM scholar_authorships a JOIN scholar_papers p ON p.id=a.paper_id
                 LEFT JOIN scholar_paper_ids i ON i.paper_id=p.id
                 WHERE a.author_id=$1 AND a.status='confirmed' GROUP BY p.id,p.title",
            )
            .bind(author.id)
            .fetch_all(&mut *tx)
            .await?;
            bind(&input.text, author.orcid.as_deref(), &works)
        } else {
            None
        };
        let claims = input
            .claims
            .into_iter()
            .map(|claim| {
                let predicate = match claim.predicate.as_str() {
                    "position" => "position",
                    "identifier" => "identifier",
                    "link" => "link",
                    "mentor" => "mentor",
                    "trainee" => "trainee",
                    // Counted as discarded below.
                    _ => "unknown",
                };
                Draft {
                    predicate,
                    value: claim.value,
                    quote: claim.quote,
                    location: claim.location.filter(|l| l.len() <= 512),
                    origin,
                    labels: claim.labels.filter(Value::is_object).unwrap_or(json!({})),
                }
            })
            .collect();
        let record = Record {
            kind: fixed(&kind),
            locator,
            origin,
            access: method,
            binding: found.clone(),
            body: input.text,
            extractor: input.extractor,
            claims,
        };
        let (saved, discarded) = sources::save(&mut tx, author.id, record).await?;
        // Names nothing saved resolves wait for a run to ask the registry.
        let unresolved = sources::resolve(&mut tx, author.id, false).await?.len();
        let bound = binding != "unbound" || found.is_some();
        let comparison = if bound {
            sources::reconcile(&mut tx, &author, actor, false).await?
        } else {
            sources::evaluate(&mut tx, &author, None, false).await?;
            Value::Null
        };
        super::event(
            &mut tx,
            actor,
            "source.collected",
            author.id,
            &json!({"source":source_id,"method":method,"saved":saved,"discarded":discarded,
                    "binding":found.as_ref().map(|b| b.0)}),
        )
        .await?;
        let report = json!({
            "source": source(&mut tx, source_id).await?,
            "saved": saved,
            "discarded": discarded,
            "unresolved": unresolved,
            "comparison": comparison,
        });
        tx.commit().await?;
        Ok(report)
    }

    /// A curator says who a source is about, or that nobody can read it.
    pub async fn decide_profile_source(
        &self,
        source_id: Uuid,
        decision: SourceDecision,
        actor: &str,
    ) -> Result<Value> {
        let evidence = decision.evidence.trim();
        if evidence.is_empty() || evidence.len() > 2000 {
            return Err(Error::Invalid("give the evidence for this decision".into()));
        }
        if decision
            .origin
            .is_some_and(|o| matches!(o, Origin::Publication | Origin::Registry))
            || (decision.origin.is_some() && decision.decision != SourceVerdict::Bind)
        {
            return Err(Error::Invalid(
                "a bound source is written by the person, an institution or a third party".into(),
            ));
        }
        let mut tx = self.pool.begin().await?;
        let author_id: Uuid =
            sqlx::query_scalar("SELECT author_id FROM scholar_profile_sources WHERE id=$1")
                .bind(source_id)
                .fetch_optional(&mut *tx)
                .await?
                .ok_or(Error::NotFound)?;
        let author = discovery::locked_author(&mut tx, author_id).await?;
        super::removal::open(&mut tx, author_id).await?;
        let (revision, state): (i64, String) = sqlx::query_as(
            "SELECT revision,state FROM scholar_profile_sources WHERE id=$1 FOR UPDATE",
        )
        .bind(source_id)
        .fetch_one(&mut *tx)
        .await?;
        if revision != decision.expected_revision {
            return Err(Error::Conflict(
                "the source changed since it was read".into(),
            ));
        }
        let (binding, next) = match decision.decision {
            SourceVerdict::Bind => (Some("curator"), None),
            SourceVerdict::Reject => (Some("rejected"), None),
            SourceVerdict::Unreachable if state == "pending" => (None, Some("unreachable")),
            SourceVerdict::Unreachable => {
                return Err(Error::Conflict("this source was already read".into()))
            }
        };
        sqlx::query(
            "UPDATE scholar_profile_sources SET binding=coalesce($2,binding),
                binding_evidence=CASE WHEN $2 IS NULL THEN binding_evidence ELSE $3 END,
                origin=coalesce($4,origin),state=coalesce($5,state),revision=revision+1
             WHERE id=$1",
        )
        .bind(source_id)
        .bind(binding)
        .bind(evidence)
        .bind(decision.origin)
        .bind(next)
        .execute(&mut *tx)
        .await?;
        if let Some(origin) = decision.origin {
            // The claims of a source speak with the voice of its author.
            sqlx::query(
                "UPDATE scholar_profile_claims c SET origin=$2 FROM scholar_profile_snapshots n
                 WHERE n.id=c.snapshot_id AND n.source_id=$1",
            )
            .bind(source_id)
            .bind(origin)
            .execute(&mut *tx)
            .await?;
        }
        super::event(
            &mut tx,
            actor,
            "source.decided",
            author.id,
            &json!({"source":source_id,"decision":binding.or(next),"evidence":evidence}),
        )
        .await?;
        sources::curator(&mut tx).await?;
        sources::resolve(&mut tx, author.id, false).await?;
        let comparison = sources::reconcile(&mut tx, &author, actor, false).await?;
        let report = json!({"source": source(&mut tx, source_id).await?, "comparison": comparison});
        tx.commit().await?;
        Ok(report)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_locator_is_a_public_address_and_two_sites_are_only_read_from_a_saved_copy() {
        let ok = |kind: &str, raw: &str| locate(kind, raw).unwrap();
        assert_eq!(
            ok("page", " https://example.edu/~chen/#cv "),
            ("https://example.edu/~chen/".into(), "page", "agent")
        );
        assert_eq!(ok("cv", "http://example.edu/cv.pdf").2, "agent");
        let upload = format!("upload:{}", "a1".repeat(32));
        assert_eq!(ok("cv", &upload), (upload.clone(), "cv", "upload"));
        // A thesis record and a genealogy page are public pages. A thesis can
        // also be a document someone holds.
        assert_eq!(
            ok("thesis", "https://repository.example.edu/theses/1234"),
            (
                "https://repository.example.edu/theses/1234".into(),
                "thesis",
                "agent"
            )
        );
        assert_eq!(ok("thesis", &upload), (upload.clone(), "thesis", "upload"));
        assert_eq!(
            ok("genealogy", "https://genealogy.example.org/id/7").1,
            "genealogy"
        );
        assert_eq!(
            ok("linkedin", "https://www.linkedin.com/in/mira-chen/").2,
            "assisted"
        );
        assert_eq!(
            ok(
                "google_scholar",
                "https://scholar.google.com/citations?user=abcDEF&hl=en"
            )
            .2,
            "assisted"
        );
        for (kind, raw) in [
            ("page", "https://www.linkedin.com/in/mira-chen/"),
            ("cv", "https://scholar.google.co.uk/citations?user=abc"),
            ("linkedin", "https://www.linkedin.com/company/example"),
            ("linkedin", "https://example.edu/in/mira"),
            (
                "google_scholar",
                "https://scholar.google.com/scholar?q=chen",
            ),
            ("page", "ftp://example.edu/cv"),
            ("page", "https://user:pw@example.edu/"),
            ("page", "https://example.edu:8443/"),
            ("page", "https://127.0.0.1/"),
            ("page", "https://localhost/"),
            ("page", "https://db.internal/"),
            ("page", "upload:abc"),
            ("cv", "upload:XYZ"),
            ("thesis", "https://www.linkedin.com/in/mira-chen"),
            ("lecture", "https://example.edu/notes"),
            ("genealogy", "upload:abc"),
            ("page", "not a url"),
        ] {
            assert!(locate(kind, raw).is_err(), "{kind} {raw}");
        }
    }

    #[test]
    fn a_text_binds_by_its_orcid_or_three_confirmed_works_and_never_by_a_name() {
        let mine = Some("0000-0002-1825-0097");
        let works = vec![
            (
                "Cloud layers on a rotating planet".to_owned(),
                vec!["10.1234/a.1".to_owned()],
            ),
            ("Deep jets and the shallow weather layer".to_owned(), vec![]),
            (
                "Ammonia depletion below the clouds".to_owned(),
                vec!["10.1234/c.3".to_owned()],
            ),
            ("Storms".to_owned(), vec![]),
        ];
        assert_eq!(
            orcids("x 0000-0002-1825-0097, https://orcid.org/0000-0001-5109-370X 10000-0002-1825-00971"),
            BTreeSet::from(["0000-0002-1825-0097".to_owned(), "0000-0001-5109-370X".to_owned()])
        );
        let own = "Mira Chen\nORCID 0000-0002-1825-0097\nAssociate Professor";
        assert_eq!(bind(own, mine, &works).unwrap().0, "identifier");
        // A name, a field and an institution in common are not a check.
        assert_eq!(
            bind(
                "Mira Chen, University of Example, planetary science",
                mine,
                &works
            ),
            None
        );
        let list = "Publications\nCLOUD LAYERS on a rotating planet (2024)\n\
            doi:10.1234/C.3\nDeep jets, and the shallow weather layer.\nStorms";
        let (how, why) = bind(list, mine, &works).unwrap();
        assert_eq!(how, "fingerprint");
        assert!(why.starts_with("The text lists 3 confirmed works"));
        // Two works are not enough, and a short title never counts.
        assert_eq!(
            bind(
                "Cloud layers on a rotating planet. 10.1234/c.3. Storms",
                mine,
                &works
            ),
            None
        );
        // Someone else's ORCID stops both rules.
        let namesake = format!("{list}\nORCID 0000-0001-5109-3700");
        assert_eq!(bind(&namesake, mine, &works), None);
        assert_eq!(
            bind(&format!("{own} and 0000-0001-5109-3700"), mine, &works),
            None
        );
        assert_eq!(bind(own, None, &works), None);
    }
}
