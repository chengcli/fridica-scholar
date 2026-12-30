//! Registry adapters. Each call makes one bounded request with a public
//! identifier or an institution name and turns the answer into claims. Every
//! response is untrusted data. Nothing here writes to the database.
use super::compare::{words, Origin};
use super::sources::{Draft, Organization, Record, Role};
use super::works::{Listed, Sweep, Work};
use super::PositionKind;
use crate::knowledge::{openalex, Author, Error, Result};
use reqwest::{Client, Url};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

const ORCID: &str = "https://pub.orcid.org/v3.0";
const WIKIDATA: &str = "https://www.wikidata.org/w/api.php";
const ROR: &str = "https://api.ror.org/v2/organizations";
const MAX_BYTES: usize = 4 * 1024 * 1024;
/// Labels read from Wikidata for an institution.
const LANGUAGES: &str = "en|fr|de|es|it|pt|nl";
const AGENT: &str = concat!("fridica-scholar/", env!("CARGO_PKG_VERSION"));
/// A run waits longer after this message and allows more attempts.
pub(super) const LIMITED: &str = "provider rate limit reached";

/// Registries ask automated clients for a way to reach their operator. Only
/// the operator supplies it, in SCHOLAR_CONTACT. Nothing else is ever added.
fn agent(contact: Option<&str>) -> String {
    let contact = contact.map(str::trim).filter(|c| {
        (3..=120).contains(&c.len())
            && c.bytes()
                .all(|b| b.is_ascii_graphic() && !b"()".contains(&b))
    });
    match contact {
        Some(contact) => format!("{AGENT} ({contact})"),
        None => AGENT.to_owned(),
    }
}

/// One unit of follow-up work a response makes necessary.
#[derive(Debug, Clone, PartialEq)]
pub(super) struct Planned {
    pub subject: &'static str,
    pub input: Value,
}

/// What one request produced. The run commits all of it in one transaction.
#[derive(Debug, Default)]
pub(super) struct Fetched {
    pub records: Vec<Record>,
    /// Registry records, with the name that was looked up.
    pub organizations: Vec<(Organization, Option<String>)>,
    pub follow: Vec<Planned>,
    /// The works a source lists for the person, with the source's locator.
    pub works: Option<(String, Listed)>,
    /// A short outcome for the task log. It holds counts and public identifiers.
    pub note: Value,
}

async fn get(url: Url, provider: &'static str) -> Result<Option<Value>> {
    let failed = |_| Error::Provider(provider);
    let http = Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(20))
        .user_agent(agent(std::env::var("SCHOLAR_CONTACT").ok().as_deref()))
        .build()
        .map_err(failed)?;
    let mut response = http
        .get(url)
        .header("Accept", "application/json")
        .send()
        .await
        .map_err(failed)?;
    match response.status().as_u16() {
        200 => {}
        404 => return Ok(None),
        429 => return Err(Error::Provider(LIMITED)),
        _ => return Err(Error::Provider(provider)),
    }
    let mut body = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(failed)? {
        if body.len() + chunk.len() > MAX_BYTES {
            return Err(Error::Provider(provider));
        }
        body.extend_from_slice(&chunk);
    }
    serde_json::from_slice(&body)
        .map(Some)
        .map_err(|_| Error::Provider(provider))
}

fn text(value: &Value) -> Option<String> {
    let joined = value
        .as_str()?
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    (!joined.is_empty() && joined.len() <= 512).then_some(joined)
}

fn tokens(title: &str) -> Vec<String> {
    // "Ph. D." and "B. A." are one abbreviation each.
    let short = |word: &str| word.ends_with('.') && word.chars().count() <= 4;
    let mut joined = String::new();
    let mut previous = false;
    for word in title.split_whitespace() {
        if !(previous && short(word)) {
            joined.push(' ');
        }
        joined.push_str(word);
        previous = short(word);
    }
    joined
        .replace('.', "")
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .map(str::to_lowercase)
        .collect()
}

/// Infer the kind of a role from the wording of its title. The claim labels
/// the kind as inferred. An unrecognized title stays `other`.
pub(super) fn kind_of(title: Option<&str>, education: bool) -> PositionKind {
    use PositionKind::*;
    let words = tokens(title.unwrap_or_default());
    let has = |list: &[&str]| words.iter().any(|w| list.contains(&w.as_str()));
    let pair = |a: &str, b: &str| words.windows(2).any(|w| w[0] == a && w[1] == b);
    let postdoc = has(&["postdoc", "postdoctoral", "postdoctorate"]) || pair("post", "doctoral");
    let doctoral = has(&[
        "phd",
        "dphil",
        "doctorate",
        "doctoral",
        "scd",
        "dsc",
        "drrernat",
    ]) || pair("doctor", "of");
    if postdoc {
        return Postdoctoral;
    }
    if education {
        return if doctoral {
            Doctoral
        } else if has(&[
            "master", "masters", "msc", "ms", "ma", "meng", "mphil", "mres", "sm",
        ]) {
            Masters
        } else if has(&[
            "bachelor",
            "bachelors",
            "bsc",
            "bs",
            "ba",
            "beng",
            "ab",
            "sb",
        ]) || has(&["undergraduate"])
        {
            Undergraduate
        } else {
            Other
        };
    }
    if has(&["emeritus", "emerita"]) {
        Emeritus
    } else if has(&["visiting", "visitor", "guest", "sabbatical"]) {
        Visiting
    } else if has(&["student", "candidate"]) && (doctoral || has(&["graduate"])) {
        Doctoral
    } else if has(&["professor", "lecturer", "faculty", "instructor"]) {
        Faculty
    } else if has(&["scientist", "researcher", "fellow", "investigator"])
        || pair("research", "associate")
        || pair("research", "engineer")
        || pair("research", "staff")
    {
        ResearchStaff
    } else {
        Other
    }
}

fn span(role: &Role) -> String {
    let point = |y: Option<i32>, m: Option<i32>| match (y, m) {
        (Some(y), Some(m)) => format!("{y}-{m:02}"),
        (Some(y), None) => y.to_string(),
        _ => "unknown".into(),
    };
    let end = if role.ongoing {
        "present".into()
    } else {
        point(role.end_year, role.end_month)
    };
    format!("{} to {end}", point(role.start_year, role.start_month))
}

fn labels(inferred_kind: bool) -> Value {
    json!({"institution":"observed","dates":"observed",
           "kind": if inferred_kind { "inferred" } else { "observed" }})
}

// ---------------------------------------------------------------- ORCID

pub(super) async fn orcid(author: &Author) -> Result<Fetched> {
    let Some(id) = &author.orcid else {
        return Ok(skipped("the profile has no ORCID"));
    };
    let url = Url::parse(&format!("{ORCID}/{id}/record")).expect("fixed ORCID origin");
    match get(url, "ORCID request failed").await? {
        Some(record) => orcid_record(id, &record),
        None => Ok(skipped("ORCID has no public record for this identifier")),
    }
}

fn skipped(reason: &str) -> Fetched {
    Fetched {
        note: json!({"skipped": reason}),
        ..Fetched::default()
    }
}

fn orcid_date(value: &Value) -> (Option<i32>, Option<i32>) {
    let part = |key: &str| {
        value[key]["value"]
            .as_str()
            .and_then(|v| v.parse::<i32>().ok())
    };
    let year = part("year").filter(|y| (1000..=9999).contains(y));
    (
        year,
        year.and(part("month")).filter(|m| (1..=12).contains(m)),
    )
}

/// Who added an entry. An entry the person typed or approved is their own
/// statement. An entry a member organization wrote without them is that
/// organization's.
fn orcid_origin(id: &str, source: &Value) -> Origin {
    let own = |key: &str| source[key]["path"].as_str() == Some(id);
    if own("source-orcid") || own("assertion-origin-orcid") {
        Origin::Own
    } else if source["source-client-id"]["path"].is_string() {
        Origin::Institution
    } else {
        Origin::ThirdParty
    }
}

fn orcid_record(id: &str, record: &Value) -> Result<Fetched> {
    if record["orcid-identifier"]["path"].as_str() != Some(id) {
        return Err(Error::Provider("ORCID returned a different record"));
    }
    let locator = format!("https://orcid.org/{id}");
    if !record["history"]["deactivation-date"].is_null() {
        return Ok(skipped("the ORCID record is deactivated"));
    }
    let mut lines = vec![format!("ORCID record {id}")];
    let mut claims = Vec::new();
    let activities = &record["activities-summary"];
    for (section, summary, education) in [
        ("employments", "employment-summary", false),
        ("invited-positions", "invited-position-summary", false),
        ("educations", "education-summary", true),
        ("qualifications", "qualification-summary", true),
    ] {
        let groups = activities[section]["affiliation-group"].as_array();
        for entry in groups.into_iter().flatten().flat_map(|g| {
            g["summaries"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|s| &s[summary])
        }) {
            let organization = &entry["organization"];
            let Some(institution) = text(&organization["name"]) else {
                continue;
            };
            let title = text(&entry["role-title"]);
            let kind = kind_of(title.as_deref(), education);
            // A certificate or licence is not a position. A degree filed
            // under qualifications is.
            if section == "qualifications"
                && !matches!(
                    kind,
                    PositionKind::Undergraduate | PositionKind::Masters | PositionKind::Doctoral
                )
            {
                continue;
            }
            let (start_year, start_month) = orcid_date(&entry["start-date"]);
            let (end_year, end_month) = orcid_date(&entry["end-date"]);
            let mut role = Role {
                institution,
                country: text(&organization["address"]["country"]),
                kind: Some(kind),
                title,
                department: text(&entry["department-name"]),
                start_year,
                start_month,
                end_year,
                end_month,
                // ORCID shows an employment without an end date as current.
                ongoing: !education && end_year.is_none(),
                studied: Some(education),
                ..Role::default()
            };
            let registry = &organization["disambiguated-organization"];
            let code = registry["disambiguated-organization-identifier"].as_str();
            match (registry["disambiguation-source"].as_str(), code) {
                (Some("ROR"), Some(code)) => role.ror = Some(code.to_owned()),
                (Some(scheme @ ("GRID" | "RINGGOLD" | "FUNDREF")), Some(code)) => {
                    let code = code.rsplit('/').next().unwrap_or(code);
                    role.ids
                        .insert(scheme.to_ascii_lowercase(), code.to_owned());
                }
                _ => {}
            }
            let origin = orcid_origin(id, &entry["source"]);
            let by = text(&entry["source"]["source-name"]["value"]).unwrap_or_default();
            let quote = format!(
                "{} | {} | {} | {} | {} | added by {by}",
                summary.trim_end_matches("-summary"),
                role.institution,
                role.department.as_deref().unwrap_or("-"),
                role.title.as_deref().unwrap_or("-"),
                span(&role),
            );
            lines.push(quote.clone());
            claims.push(Draft {
                predicate: "position",
                value: json!(role),
                quote,
                location: text(&entry["path"]),
                origin,
                labels: labels(section != "invited-positions"),
            });
        }
    }
    let person = &record["person"];
    let external = person["external-identifiers"]["external-identifier"].as_array();
    for entry in external.into_iter().flatten() {
        let scheme = match entry["external-id-type"].as_str() {
            Some("Scopus Author ID") => "scopus",
            Some("ISNI") => "isni",
            _ => continue,
        };
        let Some(value) = text(&entry["external-id-value"]) else {
            continue;
        };
        let quote = format!("identifier | {scheme} | {value}");
        lines.push(quote.clone());
        claims.push(Draft {
            predicate: "identifier",
            value: json!({"scheme":scheme,"value":value}),
            quote,
            location: text(&entry["path"]),
            origin: orcid_origin(id, &entry["source"]),
            labels: json!({}),
        });
    }
    let urls = person["researcher-urls"]["researcher-url"].as_array();
    for entry in urls.into_iter().flatten() {
        let Some(url) = text(&entry["url"]["value"]) else {
            continue;
        };
        let label = text(&entry["url-name"]).unwrap_or_default();
        let quote = format!("link | {label} | {url}");
        lines.push(quote.clone());
        claims.push(Draft {
            predicate: "link",
            value: json!({"url":url,"label":label}),
            quote,
            location: text(&entry["path"]),
            origin: orcid_origin(id, &entry["source"]),
            labels: json!({}),
        });
    }
    let note = json!({"claims": claims.len()});
    let listed = Listed {
        works: orcid_works(record),
        sweep: Sweep::Now,
    };
    Ok(Fetched {
        works: Some((locator.clone(), listed)),
        records: vec![Record {
            kind: "orcid",
            locator,
            origin: Origin::Own,
            access: "api",
            binding: Some((
                "identifier",
                format!("The profile carries the verified ORCID {id}"),
            )),
            body: lines.join("\n"),
            extractor: "orcid/1".into(),
            claims,
        }],
        note,
        ..Fetched::default()
    })
}

/// The works on an ORCID record. ORCID groups the entries that share an
/// identifier. One group is one work.
fn orcid_works(record: &Value) -> Vec<Work> {
    let groups = record["activities-summary"]["works"]["group"].as_array();
    let mut works = Vec::new();
    for group in groups.into_iter().flatten() {
        let mut work = Work::default();
        let ids = group["external-ids"]["external-id"].as_array();
        for entry in ids.into_iter().flatten() {
            // "part-of" names the journal or the book, not this work.
            if entry["external-id-relationship"].as_str() == Some("part-of") {
                continue;
            }
            let value = text(&entry["external-id-value"]);
            match entry["external-id-type"].as_str() {
                Some("doi") if work.doi.is_none() => work.doi = value,
                Some("arxiv") if work.arxiv.is_none() => work.arxiv = value,
                Some("bibcode") if work.bibcode.is_none() => work.bibcode = value,
                _ => {}
            }
        }
        if let Some(summary) = group["work-summary"].as_array().and_then(|s| s.first()) {
            work.title = text(&summary["title"]["title"]["value"]);
            work.venue = text(&summary["journal-title"]["value"]);
            work.kind = text(&summary["type"]);
            work.year = summary["publication-date"]["year"]["value"]
                .as_str()
                .and_then(|y| y.parse().ok());
        }
        works.push(work);
    }
    works
}

// ------------------------------------------------------------- OpenAlex

/// The most pages of an author's works one run reads, 200 works each.
const WORK_PAGES: i64 = 25;

/// Read one page of the author's works. The author was verified by the task
/// that planned this one.
pub(super) async fn openalex_works(input: &Value) -> Result<Fetched> {
    let (Some(author), Some(cursor)) = (input["author"].as_str(), input["cursor"].as_str()) else {
        return Err(Error::Invalid("invalid OpenAlex works task".into()));
    };
    match openalex::works_page(author, cursor).await? {
        Some(page) => openalex_page(input, &page),
        None => Ok(skipped("OpenAlex lists no works for this author")),
    }
}

fn openalex_page(input: &Value, page: &Value) -> Result<Fetched> {
    let author = input["author"].as_str().unwrap_or_default();
    let results = page["results"]
        .as_array()
        .ok_or(Error::Provider("OpenAlex returned no work list"))?;
    let bare = |v: &Value, prefix: &str| {
        v.as_str()
            .map(|s| s.strip_prefix(prefix).unwrap_or(s).to_owned())
    };
    let works: Vec<Work> = results
        .iter()
        .map(|work| Work {
            doi: text(&work["doi"]),
            arxiv: bare(&work["ids"]["arxiv"], "https://arxiv.org/abs/"),
            bibcode: None,
            openalex: bare(&work["id"], "https://openalex.org/"),
            title: text(&work["title"]),
            year: work["publication_year"].as_i64().map(|y| y as i32),
            venue: text(&work["primary_location"]["source"]["display_name"]),
            kind: text(&work["type"]),
            open_access: text(&work["best_oa_location"]["pdf_url"])
                .or_else(|| text(&work["best_oa_location"]["landing_page_url"])),
        })
        .collect();
    let number = input["page"].as_i64().unwrap_or(1);
    let next = page["meta"]["next_cursor"]
        .as_str()
        .filter(|c| !c.is_empty() && c.len() <= 2048 && Some(*c) != input["cursor"].as_str())
        // An empty page ends the list even when a cursor comes with it.
        .filter(|_| !works.is_empty());
    let more = next.is_some() && number < WORK_PAGES;
    let mut fetched = Fetched {
        note: json!({"page": number, "listed": works.len(), "truncated": next.is_some() && !more}),
        ..Fetched::default()
    };
    let sweep = match (more, input["since"].as_str()) {
        (true, _) | (false, None) => Sweep::Keep,
        (false, Some(since)) => Sweep::Since(since.to_owned()),
    };
    if let (true, Some(cursor)) = (more, next) {
        fetched.follow.push(Planned {
            subject: "openalex:works",
            input: json!({"author": author, "cursor": cursor, "since": input["since"],
                          "page": number + 1}),
        });
    }
    fetched.works = Some((
        format!("https://openalex.org/{author}"),
        Listed { works, sweep },
    ));
    Ok(fetched)
}

pub(super) async fn openalex(author: &Author) -> Result<Fetched> {
    let Some(record) = openalex::author_record(author).await? else {
        return Ok(skipped("OpenAlex has no author for this identifier"));
    };
    openalex_record(author, &record)
}

fn openalex_record(author: &Author, record: &Value) -> Result<Fetched> {
    let bare = |v: &Value, prefix: &str| {
        v.as_str()
            .map(|s| s.strip_prefix(prefix).unwrap_or(s).to_owned())
    };
    let Some(id) = bare(&record["id"], "https://openalex.org/") else {
        return Err(Error::Provider("invalid OpenAlex response"));
    };
    // Never read a record that names a different verified person.
    let theirs = bare(&record["orcid"], "https://orcid.org/");
    if let (Some(mine), Some(theirs)) = (&author.orcid, &theirs) {
        if mine != theirs {
            return Ok(skipped("the OpenAlex author carries a different ORCID"));
        }
    }
    if author.openalex_id.as_deref() != Some(id.as_str()) && theirs.is_none() {
        return Ok(skipped("the OpenAlex author is not tied to this profile"));
    }
    let mut lines = vec![format!("OpenAlex author {id}")];
    let mut claims = Vec::new();
    for entry in record["affiliations"].as_array().into_iter().flatten() {
        let institution = &entry["institution"];
        let Some(name) = text(&institution["display_name"]) else {
            continue;
        };
        let mut years: Vec<i32> = entry["years"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|y| y.as_i64().map(|y| y as i32))
            .collect();
        years.sort_unstable();
        if years.is_empty() {
            continue;
        }
        let mut role = Role {
            institution: name,
            ror: bare(&institution["ror"], "https://ror.org/"),
            country: text(&institution["country_code"]),
            years,
            ..Role::default()
        };
        if let Some(code) = bare(&institution["id"], "https://openalex.org/") {
            role.ids.insert("openalex".into(), code);
        }
        let listed: Vec<String> = role.years.iter().map(i32::to_string).collect();
        let quote = format!("papers | {} | {}", role.institution, listed.join(" "));
        lines.push(quote.clone());
        claims.push(Draft {
            predicate: "presence",
            value: json!(role),
            quote,
            location: None,
            origin: Origin::Publication,
            labels: json!({"institution":"observed","dates":"contextual"}),
        });
    }
    let evidence = if author.openalex_id.as_deref() == Some(id.as_str()) {
        format!("The profile carries the OpenAlex author {id}")
    } else {
        format!("OpenAlex author {id} states the profile's verified ORCID")
    };
    let note = json!({"claims": claims.len(), "author": id});
    // The list of works is read page by page, one request each. The run
    // stamps the time the list started when it saves this plan.
    let pages = Planned {
        subject: "openalex:works",
        input: json!({"author": id, "cursor": "*", "since": null, "page": 1}),
    };
    Ok(Fetched {
        follow: vec![pages],
        records: vec![Record {
            kind: "openalex",
            locator: format!("https://openalex.org/{id}"),
            origin: Origin::Publication,
            access: "api",
            binding: Some(("identifier", evidence)),
            body: lines.join("\n"),
            extractor: "openalex/1".into(),
            claims,
        }],
        note,
        ..Fetched::default()
    })
}

// ------------------------------------------------------------- Wikidata

/// One Wikidata call. `part` is the JSON pointer the answer must contain.
async fn wikidata(query: &[(&str, &str)], part: &str) -> Result<Value> {
    const FAILED: &str = "Wikidata request failed";
    let mut url = Url::parse(WIKIDATA).expect("fixed Wikidata origin");
    url.query_pairs_mut()
        .extend_pairs(query)
        // Ask the servers to refuse the call while their replicas lag.
        .append_pair("maxlag", "5")
        .append_pair("format", "json");
    let answer = get(url, FAILED).await?.ok_or(Error::Provider(FAILED))?;
    wikidata_answer(answer, part)
}

/// MediaWiki reports a throttled or overloaded server inside a successful
/// response. Such an answer is a failure to retry, never an empty result.
fn wikidata_answer(answer: Value, part: &str) -> Result<Value> {
    if let Some(code) = answer["error"]["code"].as_str() {
        let busy = matches!(code, "ratelimited" | "maxlag" | "readonly")
            || code.contains("too-busy")
            || code.contains("poolcounter");
        return Err(Error::Provider(if busy {
            LIMITED
        } else {
            "Wikidata request failed"
        }));
    }
    if answer.pointer(part).is_none() || !answer["warnings"]["search"].is_null() {
        return Err(Error::Provider("Wikidata request failed"));
    }
    Ok(answer)
}

/// Find the entity that states this ORCID. Two entities are never chosen between.
pub(super) async fn wikidata_search(author: &Author) -> Result<Fetched> {
    let Some(id) = &author.orcid else {
        return Ok(skipped("the profile has no ORCID"));
    };
    let search = format!("haswbstatement:P496={id}");
    let query = [
        ("action", "query"),
        ("list", "search"),
        ("srlimit", "3"),
        ("srsearch", search.as_str()),
    ];
    let answer = wikidata(&query, "/query/search").await?;
    Ok(wikidata_hits(&answer))
}

fn entity_id(value: &Value) -> Option<String> {
    let id = value.as_str()?;
    let digits = id.strip_prefix('Q')?;
    (!digits.is_empty() && digits.len() <= 12 && digits.bytes().all(|b| b.is_ascii_digit()))
        .then(|| id.to_owned())
}

fn wikidata_hits(answer: &Value) -> Fetched {
    let hits: Vec<String> = answer["query"]["search"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|hit| entity_id(&hit["title"]))
        .collect();
    match hits.as_slice() {
        [] => skipped("no Wikidata entity states this ORCID"),
        [only] => Fetched {
            follow: vec![Planned {
                subject: "wikidata:entity",
                input: json!({"id": only}),
            }],
            note: json!({"entity": only}),
            ..Fetched::default()
        },
        many => Fetched {
            note: json!({"skipped":"several Wikidata entities state this ORCID","entities":many}),
            ..Fetched::default()
        },
    }
}

/// Statements read from the person's entity. Institutions and degrees are
/// still entity identifiers. A second request names them.
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub(super) struct Statement {
    property: String,
    target: String,
    degree: Option<String>,
    start: (Option<i32>, Option<i32>),
    end: (Option<i32>, Option<i32>),
    /// What the statement cites: `orcid`, `other` or `none`.
    #[serde(default)]
    reference: String,
}

/// Wikidata imports many statements from ORCID records. A statement whose
/// every reference leads back to an ORCID record repeats the person. It is
/// not a second origin, and the record itself is the better copy.
fn reference(claim: &Value) -> &'static str {
    let from_orcid = |reference: &Value| {
        let snaks = &reference["snaks"];
        !snaks["P496"].is_null()
            || snaks.as_object().is_some_and(|all| {
                all.values()
                    .flat_map(|list| list.as_array().into_iter().flatten())
                    .filter_map(|snak| snak["datavalue"]["value"].as_str())
                    .any(|value| value.contains("orcid.org"))
            })
    };
    match claim["references"].as_array().map(Vec::as_slice) {
        None | Some([]) => "none",
        Some(all) if all.iter().all(from_orcid) => "orcid",
        Some(_) => "other",
    }
}

fn wikidata_time(snak: &Value) -> (Option<i32>, Option<i32>) {
    let value = &snak["datavalue"]["value"];
    let precision = value["precision"].as_i64().unwrap_or(0);
    let time = value["time"].as_str().unwrap_or_default();
    let mut parts = time.trim_start_matches('+').split('-');
    let year = parts.next().and_then(|y| y.parse::<i32>().ok());
    let month = parts.next().and_then(|m| m.parse::<i32>().ok());
    let year = year.filter(|y| precision >= 9 && (1000..=9999).contains(y));
    (
        year,
        year.and(month)
            .filter(|m| precision >= 10 && (1..=12).contains(m)),
    )
}

fn snak_text(snak: &Value) -> Option<String> {
    text(&snak["datavalue"]["value"])
}

pub(super) async fn wikidata_entity(author: &Author, input: &Value) -> Result<Fetched> {
    let Some(id) = entity_id(&input["id"]) else {
        return Err(Error::Invalid("invalid Wikidata task".into()));
    };
    let query = [
        ("action", "wbgetentities"),
        ("ids", id.as_str()),
        ("props", "claims"),
    ];
    let answer = wikidata(&query, "/entities").await?;
    Ok(wikidata_person(author, &id, &answer["entities"][&id]))
}

fn wikidata_person(author: &Author, id: &str, entity: &Value) -> Fetched {
    let claims = &entity["claims"];
    let values = |property: &str| {
        claims[property]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|c| c["rank"] != "deprecated")
            .collect::<Vec<_>>()
    };
    // The identifier chain. The entity must state this person's ORCID and no other.
    let orcids: BTreeSet<String> = values("P496")
        .iter()
        .filter_map(|c| snak_text(&c["mainsnak"]))
        .collect();
    if author
        .orcid
        .as_ref()
        .is_none_or(|mine| orcids != BTreeSet::from([mine.clone()]))
    {
        return skipped("the Wikidata entity does not state exactly this ORCID");
    }
    let mut statements = Vec::new();
    for property in ["P108", "P69"] {
        for claim in values(property) {
            let Some(target) = entity_id(&claim["mainsnak"]["datavalue"]["value"]["id"]) else {
                continue;
            };
            let qualifier = |p: &str| claim["qualifiers"][p].get(0).cloned().unwrap_or_default();
            statements.push(Statement {
                property: property.to_owned(),
                target,
                degree: entity_id(&qualifier("P512")["datavalue"]["value"]["id"]),
                start: wikidata_time(&qualifier("P580")),
                end: wikidata_time(&qualifier("P582")),
                reference: reference(claim).to_owned(),
            });
        }
    }
    let mut identifiers = BTreeMap::new();
    let mut repeated = Vec::new();
    for (property, scheme) in [
        ("P549", "mgp"),
        ("P1153", "scopus"),
        ("P213", "isni"),
        ("P1960", "google_scholar"),
    ] {
        // Two values in one scheme are left for a person to sort out.
        if let [only] = values(property).as_slice() {
            if let Some(value) = snak_text(&only["mainsnak"]) {
                identifiers.insert(scheme, value);
                if reference(only) == "orcid" {
                    repeated.push(scheme);
                }
            }
        }
    }
    let mut wanted: BTreeSet<&str> = statements.iter().map(|s| s.target.as_str()).collect();
    wanted.extend(statements.iter().filter_map(|s| s.degree.as_deref()));
    // Doctoral advisors and students. They are named after the institutions,
    // so a long list of students cannot crowd an institution out.
    let mut people = Vec::new();
    for property in ["P184", "P185"] {
        for claim in values(property) {
            let Some(target) = entity_id(&claim["mainsnak"]["datavalue"]["value"]["id"]) else {
                continue;
            };
            let qualifier = |p: &str| claim["qualifiers"][p].get(0).cloned().unwrap_or_default();
            people.push(Statement {
                property: property.to_owned(),
                target,
                degree: None,
                start: (None, None),
                end: wikidata_time(&qualifier("P582")),
                reference: reference(claim).to_owned(),
            });
        }
    }
    let mut wanted: Vec<&str> = wanted.into_iter().collect();
    for person in &people {
        if !wanted.contains(&person.target.as_str()) {
            wanted.push(&person.target);
        }
    }
    wanted.truncate(50);
    let count = statements.len() + people.len();
    let statements: Vec<&Statement> = statements.iter().chain(&people).collect();
    Fetched {
        note: json!({"entity": id, "statements": count}),
        follow: vec![Planned {
            subject: "wikidata:names",
            input: json!({"id":id,"statements":statements,"identifiers":identifiers,
                          "repeated":repeated,"entities":wanted}),
        }],
        ..Fetched::default()
    }
}

/// Name the institutions and degrees, then state the claims.
pub(super) async fn wikidata_names(input: &Value) -> Result<Fetched> {
    let wanted: Vec<String> = input["entities"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(entity_id)
        .take(50)
        .collect();
    let names = if wanted.is_empty() {
        json!({})
    } else {
        let ids = wanted.join("|");
        let query = [
            ("action", "wbgetentities"),
            ("ids", ids.as_str()),
            ("props", "labels|claims"),
            ("languages", LANGUAGES),
        ];
        wikidata(&query, "/entities").await?["entities"].take()
    };
    wikidata_record(input, &names)
}

fn cited(reference: &str) -> &'static str {
    match reference {
        "orcid" => "cites the ORCID record",
        "none" => "cites nothing",
        _ => "cites another source",
    }
}

fn wikidata_record(input: &Value, names: &Value) -> Result<Fetched> {
    let invalid = || Error::Invalid("invalid Wikidata task".into());
    let id = entity_id(&input["id"]).ok_or_else(invalid)?;
    let statements: Vec<Statement> =
        serde_json::from_value(input["statements"].clone()).map_err(|_| invalid())?;
    let label = |entity: &str| text(&names[entity]["labels"]["en"]["value"]);
    let first =
        |entity: &str, property: &str| snak_text(&names[entity]["claims"][property][0]["mainsnak"]);
    let mut organizations = BTreeMap::new();
    let mut copies = 0;
    let mut lines = vec![format!("Wikidata entity {id}")];
    let mut claims = vec![Draft {
        predicate: "identifier",
        value: json!({"scheme":"wikidata","value":id}),
        quote: lines[0].clone(),
        location: None,
        origin: Origin::ThirdParty,
        labels: json!({}),
    }];
    for statement in &statements {
        if matches!(statement.property.as_str(), "P184" | "P185") {
            // A person Wikidata could not name is left out.
            let Some(name) = label(&statement.target) else {
                continue;
            };
            let advisor = statement.property == "P184";
            let mut ids = BTreeMap::from([("wikidata", statement.target.clone())]);
            for (property, scheme) in [("P496", "orcid"), ("P549", "mgp")] {
                // Two values in one scheme identify nobody.
                let stated = &names[&statement.target]["claims"][property];
                if let Some([only]) = stated.as_array().map(Vec::as_slice) {
                    if let Some(value) = snak_text(&only["mainsnak"]) {
                        ids.insert(scheme, value);
                    }
                }
            }
            let quote = format!(
                "{} | {name} ({}) | {}",
                if advisor {
                    "doctoral advisor"
                } else {
                    "doctoral student"
                },
                statement.target,
                cited(&statement.reference),
            );
            lines.push(quote.clone());
            let mut value = json!({"name":name,"kind":"doctoral_advisor","ids":ids});
            if let Some(year) = statement.end.0 {
                value["year"] = json!(year);
            }
            claims.push(Draft {
                predicate: if advisor { "mentor" } else { "trainee" },
                value,
                quote,
                location: Some(format!("{id}#{}", statement.property)),
                origin: Origin::ThirdParty,
                labels: json!({}),
            });
            continue;
        }
        let Some(institution) = label(&statement.target) else {
            continue;
        };
        let education = statement.property == "P69";
        let degree = statement.degree.as_deref().and_then(label);
        let mut role = Role {
            institution,
            ror: first(&statement.target, "P6782"),
            kind: Some(match &degree {
                Some(degree) => kind_of(Some(degree), true),
                // An employer statement carries no title.
                None => PositionKind::Other,
            }),
            title: degree,
            start_year: statement.start.0,
            start_month: statement.start.1,
            end_year: statement.end.0,
            end_month: statement.end.1,
            studied: Some(education),
            ..Role::default()
        };
        role.ids.insert("wikidata".into(), statement.target.clone());
        if let Some(ror) = &role.ror {
            // The institution's name in other languages finds it when another
            // source prints that name.
            let aliases = LANGUAGES
                .split('|')
                .filter_map(|language| text(&names[&statement.target]["labels"][language]["value"]))
                .collect();
            let known = Organization {
                ror: ror.clone(),
                name: role.institution.clone(),
                aliases,
                ..Organization::default()
            };
            organizations.insert(ror.clone(), (known, None));
        }
        if let Some(grid) = first(&statement.target, "P2427") {
            role.ids.insert("grid".into(), grid);
        }
        let quote = format!(
            "{} | {} ({}) | {} | {} | {}",
            if education { "educated at" } else { "employer" },
            role.institution,
            statement.target,
            role.title.as_deref().unwrap_or("-"),
            span(&role),
            cited(&statement.reference),
        );
        lines.push(quote.clone());
        // A copy of the ORCID record can be older than the record. It stays
        // in the snapshot and states nothing of its own.
        if statement.reference == "orcid" {
            copies += 1;
            continue;
        }
        claims.push(Draft {
            predicate: "position",
            value: json!(role),
            quote,
            location: Some(format!("{id}#{}", statement.property)),
            origin: Origin::ThirdParty,
            labels: labels(true),
        });
    }
    let repeated = |scheme: &str| {
        let list = input["repeated"].as_array();
        list.is_some_and(|list| list.iter().any(|s| s == scheme))
    };
    for (scheme, value) in input["identifiers"].as_object().into_iter().flatten() {
        let Some(value) = text(value) else { continue };
        let reference = if repeated(scheme) { "orcid" } else { "" };
        let quote = match reference {
            "orcid" => format!("identifier | {scheme} | {value} | {}", cited(reference)),
            _ => format!("identifier | {scheme} | {value}"),
        };
        lines.push(quote.clone());
        if reference == "orcid" {
            copies += 1;
            continue;
        }
        claims.push(Draft {
            predicate: "identifier",
            value: json!({"scheme":scheme,"value":value}),
            quote,
            location: None,
            origin: Origin::ThirdParty,
            labels: json!({}),
        });
    }
    let note = json!({"entity": id, "claims": claims.len(), "orcid_copies": copies});
    Ok(Fetched {
        records: vec![Record {
            kind: "wikidata",
            locator: format!("https://www.wikidata.org/wiki/{id}"),
            origin: Origin::ThirdParty,
            access: "api",
            binding: Some((
                "identifier",
                format!("Wikidata entity {id} states the profile's verified ORCID"),
            )),
            body: lines.join("\n"),
            extractor: "wikidata/1".into(),
            claims,
        }],
        organizations: organizations.into_values().collect(),
        note,
        ..Fetched::default()
    })
}

// ------------------------------------------------------------------ ROR

/// Ask the registry which organization a printed name refers to. Only a
/// single match the registry itself marks as chosen is used.
pub(super) async fn ror(input: &Value) -> Result<Fetched> {
    let Some(name) = text(&input["name"]) else {
        return Err(Error::Invalid("invalid ROR task".into()));
    };
    let mut url = Url::parse(ROR).expect("fixed ROR origin");
    url.query_pairs_mut().append_pair("affiliation", &name);
    let answer = get(url, "ROR request failed")
        .await?
        .ok_or(Error::Provider("ROR request failed"))?;
    let mut fetched = ror_match(&name, input["country"].as_str(), &answer);
    if fetched.organizations.is_empty() {
        // The affiliation matcher is tuned for full address lines. Look the
        // bare name up once more, as an exact name.
        fetched.follow.push(Planned {
            subject: "ror:search",
            input: input.clone(),
        });
    }
    Ok(fetched)
}

/// Look an organization up by name. Only one active organization that the
/// registry lists under exactly this name, in the stated country, is used.
pub(super) async fn ror_search(input: &Value) -> Result<Fetched> {
    let Some(name) = text(&input["name"]) else {
        return Err(Error::Invalid("invalid ROR task".into()));
    };
    let phrase = format!("\"{}\"", name.replace(['"', '\\'], " "));
    let mut url = Url::parse(ROR).expect("fixed ROR origin");
    url.query_pairs_mut().append_pair("query", &phrase);
    let answer = get(url, "ROR request failed")
        .await?
        .ok_or(Error::Provider("ROR request failed"))?;
    Ok(ror_named(&name, input["country"].as_str(), &answer))
}

fn ror_named(name: &str, country: Option<&str>, answer: &Value) -> Fetched {
    let wanted = words(name);
    let found: Vec<Organization> = answer["items"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(organization)
        .filter(|org| {
            org.aliases
                .iter()
                .chain([&org.name])
                .any(|n| words(n) == wanted)
        })
        .filter(|org| country.is_none_or(|c| org.country.as_deref().is_none_or(|o| o == c)))
        .collect();
    match found.as_slice() {
        [only] if !wanted.is_empty() => Fetched {
            note: json!({"name": name, "ror": only.ror}),
            organizations: vec![(only.clone(), Some(name.to_owned()))],
            ..Fetched::default()
        },
        _ => skipped("the registry lists no single organization under this exact name"),
    }
}

fn ror_match(name: &str, country: Option<&str>, answer: &Value) -> Fetched {
    let chosen: Vec<Organization> = answer["items"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|item| item["chosen"] == true)
        .filter_map(|item| organization(&item["organization"]))
        .collect();
    match chosen.as_slice() {
        [only] if country.is_none_or(|c| only.country.as_deref().is_none_or(|o| o == c)) => {
            Fetched {
                note: json!({"name": name, "ror": only.ror}),
                organizations: vec![(only.clone(), Some(name.to_owned()))],
                ..Fetched::default()
            }
        }
        [_] => skipped("the registry match is in a different country"),
        _ => skipped("the registry has no single match for this name"),
    }
}

fn organization(record: &Value) -> Option<Organization> {
    let mut ror = record["id"].as_str()?.to_owned();
    crate::knowledge::relations::normalize_ror(&mut ror).ok()?;
    if record["status"].as_str().is_some_and(|s| s != "active") {
        return None;
    }
    let names = record["names"].as_array()?;
    let typed = |n: &Value, kind: &str| {
        n["types"]
            .as_array()
            .is_some_and(|t| t.iter().any(|x| x == kind))
    };
    let name = names
        .iter()
        .find(|n| typed(n, "ror_display"))
        .and_then(|n| text(&n["value"]))?;
    // An acronym is shared by too many organizations to identify one.
    let aliases = names
        .iter()
        .filter(|n| typed(n, "label") || typed(n, "alias"))
        .filter_map(|n| text(&n["value"]))
        .take(64)
        .collect();
    let mut ids = BTreeMap::new();
    for entry in record["external_ids"].as_array().into_iter().flatten() {
        let scheme = entry["type"].as_str().unwrap_or_default();
        let value = text(&entry["preferred"]).or_else(|| text(&entry["all"][0]));
        if let (true, Some(value)) = (
            matches!(scheme, "grid" | "isni" | "wikidata" | "fundref"),
            value,
        ) {
            ids.insert(scheme.to_owned(), value);
        }
    }
    let parent_ror = record["relationships"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|r| r["type"] == "parent")
        .filter_map(|r| {
            let mut id = r["id"].as_str()?.to_owned();
            crate::knowledge::relations::normalize_ror(&mut id).ok()?;
            Some(id)
        })
        .next();
    Some(Organization {
        ror,
        name,
        aliases,
        country: text(&record["locations"][0]["geonames_details"]["country_code"]),
        kinds: record["types"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(text)
            .take(8)
            .collect(),
        parent_ror,
        ids,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_an_operator_supplied_contact_joins_the_client_name() {
        assert_eq!(agent(None), AGENT);
        assert_eq!(
            agent(Some(" https://example.org/scholar ")),
            format!("{AGENT} (https://example.org/scholar)")
        );
        for unusable in [
            "",
            "ab",
            "two words",
            "a(b)c",
            "line\nbreak",
            &"x".repeat(121),
        ] {
            assert_eq!(agent(Some(unusable)), AGENT);
        }
    }

    fn author() -> Author {
        serde_json::from_value(json!({
            "id":"00000000-0000-4000-8000-000000000001","name":"Mira Chen","aliases":[],
            "orcid":"0000-0002-1825-0097","openalex_id":"A5000000001","revision":1
        }))
        .unwrap()
    }

    #[test]
    fn titles_map_to_kinds_and_unknown_wording_stays_other() {
        use PositionKind::*;
        for (title, education, kind) in [
            ("Ph.D. in Physics", true, Doctoral),
            ("Doctor of Philosophy", true, Doctoral),
            ("M.Sc. Astronomy", true, Masters),
            ("BS", true, Undergraduate),
            ("Diploma", true, Other),
            ("Professor Emerita", false, Emeritus),
            ("Visiting Associate Professor", false, Visiting),
            ("Postdoctoral Research Fellow", false, Postdoctoral),
            ("PhD Student", false, Doctoral),
            ("Assistant Professor", false, Faculty),
            ("Staff Scientist", false, ResearchStaff),
            ("Director", false, Other),
        ] {
            assert_eq!(kind_of(Some(title), education), kind, "{title}");
        }
        assert_eq!(kind_of(None, false), Other);
    }

    fn sample() -> Value {
        let own = json!({"source-orcid":{"path":"0000-0002-1825-0097"},
                         "source-name":{"value":"Mira Chen"}});
        let employer = json!({"source-orcid":null,"source-client-id":{"path":"APP-1"},
                              "source-name":{"value":"University of Example"},
                              "assertion-origin-orcid":null});
        json!({
          "orcid-identifier":{"path":"0000-0002-1825-0097"},
          "history":{"deactivation-date":null},
          "person":{
            "external-identifiers":{"external-identifier":[
              {"external-id-type":"Scopus Author ID","external-id-value":"7007156898","source":own},
              {"external-id-type":"Loop profile","external-id-value":"1","source":own}]},
            "researcher-urls":{"researcher-url":[
              {"url-name":"Group page","url":{"value":"https://example.edu/~chen"},"source":own}]}},
          "activities-summary":{
            "employments":{"affiliation-group":[{"summaries":[{"employment-summary":{
              "source":employer,"department-name":"Physics","role-title":"Associate Professor",
              "start-date":{"year":{"value":"2019"},"month":{"value":"08"},"day":null},
              "end-date":null,"path":"/0000-0002-1825-0097/employment/1",
              "organization":{"name":" University  of Example ","address":{"country":"us"},
                "disambiguated-organization":{
                  "disambiguated-organization-identifier":"https://ror.org/05gq02987",
                  "disambiguation-source":"ROR"}}}}]}]},
            "educations":{"affiliation-group":[{"summaries":[{"education-summary":{
              "source":own,"role-title":"PhD","start-date":{"year":{"value":"2006"}},
              "end-date":{"year":{"value":"2011"}},
              "organization":{"name":"Example Tech","address":{"country":"US"},
                "disambiguated-organization":{
                  "disambiguated-organization-identifier":"5468",
                  "disambiguation-source":"RINGGOLD"}}}}]}]}}})
    }

    #[test]
    fn an_orcid_record_yields_quoted_claims_with_the_origin_of_each_entry() {
        let fetched = orcid_record("0000-0002-1825-0097", &sample()).unwrap();
        let record = &fetched.records[0];
        assert_eq!(record.locator, "https://orcid.org/0000-0002-1825-0097");
        assert_eq!(record.binding.as_ref().unwrap().0, "identifier");
        assert!(record.claims.iter().all(|c| record.body.contains(&c.quote)));
        let kinds: Vec<_> = record.claims.iter().map(|c| c.predicate).collect();
        assert_eq!(kinds, ["position", "position", "identifier", "link"]);
        let job = &record.claims[0];
        assert_eq!(job.origin, Origin::Institution);
        assert_eq!(
            job.value,
            json!({"institution":"University of Example","ror":"https://ror.org/05gq02987",
                   "country":"us","kind":"faculty","title":"Associate Professor",
                   "department":"Physics","start_year":2019,"start_month":8,"ongoing":true,
                   "studied":false})
        );
        assert_eq!(
            job.quote,
            "employment | University of Example | Physics | Associate Professor | 2019-08 to present | added by University of Example"
        );
        let degree = &record.claims[1];
        assert_eq!(degree.origin, Origin::Own);
        assert_eq!(degree.value["kind"], "doctoral");
        assert_eq!(degree.value["ids"], json!({"ringgold":"5468"}));
        assert_eq!(degree.value.get("ongoing"), None);
        assert_eq!(
            record.claims[2].value,
            json!({"scheme":"scopus","value":"7007156898"})
        );

        let mut other = sample();
        other["orcid-identifier"]["path"] = json!("0000-0001-5109-3700");
        assert!(orcid_record("0000-0002-1825-0097", &other).is_err());
        let mut closed = sample();
        closed["history"]["deactivation-date"] = json!({"value":1});
        assert!(orcid_record("0000-0002-1825-0097", &closed)
            .unwrap()
            .records
            .is_empty());
    }

    #[test]
    fn works_are_listed_with_their_own_identifiers_only() {
        let id = |kind: &str, value: &str, relation: &str| {
            json!({"external-id-type":kind,"external-id-value":value,
                   "external-id-relationship":relation})
        };
        let record = json!({"activities-summary":{"works":{"group":[
            {"external-ids":{"external-id":[
                id("doi","10.1234/layers","self"), id("issn","0264-3561","part-of"),
                id("bibcode","2022Icar..380k5001C","self")]},
             "work-summary":[
                {"title":{"title":{"value":"Cloud layers"}},"type":"journal-article",
                 "journal-title":{"value":"Icarus"},
                 "publication-date":{"year":{"value":"2022"}}},
                {"title":{"title":{"value":"A second entry of the same work"}}}]},
            // A chapter carries the DOI of its book as "part-of". It is not the chapter's.
            {"external-ids":{"external-id":[id("doi","10.1234/book","part-of")]},
             "work-summary":[{"title":{"title":{"value":"A chapter"}}}]}]}}});
        let works = orcid_works(&record);
        assert_eq!(works.len(), 2);
        assert_eq!(works[0].doi.as_deref(), Some("10.1234/layers"));
        assert_eq!(works[0].bibcode.as_deref(), Some("2022Icar..380k5001C"));
        assert_eq!(
            (
                works[0].title.as_deref(),
                works[0].year,
                works[0].venue.as_deref()
            ),
            (Some("Cloud layers"), Some(2022), Some("Icarus"))
        );
        assert_eq!(
            (works[1].doi.as_deref(), works[1].title.as_deref()),
            (None, Some("A chapter"))
        );
        assert!(orcid_works(&json!({})).is_empty());

        // OpenAlex pages follow each other until the list ends.
        let task = json!({"author":"A5000000001","cursor":"*","since":"2026-12-30 10:00:00+00",
                          "page":1});
        let page = json!({"meta":{"next_cursor":"abc"},"results":[
            {"id":"https://openalex.org/W1","doi":"https://doi.org/10.1234/layers",
             "ids":{"arxiv":"https://arxiv.org/abs/2201.00001"},"title":"Cloud layers",
             "publication_year":2022,"type":"article",
             "primary_location":{"source":{"display_name":"Icarus"}},
             "best_oa_location":{"pdf_url":"https://example.org/layers.pdf"}}]});
        let first = openalex_page(&task, &page).unwrap();
        let (locator, listed) = first.works.unwrap();
        assert_eq!(locator, "https://openalex.org/A5000000001");
        assert_eq!(listed.sweep, Sweep::Keep);
        assert_eq!(listed.works[0].openalex.as_deref(), Some("W1"));
        assert_eq!(listed.works[0].arxiv.as_deref(), Some("2201.00001"));
        assert_eq!(
            listed.works[0].open_access.as_deref(),
            Some("https://example.org/layers.pdf")
        );
        assert_eq!(
            first.follow,
            vec![Planned {
                subject: "openalex:works",
                input: json!({"author":"A5000000001","cursor":"abc",
                              "since":"2026-12-30 10:00:00+00","page":2}),
            }]
        );
        // The last page removes what the list no longer has.
        let last = json!({"meta":{"next_cursor":null},"results":[]});
        let done = openalex_page(&first.follow[0].input, &last).unwrap();
        assert!(done.follow.is_empty());
        assert_eq!(
            done.works.unwrap().1.sweep,
            Sweep::Since("2026-12-30 10:00:00+00".into())
        );
        // A run stops after a fixed number of pages and says so.
        let mut late = task.clone();
        late["page"] = json!(WORK_PAGES);
        let capped = openalex_page(&late, &page).unwrap();
        assert!(capped.follow.is_empty());
        assert_eq!(capped.note["truncated"], true);
        assert_eq!(
            capped.works.unwrap().1.sweep,
            Sweep::Since("2026-12-30 10:00:00+00".into())
        );
        assert!(openalex_page(&task, &json!({"error":"x"})).is_err());
    }

    #[test]
    fn openalex_years_are_presence_and_another_orcid_is_never_read() {
        let record = json!({"id":"https://openalex.org/A5000000001",
            "orcid":"https://orcid.org/0000-0002-1825-0097",
            "affiliations":[
              {"institution":{"id":"https://openalex.org/I1","ror":"https://ror.org/05gq02987",
                "display_name":"University of Example","country_code":"US"},"years":[2021,2019,2020]},
              {"institution":{"display_name":"Nowhere"},"years":[]}]});
        let fetched = openalex_record(&author(), &record).unwrap();
        let claims = &fetched.records[0].claims;
        assert_eq!(claims.len(), 1);
        assert_eq!(
            (claims[0].predicate, claims[0].origin),
            ("presence", Origin::Publication)
        );
        assert_eq!(claims[0].value["years"], json!([2019, 2020, 2021]));
        assert_eq!(
            claims[0].quote,
            "papers | University of Example | 2019 2020 2021"
        );

        let mut theirs = record.clone();
        theirs["orcid"] = json!("https://orcid.org/0000-0001-5109-3700");
        assert!(openalex_record(&author(), &theirs)
            .unwrap()
            .records
            .is_empty());
        // Without the profile's own identifier or a matching ORCID nothing binds it.
        let mut loose = record;
        loose["id"] = json!("https://openalex.org/A777");
        loose["orcid"] = Value::Null;
        assert!(openalex_record(&author(), &loose)
            .unwrap()
            .records
            .is_empty());
    }

    fn time(text: &str, precision: i64) -> Value {
        json!([{"datavalue":{"value":{"time":text,"precision":precision}}}])
    }

    #[test]
    fn wikidata_needs_one_entity_stating_exactly_this_orcid() {
        let hits = |titles: &[&str]| json!({"query":{"search": titles.iter().map(|t| json!({"title":t})).collect::<Vec<_>>()}});
        assert_eq!(
            wikidata_hits(&hits(&["Q42"])).follow,
            vec![Planned {
                subject: "wikidata:entity",
                input: json!({"id":"Q42"})
            }]
        );
        assert!(wikidata_hits(&hits(&["Q42", "Q43"])).follow.is_empty());
        assert!(wikidata_hits(&hits(&[])).follow.is_empty());
        assert!(wikidata_hits(&hits(&["Talk:Q42"])).follow.is_empty());

        let orcid = |value: &str| json!({"mainsnak":{"datavalue":{"value":value}}});
        let entity = json!({"claims":{
            "P496":[orcid("0000-0002-1825-0097")],
            "P108":[{"mainsnak":{"datavalue":{"value":{"id":"Q100"}}},
                     "qualifiers":{"P580":time("+2019-08-00T00:00:00Z",10)}},
                    {"rank":"deprecated","mainsnak":{"datavalue":{"value":{"id":"Q999"}}}}],
            "P69":[{"mainsnak":{"datavalue":{"value":{"id":"Q200"}}},
                    "qualifiers":{"P512":[{"datavalue":{"value":{"id":"Q752297"}}}],
                                  "P582":time("+2011-00-00T00:00:00Z",9)}}],
            "P549":[orcid("12345")],
            "P1153":[orcid("1"),orcid("2")]}});
        let fetched = wikidata_person(&author(), "Q42", &entity);
        let input = &fetched.follow[0].input;
        assert_eq!(input["entities"], json!(["Q100", "Q200", "Q752297"]));
        assert_eq!(input["identifiers"], json!({"mgp":"12345"}));
        assert_eq!(input["statements"][0]["start"], json!([2019, 8]));

        let mut shared = entity.clone();
        shared["claims"]["P496"] =
            json!([orcid("0000-0002-1825-0097"), orcid("0000-0001-5109-3700")]);
        assert!(wikidata_person(&author(), "Q42", &shared).follow.is_empty());

        let names = json!({
            "Q100":{"labels":{"en":{"value":"University of Example"}},
                    "claims":{"P6782":[orcid("05gq02987")]}},
            "Q200":{"labels":{"en":{"value":"Example Tech"}},"claims":{}},
            "Q752297":{"labels":{"en":{"value":"Doctor of Philosophy"}}}});
        let record = wikidata_record(input, &names).unwrap().records.remove(0);
        assert!(record.claims.iter().all(|c| record.body.contains(&c.quote)));
        assert_eq!(
            record.claims[0].value,
            json!({"scheme":"wikidata","value":"Q42"})
        );
        assert_eq!(
            record.claims[1].value,
            json!({"institution":"University of Example","ror":"05gq02987",
                   "ids":{"wikidata":"Q100"},"kind":"other","start_year":2019,"start_month":8,
                   "studied":false})
        );
        assert_eq!(record.claims[2].value["kind"], "doctoral");
        assert_eq!(record.claims[2].value["end_year"], 2011);
        assert_eq!(
            record.claims[3].value,
            json!({"scheme":"mgp","value":"12345"})
        );
        assert!(record.claims.iter().all(|c| c.origin == Origin::ThirdParty));
        assert!(record.claims[1].quote.ends_with("| cites nothing"));

        // A doctoral advisor and a student are named with their own identifiers.
        let mut trained = entity.clone();
        trained["claims"]["P184"] = json!([{"mainsnak":{"datavalue":{"value":{"id":"Q300"}}}}]);
        trained["claims"]["P185"] = json!([
            {"mainsnak":{"datavalue":{"value":{"id":"Q301"}}},
             "qualifiers":{"P582":time("+2021-00-00T00:00:00Z",9)}},
            {"mainsnak":{"datavalue":{"value":{"id":"Q302"}}}}]);
        let input = &wikidata_person(&author(), "Q42", &trained).follow[0].input;
        assert_eq!(
            input["entities"],
            json!(["Q100", "Q200", "Q752297", "Q300", "Q301", "Q302"])
        );
        let mut people = names.clone();
        people["Q300"] = json!({"labels":{"en":{"value":"Ruth Okafor"}},
            "claims":{"P496":[orcid("0000-0001-5109-3700")],"P549":[orcid("777")]}});
        people["Q301"] = json!({"labels":{"en":{"value":"Sam Park"}},
            "claims":{"P496":[orcid("0000-0002-9079-593X"),orcid("0000-0001-5109-3700")]}});
        let record = wikidata_record(input, &people).unwrap().records.remove(0);
        assert!(record.claims.iter().all(|c| record.body.contains(&c.quote)));
        let lineage: Vec<_> = record
            .claims
            .iter()
            .filter(|c| matches!(c.predicate, "mentor" | "trainee"))
            .collect();
        // The student Wikidata does not name is left out.
        assert_eq!(lineage.len(), 2);
        assert_eq!(lineage[0].predicate, "mentor");
        assert_eq!(
            lineage[0].value,
            json!({"name":"Ruth Okafor","kind":"doctoral_advisor",
                   "ids":{"mgp":"777","orcid":"0000-0001-5109-3700","wikidata":"Q300"}})
        );
        assert_eq!(
            lineage[0].quote,
            "doctoral advisor | Ruth Okafor (Q300) | cites nothing"
        );
        assert_eq!(
            lineage[1].value,
            json!({"name":"Sam Park","kind":"doctoral_advisor","year":2021,
                   "ids":{"wikidata":"Q301"}})
        );

        // A statement imported from the ORCID record repeats the person.
        let from_orcid = json!([{"snaks":{"P854":[{"datavalue":{"value":
            "https://pub.orcid.org/v3.0/0000-0002-1825-0097/employment/1"}}]}}]);
        let elsewhere = json!([{"snaks":{"P854":[{"datavalue":{"value":
            "https://example.edu/people/chen"}}]}}]);
        let mut imported = entity.clone();
        imported["claims"]["P108"][0]["references"] = from_orcid.clone();
        imported["claims"]["P549"][0]["references"] = json!([{"snaks":{"P496":[orcid("x")]}}]);
        imported["claims"]["P69"][0]["references"] =
            json!([from_orcid[0].clone(), elsewhere[0].clone()]);
        let input = &wikidata_person(&author(), "Q42", &imported).follow[0].input;
        assert_eq!(input["repeated"], json!(["mgp"]));
        let record = wikidata_record(input, &names).unwrap().records.remove(0);
        // The copies stay readable in the snapshot and make no claim.
        assert_eq!(record.claims.len(), 2);
        assert!(record.claims[1].quote.ends_with("| cites another source"));
        assert_eq!(record.claims[1].value["studied"], true);
        assert_eq!(record.body.matches("| cites the ORCID record").count(), 2);
    }

    #[test]
    fn ror_uses_only_one_chosen_match_in_the_stated_country() {
        let item = |ror: &str, chosen: bool, country: &str| {
            json!({"chosen":chosen,"organization":{"id":format!("https://ror.org/{ror}"),
                "status":"active","types":["education"],
                "names":[{"types":["ror_display","label"],"value":"University of Example"},
                         {"types":["alias"],"value":"Example U"},
                         {"types":["acronym"],"value":"UE"}],
                "locations":[{"geonames_details":{"country_code":country}}],
                "relationships":[{"type":"parent","id":"https://ror.org/02grkyz14"}],
                "external_ids":[{"type":"grid","preferred":"grid.1.1","all":["grid.1.1"]},
                                {"type":"other","all":["x"]}]}})
        };
        let answer =
            json!({"items":[item("05gq02987", true, "US"), item("00b16m748", false, "UZ")]});
        let fetched = ror_match("Univ. of Example", Some("US"), &answer);
        let (org, queried) = &fetched.organizations[0];
        assert_eq!(queried.as_deref(), Some("Univ. of Example"));
        assert_eq!(
            org,
            &Organization {
                ror: "05gq02987".into(),
                name: "University of Example".into(),
                aliases: vec!["University of Example".into(), "Example U".into()],
                country: Some("US".into()),
                kinds: vec!["education".into()],
                parent_ror: Some("02grkyz14".into()),
                ids: BTreeMap::from([("grid".into(), "grid.1.1".into())]),
            }
        );
        assert!(ror_match("x", Some("CA"), &answer).organizations.is_empty());
        let two = json!({"items":[item("05gq02987", true, "US"), item("00b16m748", true, "US")]});
        assert!(ror_match("x", None, &two).organizations.is_empty());
        assert!(ror_match("x", None, &json!({"items":[]}))
            .organizations
            .is_empty());

        // A name search accepts one organization listed under exactly this name.
        let listed = |ror: &str, name: &str, alias: &str, status: &str| {
            json!({"id":format!("https://ror.org/{ror}"),"status":status,
                "names":[{"types":["ror_display","label"],"value":name},
                         {"types":["alias"],"value":alias},{"types":["acronym"],"value":"UE"}],
                "locations":[{"geonames_details":{"country_code":"US"}}]})
        };
        let answer = json!({"items":[
            listed("05gq02987", "University of Example, Springfield", "Example U", "active"),
            listed("00b16m748", "University of Example, Springfield Foundation", "UESF", "active"),
            listed("02grkyz14", "University of Example Springfield", "Old", "withdrawn"),
        ]});
        let found = ror_named("University of Example Springfield", Some("US"), &answer);
        assert_eq!(found.organizations[0].0.ror, "05gq02987");
        assert_eq!(
            found.organizations[0].1.as_deref(),
            Some("University of Example Springfield")
        );
        for (name, country) in [
            ("University of Example", Some("US")),
            ("UE", Some("US")),
            ("example u", Some("CA")),
            ("", None),
        ] {
            assert!(ror_named(name, country, &answer).organizations.is_empty());
        }
        assert_eq!(
            ror_named("EXAMPLE U", None, &answer).organizations[0].0.ror,
            "05gq02987"
        );
    }

    #[test]
    fn a_wikidata_error_inside_a_successful_response_is_never_an_empty_result() {
        let limited = |code: &str| {
            matches!(
                wikidata_answer(json!({"error":{"code":code}}), "/query/search"),
                Err(Error::Provider(LIMITED))
            )
        };
        assert!(limited("ratelimited") && limited("maxlag"));
        assert!(limited("cirrussearch-too-busy-error"));
        for broken in [
            json!({"error":{"code":"internal_api_error_DBQueryError"}}),
            json!({"batchcomplete":""}),
            json!({"warnings":{"search":{"*":"incomplete"}},"query":{"search":[]}}),
        ] {
            assert!(matches!(
                wikidata_answer(broken, "/query/search"),
                Err(Error::Provider("Wikidata request failed"))
            ));
        }
        let empty = json!({"query":{"search":[]}});
        let answer = wikidata_answer(empty, "/query/search").unwrap();
        assert_eq!(
            wikidata_hits(&answer).note["skipped"],
            "no Wikidata entity states this ORCID"
        );
    }

    #[test]
    fn dotted_abbreviations_certificates_and_committee_seats_get_the_right_kind() {
        use PositionKind::*;
        for (title, education, kind) in [
            ("B. A.", true, Undergraduate),
            ("Ph. D.", true, Doctoral),
            ("Ph. D. in Physics", true, Doctoral),
            ("M. S.", true, Masters),
            ("Dr. rer. nat.", true, Doctoral),
            ("Assoc. Prof.", false, Other),
            ("Guest Scientist", false, Visiting),
            ("Users Committee", false, Other),
        ] {
            assert_eq!(kind_of(Some(title), education), kind, "{title}");
        }
    }
}
