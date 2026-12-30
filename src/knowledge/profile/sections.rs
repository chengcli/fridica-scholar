//! Progress of one profile, tracked per part. A single percentage would hide
//! what is missing. A state is evaluated from saved facts and never inferred
//! from an empty queue.
use super::{FactStatus, PositionKind};
use crate::knowledge::Result;
use chrono::{Datelike, NaiveDate};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use uuid::Uuid;

pub(super) const SECTIONS: [&str; 7] = [
    "identity",
    "sources",
    "employment",
    "education",
    "publications",
    "corpus",
    "lineage",
];
/// The parts a registry run can evaluate today.
pub(super) const COLLECTED: [&str; 4] = ["identity", "sources", "employment", "education"];
/// An open position counts as current for this long after it was last seen.
const FRESH_DAYS: i64 = 548;
/// A current section is reported as stale after this many days.
const RECHECK_DAYS: i32 = 180;

#[derive(Debug, Clone)]
pub(super) struct Held {
    pub id: Uuid,
    pub revision: i64,
    pub kind: PositionKind,
    pub status: FactStatus,
    pub start_year: Option<i32>,
    pub end_year: Option<i32>,
    pub current_as_of: Option<NaiveDate>,
}

#[derive(Debug, Default)]
pub(super) struct Inputs {
    /// A verified ORCID or another accepted identifier.
    pub anchor: bool,
    /// Scheme, value and status of each saved identifier.
    pub identifiers: Vec<(String, String, FactStatus)>,
    /// Identifiers a source states that already name another person.
    pub foreign: usize,
    /// UUID, binding and state of each source.
    pub sources: Vec<(Uuid, String, String)>,
    pub positions: Vec<Held>,
    /// Counts of the works bound sources list. Nothing before a source was asked.
    pub works: Option<Listing>,
    /// Who trained the person, once a source or a position says anything.
    pub lineage: Option<super::lineage::Standing>,
}

/// How the works bound sources list stand in the library.
#[derive(Debug, Default, Clone, Copy, PartialEq)]
pub(super) struct Listing {
    pub known: usize,
    /// In the library, and nobody decided whether this person wrote them.
    pub review: usize,
    /// Not in the library. They are listed, which is all this part asks.
    pub missing: usize,
}

impl Listing {
    pub fn read(summary: &Value) -> Self {
        let count = |key: &str| summary[key].as_u64().unwrap_or(0) as usize;
        Self {
            known: count("known"),
            review: count("review"),
            missing: count("missing"),
        }
    }

    /// Every known work is confirmed, rejected or listed as missing.
    pub fn state(&self) -> (&'static str, Option<String>) {
        if self.review > 0 {
            let reason = format!("{} known works await an authorship decision", self.review);
            ("review", Some(reason))
        } else {
            ("current", None)
        }
    }
}

#[derive(Debug, PartialEq)]
pub(super) struct Evaluated {
    pub section: &'static str,
    pub state: &'static str,
    pub reason: Option<String>,
    pub detail: Value,
    pub basis: String,
}

fn education(kind: PositionKind) -> bool {
    use PositionKind::*;
    matches!(kind, Undergraduate | Masters | Doctoral)
}

fn undecided(status: FactStatus) -> bool {
    use FactStatus::*;
    matches!(status, Reported | Corroborated | Conflicting)
}

fn basis<T: serde::Serialize>(value: &T) -> String {
    format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(value).expect("serializable basis"))
    )
}

fn ranges(years: &[i32]) -> String {
    let mut parts: Vec<String> = Vec::new();
    let mut i = 0;
    while i < years.len() {
        let mut j = i;
        while j + 1 < years.len() && years[j + 1] == years[j] + 1 {
            j += 1;
        }
        parts.push(if i == j {
            years[i].to_string()
        } else {
            format!("{}–{}", years[i], years[j])
        });
        i = j + 1;
    }
    parts.join(", ")
}

fn career(
    inputs: &Inputs,
    today: NaiveDate,
    teaching: bool,
) -> (&'static str, Option<String>, Value) {
    let mine: Vec<&Held> = inputs
        .positions
        .iter()
        .filter(|p| education(p.kind) == teaching && p.status != FactStatus::Rejected)
        .collect();
    let waiting = mine.iter().filter(|p| undecided(p.status)).count();
    let accepted: Vec<&&Held> = mine
        .iter()
        .filter(|p| p.status == FactStatus::Accepted)
        .collect();
    let counts = json!({"accepted": accepted.len(), "waiting": waiting});
    if waiting > 0 {
        let reason = format!("{waiting} awaiting a decision");
        return ("review", Some(reason), counts);
    }
    if accepted.is_empty() {
        return ("empty", None, counts);
    }
    if teaching {
        if accepted
            .iter()
            .any(|p| p.start_year.is_none() && p.end_year.is_none())
        {
            return ("blocked", Some("a degree has no year".into()), counts);
        }
        return ("current", None, counts);
    }
    // Every year from the first accepted position to today needs an accepted
    // position. Education counts, because a doctorate is not a gap.
    let all: Vec<&Held> = inputs
        .positions
        .iter()
        .filter(|p| p.status == FactStatus::Accepted)
        .collect();
    let fresh = |p: &Held| {
        p.current_as_of
            .is_some_and(|day| (today - day).num_days() <= FRESH_DAYS)
    };
    let last = |p: &Held| match (p.end_year, p.current_as_of) {
        (Some(year), _) => Some(year),
        (None, Some(_)) if fresh(p) => Some(today.year()),
        (None, Some(day)) => Some(day.year()),
        // An unknown end covers only the year the position started.
        (None, None) => p.start_year,
    };
    let first = all.iter().filter_map(|p| p.start_year).min();
    let gaps: Vec<i32> = first
        .map(|first| {
            (first..=today.year())
                .filter(|year| {
                    !all.iter().any(|p| {
                        p.start_year.is_some_and(|s| s <= *year)
                            && last(p).is_some_and(|e| e >= *year)
                    })
                })
                .collect()
        })
        .unwrap_or_default();
    let unseen = accepted
        .iter()
        .filter(|p| p.end_year.is_none() && !fresh(p))
        .filter_map(|p| p.current_as_of)
        .max();
    if first.is_none() {
        return (
            "blocked",
            Some("no accepted position has a start year".into()),
            counts,
        );
    }
    if let Some(day) = unseen.filter(|_| !gaps.is_empty()) {
        return (
            "stale",
            Some(format!("latest position last seen {day}")),
            counts,
        );
    }
    if !gaps.is_empty() {
        let reason = format!("no accepted position covers {}", ranges(&gaps));
        return (
            "blocked",
            Some(reason),
            json!({"accepted": accepted.len(), "waiting": 0, "gaps": gaps}),
        );
    }
    ("current", None, counts)
}

/// Evaluate the parts that depend on saved facts. `checked` says whether the
/// sources have ever been collected, including by the comparison running now.
pub(super) fn evaluate(inputs: &Inputs, today: NaiveDate, checked: bool) -> Vec<Evaluated> {
    let mut out = Vec::new();
    let waiting = inputs
        .identifiers
        .iter()
        .filter(|(_, _, status)| undecided(*status))
        .count();
    let (state, reason) = if inputs.foreign > 0 {
        let reason = format!("{} identifiers name another person", inputs.foreign);
        ("review", Some(reason))
    } else if waiting > 0 {
        ("review", Some(format!("{waiting} awaiting a decision")))
    } else if !inputs.anchor {
        ("blocked", Some("no accepted identifier".into()))
    } else {
        ("current", None)
    };
    out.push(Evaluated {
        section: "identity",
        state,
        reason,
        detail: json!({"waiting": waiting, "foreign": inputs.foreign}),
        basis: basis(&(&inputs.identifiers, inputs.foreign)),
    });

    let count = |f: &dyn Fn(&(Uuid, String, String)) -> bool| {
        inputs.sources.iter().filter(|s| f(s)).count()
    };
    // A source nobody can read needs no binding decision.
    let unbound = count(&|s| s.1 == "unbound" && s.2 != "unreachable");
    let pending = count(&|s| !matches!(s.1.as_str(), "unbound" | "rejected") && s.2 == "pending");
    let (state, reason) = if inputs.sources.is_empty() {
        ("empty", None)
    } else if unbound > 0 {
        (
            "review",
            Some(format!("{unbound} not bound to this person")),
        )
    } else if pending > 0 {
        (
            "blocked",
            Some(format!("{pending} bound sources not collected")),
        )
    } else {
        ("current", None)
    };
    out.push(Evaluated {
        section: "sources",
        state,
        reason,
        detail: json!({"total": inputs.sources.len(), "unbound": unbound, "pending": pending}),
        basis: basis(&inputs.sources),
    });

    for (section, teaching) in [("employment", false), ("education", true)] {
        let (state, reason, detail) = career(inputs, today, teaching);
        let rows: Vec<_> = inputs
            .positions
            .iter()
            .filter(|p| education(p.kind) == teaching)
            .map(|p| (p.id, p.revision))
            .collect();
        out.push(Evaluated {
            section,
            state,
            reason,
            detail,
            basis: basis(&rows),
        });
    }
    if let Some(lineage) = &inputs.lineage {
        let (state, reason) = lineage.state();
        out.push(Evaluated {
            section: "lineage",
            state,
            reason,
            detail: json!({"waiting": lineage.waiting, "unnamed": lineage.unnamed}),
            basis: basis(lineage),
        });
    }
    if !checked {
        for row in &mut out {
            if row.state == "current" {
                row.state = "stale";
                row.reason = Some("sources not checked yet".into());
            }
        }
    }
    // A list exists only after a source gave one, so this part was checked.
    if let Some(works) = inputs.works {
        let (state, reason) = works.state();
        out.push(Evaluated {
            section: "publications",
            state,
            reason,
            detail: json!({"known": works.known, "review": works.review,
                           "missing": works.missing}),
            basis: basis(&(works.known, works.review, works.missing)),
        });
    }
    out
}

/// Save evaluated states. A curator's acknowledgement turns an empty or
/// blocked part into current while the facts it was based on are unchanged.
pub(super) async fn save(
    conn: &mut PgConnection,
    author: Uuid,
    rows: &[Evaluated],
    checked: bool,
) -> Result<()> {
    for row in rows {
        sqlx::query(
            "INSERT INTO scholar_profile_sections AS s
                (author_id,section,state,reason,detail,basis,checked_at)
             VALUES ($1,$2,$3,$4,$5,$6,CASE WHEN $7 THEN now() END)
             ON CONFLICT (author_id,section) DO UPDATE SET
                state=CASE WHEN excluded.state IN ('empty','blocked')
                            AND s.acknowledged_basis=excluded.basis
                            AND (excluded.checked_at IS NOT NULL OR s.checked_at IS NOT NULL)
                           THEN 'current' ELSE excluded.state END,
                reason=CASE WHEN excluded.state IN ('empty','blocked')
                            AND s.acknowledged_basis=excluded.basis
                           THEN 'acknowledged: ' || s.acknowledged_evidence
                           ELSE excluded.reason END,
                detail=excluded.detail, basis=excluded.basis,
                checked_at=coalesce(excluded.checked_at,s.checked_at), updated_at=now()",
        )
        .bind(author)
        .bind(row.section)
        .bind(row.state)
        .bind(&row.reason)
        .bind(sqlx::types::Json(&row.detail))
        .bind(&row.basis)
        .bind(checked)
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}

/// Mark the collected parts while a run is waiting, working or held up.
pub(super) async fn mark(
    conn: &mut PgConnection,
    author: Uuid,
    state: &str,
    reason: Option<&str>,
) -> Result<()> {
    sqlx::query(
        "INSERT INTO scholar_profile_sections AS s (author_id,section,state,reason)
         SELECT $1,x,$2,$3 FROM unnest($4::text[]) x
         ON CONFLICT (author_id,section) DO UPDATE
            SET state=excluded.state,reason=excluded.reason,updated_at=now()",
    )
    .bind(author)
    .bind(state)
    .bind(reason)
    .bind(&COLLECTED[..])
    .execute(conn)
    .await?;
    Ok(())
}

/// All seven parts in a fixed order. A part nobody evaluated is empty.
pub(super) async fn read(conn: &mut PgConnection, author: Uuid) -> Result<Vec<Value>> {
    Ok(sqlx::query_scalar(
        "SELECT jsonb_build_object('section',x.section,
            'state',CASE WHEN s.state='current'
                          AND s.checked_at < now() - make_interval(days=>$3)
                         THEN 'stale' ELSE coalesce(s.state,'empty') END,
            'reason',CASE WHEN s.state='current'
                           AND s.checked_at < now() - make_interval(days=>$3)
                          THEN 'last checked ' || to_char(s.checked_at AT TIME ZONE 'UTC','YYYY-MM-DD')
                          ELSE s.reason END,
            'detail',coalesce(s.detail,'{}'),
            'acknowledged',s.acknowledged_basis IS NOT NULL AND s.acknowledged_basis=s.basis,
            'checked_at',to_char(s.checked_at AT TIME ZONE 'UTC','YYYY-MM-DD'))
         FROM unnest($2::text[]) WITH ORDINALITY x(section,n)
         LEFT JOIN scholar_profile_sections s ON s.author_id=$1 AND s.section=x.section
         ORDER BY x.n",
    )
    .bind(author)
    .bind(&SECTIONS[..])
    .bind(RECHECK_DAYS)
    .fetch_all(conn)
    .await?)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn day(y: i32, m: u32, d: u32) -> NaiveDate {
        NaiveDate::from_ymd_opt(y, m, d).unwrap()
    }
    fn held(n: u128, kind: PositionKind, status: FactStatus, start: i32, end: Option<i32>) -> Held {
        Held {
            id: Uuid::from_u128(n),
            revision: 1,
            kind,
            status,
            start_year: Some(start),
            end_year: end,
            current_as_of: None,
        }
    }
    fn state<'a>(rows: &'a [Evaluated], section: &str) -> (&'a str, Option<&'a str>) {
        let row = rows.iter().find(|r| r.section == section).unwrap();
        (row.state, row.reason.as_deref())
    }

    #[test]
    fn a_career_is_current_only_when_every_year_is_covered_and_recently_seen() {
        use FactStatus::*;
        use PositionKind::*;
        let today = day(2026, 12, 30);
        let mut now = held(3, Faculty, Accepted, 2014, None);
        now.current_as_of = Some(day(2026, 11, 30));
        let mut inputs = Inputs {
            anchor: true,
            positions: vec![
                held(1, Doctoral, Accepted, 2006, Some(2011)),
                held(2, Postdoctoral, Accepted, 2011, Some(2012)),
                now.clone(),
            ],
            ..Inputs::default()
        };
        let rows = evaluate(&inputs, today, true);
        assert_eq!(
            state(&rows, "employment"),
            ("blocked", Some("no accepted position covers 2013"))
        );
        assert_eq!(state(&rows, "education"), ("current", None));
        assert_eq!(state(&rows, "identity"), ("current", None));
        assert_eq!(state(&rows, "sources"), ("empty", None));

        inputs.positions[1].end_year = Some(2014);
        assert_eq!(
            state(&evaluate(&inputs, today, true), "employment"),
            ("current", None)
        );
        // Without a collected source nothing is called current.
        assert_eq!(
            state(&evaluate(&inputs, today, false), "employment"),
            ("stale", Some("sources not checked yet"))
        );
        // A role last seen two years ago no longer covers today.
        inputs.positions[2].current_as_of = Some(day(2024, 5, 1));
        assert_eq!(
            state(&evaluate(&inputs, today, true), "employment"),
            ("stale", Some("latest position last seen 2024-05-01"))
        );
        inputs
            .positions
            .push(held(4, Industry, Reported, 2020, None));
        assert_eq!(
            state(&evaluate(&inputs, today, true), "employment"),
            ("review", Some("1 awaiting a decision"))
        );
    }

    #[test]
    fn identity_and_sources_say_what_is_missing() {
        use FactStatus::*;
        let today = day(2026, 12, 30);
        let mut inputs = Inputs::default();
        assert_eq!(
            state(&evaluate(&inputs, today, true), "identity"),
            ("blocked", Some("no accepted identifier"))
        );
        inputs.anchor = true;
        inputs.identifiers = vec![("wikidata".into(), "Q1".into(), Reported)];
        inputs.sources = vec![
            (Uuid::from_u128(1), "identifier".into(), "collected".into()),
            (Uuid::from_u128(2), "identifier".into(), "pending".into()),
        ];
        let rows = evaluate(&inputs, today, true);
        assert_eq!(
            state(&rows, "identity"),
            ("review", Some("1 awaiting a decision"))
        );
        assert_eq!(
            state(&rows, "sources"),
            ("blocked", Some("1 bound sources not collected"))
        );
        inputs
            .sources
            .push((Uuid::from_u128(3), "unbound".into(), "pending".into()));
        inputs.foreign = 1;
        let rows = evaluate(&inputs, today, true);
        assert_eq!(
            state(&rows, "identity"),
            ("review", Some("1 identifiers name another person"))
        );
        assert_eq!(
            state(&rows, "sources"),
            ("review", Some("1 not bound to this person"))
        );
        assert_eq!(ranges(&[2012, 2013, 2016]), "2012–2013, 2016");
    }
}
