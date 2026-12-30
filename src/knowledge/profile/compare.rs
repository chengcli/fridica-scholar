//! Compare what bound sources state about one person's positions. These rules
//! only order review. They set reported, corroborated or conflicting and never
//! accept a fact. The same claims and facts always give the same outcome.
use super::{FactStatus, PositionKind};
use chrono::NaiveDate;
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;
use uuid::Uuid;

/// Who is behind a statement. Independence counts origins, not URLs. A CV, a
/// home page and an ORCID entry typed by the person are one origin. The order
/// is the priority used to pick a value when sources differ.
#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize, sqlx::Type,
)]
#[serde(rename_all = "snake_case")]
#[sqlx(type_name = "text", rename_all = "snake_case")]
pub enum Origin {
    Institution,
    #[serde(rename = "self")]
    #[sqlx(rename = "self")]
    Own,
    ThirdParty,
    Publication,
    Registry,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum End {
    Unknown,
    /// Still held on the day the source was read.
    Ongoing(NaiveDate),
    Ended(i32, Option<i32>),
}

/// A saved position row.
#[derive(Debug, Clone)]
pub(super) struct Fact {
    pub id: Uuid,
    pub institution: Uuid,
    pub kind: PositionKind,
    pub title: Option<String>,
    pub start_year: Option<i32>,
    pub end_year: Option<i32>,
    pub current_as_of: Option<NaiveDate>,
    pub status: FactStatus,
    /// Microseconds since the epoch, as PostgreSQL stored the decision.
    pub decided_at: Option<i64>,
}

/// One source stating a role at a resolved institution.
#[derive(Debug, Clone)]
pub(super) struct Stated {
    pub claim: Uuid,
    pub origin: Origin,
    /// When this source first made the statement, across its snapshots.
    pub first_seen: i64,
    pub institution: Uuid,
    pub kind: PositionKind,
    /// Filed by the source under education or under employment, if it says.
    pub studied: Option<bool>,
    pub title: Option<String>,
    pub department: Option<String>,
    pub start: Option<(i32, Option<i32>)>,
    pub end: End,
}

/// An institution associated with the person in given years, such as on
/// papers. It can support a position and never creates one.
#[derive(Debug, Clone)]
pub(super) struct Seen {
    pub claim: Uuid,
    pub origin: Origin,
    pub institution: Uuid,
    pub years: Vec<i32>,
}

#[derive(Debug, Clone, PartialEq)]
pub(super) struct Candidate {
    /// The saved row this candidate keeps or updates.
    pub fact: Option<Uuid>,
    /// A curator already accepted or rejected that row. Its values stand.
    pub decided: bool,
    pub institution: Uuid,
    pub kind: PositionKind,
    pub title: Option<String>,
    pub department: Option<String>,
    pub start: Option<(i32, Option<i32>)>,
    pub end: End,
    /// The latest day an agreeing source listed the role as current.
    pub last_seen: Option<NaiveDate>,
    pub status: FactStatus,
    pub support: BTreeSet<Uuid>,
    pub contradiction: BTreeSet<Uuid>,
}

#[derive(Debug, Default, PartialEq)]
pub(super) struct Outcome {
    pub candidates: Vec<Candidate>,
    /// Undated claims that fit several positions support none of them.
    pub unplaced: Vec<Uuid>,
    /// Undecided rows that no current claim supports.
    pub orphaned: Vec<Uuid>,
}

/// A name or title without case, punctuation or spacing differences.
pub(super) fn words(title: &str) -> String {
    title
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .map(str::to_lowercase)
        .collect::<Vec<_>>()
        .join(" ")
}

/// One source may add the field to a rank the other states bare ("Professor",
/// "Professor of Physics"). A different rank ("Assistant Professor") never fits.
fn titles(a: &Option<String>, b: &Option<String>) -> bool {
    let (Some(a), Some(b)) = (a, b) else {
        return true;
    };
    let (a, b) = (words(a), words(b));
    let (short, long) = if a.len() <= b.len() {
        (&a, &b)
    } else {
        (&b, &a)
    };
    short == long
        || long.strip_prefix(short.as_str()).is_some_and(|rest| {
            [" of ", " in ", " for "]
                .iter()
                .any(|field| rest.starts_with(field))
        })
}

/// A degree is worded in many ways ("PhD", "Doctor of Philosophy"). Between
/// two degrees of one kind the wording never separates two statements.
fn titled(ka: PositionKind, a: &Option<String>, kb: PositionKind, b: &Option<String>) -> bool {
    use PositionKind::{Doctoral, Masters, Undergraduate};
    let degree = |k| matches!(k, Undergraduate | Masters | Doctoral);
    (degree(ka) && degree(kb)) || titles(a, b)
}

fn kinds(a: PositionKind, b: PositionKind) -> bool {
    a == b || a == PositionKind::Other || b == PositionKind::Other
}

/// Whether a role is study or work. The kind decides. For `other` only the
/// source's own filing does.
fn study(kind: PositionKind, filed: Option<bool>) -> Option<bool> {
    use PositionKind::{Doctoral, Masters, Other, Undergraduate};
    match kind {
        Undergraduate | Masters | Doctoral => Some(true),
        Other => filed,
        _ => Some(false),
    }
}

fn near(a: Option<i32>, b: Option<i32>) -> bool {
    a.zip(b).is_none_or(|(a, b)| (a - b).abs() <= 1)
}

/// Year-only dates tolerate one year. An open end contradicts a stated end.
fn agrees(a: End, b: End) -> bool {
    match (a, b) {
        (End::Unknown, _) | (_, End::Unknown) | (End::Ongoing(_), End::Ongoing(_)) => true,
        (End::Ended(a, _), End::Ended(b, _)) => (a - b).abs() <= 1,
        _ => false,
    }
}

struct Cluster<'a> {
    fact: Option<&'a Fact>,
    institution: Uuid,
    kind: PositionKind,
    /// An employer statement never supports a degree, nor the reverse.
    studied: Option<bool>,
    title: Option<String>,
    start: Option<i32>,
    members: Vec<&'a Stated>,
    seen: Vec<&'a Seen>,
    against: BTreeSet<Uuid>,
    clash: bool,
}

impl<'a> Cluster<'a> {
    fn accepts(&self, s: &Stated) -> bool {
        self.institution == s.institution
            && kinds(self.kind, s.kind)
            && self
                .studied
                .zip(study(s.kind, s.studied))
                .is_none_or(|(a, b)| a == b)
            && titled(self.kind, &self.title, s.kind, &s.title)
            && near(self.start, s.start.map(|d| d.0))
    }

    fn join(&mut self, s: &'a Stated) {
        // A decided row keeps its own values. Otherwise the first specific
        // kind, title and start in priority order describe the position.
        if self.fact.is_none() {
            if self.kind == PositionKind::Other {
                self.kind = s.kind;
            }
            self.studied = study(self.kind, self.studied.or(s.studied));
            if self.title.is_none() {
                self.title.clone_from(&s.title);
            }
            if self.start.is_none() {
                self.start = s.start.map(|d| d.0);
            }
        }
        self.members.push(s);
    }

    fn end(&self) -> End {
        if let Some(fact) = self.fact {
            return match (fact.end_year, fact.current_as_of) {
                (Some(year), _) => End::Ended(year, None),
                (None, Some(day)) => End::Ongoing(day),
                _ => End::Unknown,
            };
        }
        let chosen = self
            .members
            .iter()
            .map(|m| m.end)
            .find(|e| *e != End::Unknown)
            .unwrap_or(End::Unknown);
        match chosen {
            // Keep the most recent day any agreeing source saw the role.
            End::Ongoing(_) => End::Ongoing(
                self.members
                    .iter()
                    .filter_map(|m| match m.end {
                        End::Ongoing(day) => Some(day),
                        _ => None,
                    })
                    .max()
                    .expect("an ongoing member"),
            ),
            other => other,
        }
    }

    fn agreeing(&self) -> impl Iterator<Item = &&'a Stated> {
        let end = self.end();
        self.members.iter().filter(move |m| agrees(end, m.end))
    }

    fn dissent(&self) -> impl Iterator<Item = &&'a Stated> {
        let end = self.end();
        self.members.iter().filter(move |m| !agrees(end, m.end))
    }

    /// First and last year the position may cover. An unknown end is open.
    fn span(&self) -> (i32, i32) {
        let last = match self.end() {
            End::Ended(year, _) => year,
            _ => i32::MAX,
        };
        (self.start.unwrap_or(i32::MIN), last)
    }

    fn rejected(&self) -> bool {
        self.fact.is_some_and(|f| f.status == FactStatus::Rejected)
    }
}

///
/// `provisional` lists institutions no registry has identified. Two of them,
/// or one and a registered one, may be the same place under two names, so
/// they never prove that a person holds two doctorates.
pub(super) fn compare(
    facts: &[Fact],
    stated: &[Stated],
    seen: &[Seen],
    provisional: &BTreeSet<Uuid>,
) -> Outcome {
    let decided = |f: &&Fact| matches!(f.status, FactStatus::Accepted | FactStatus::Rejected);
    let mut anchors: Vec<&Fact> = facts.iter().filter(decided).collect();
    anchors.sort_by_key(|f| (f.status != FactStatus::Accepted, f.id));
    let mut clusters: Vec<Cluster> = anchors
        .into_iter()
        .map(|f| Cluster {
            fact: Some(f),
            institution: f.institution,
            kind: f.kind,
            studied: study(f.kind, None),
            title: f.title.clone(),
            start: f.start_year,
            members: Vec::new(),
            seen: Vec::new(),
            against: BTreeSet::new(),
            clash: false,
        })
        .collect();
    let open = |s: &Stated| Cluster {
        fact: None,
        institution: s.institution,
        kind: PositionKind::Other,
        studied: None,
        title: None,
        start: None,
        members: Vec::new(),
        seen: Vec::new(),
        against: BTreeSet::new(),
        clash: false,
    };

    let mut order: Vec<&Stated> = stated.iter().collect();
    order.sort_by_key(|s| (s.start.is_none(), s.origin, s.start, s.claim));
    let mut unplaced = Vec::new();
    for s in order {
        let fits: Vec<usize> = (0..clusters.len())
            .filter(|&i| clusters[i].accepts(s))
            .collect();
        let slot = match (s.start, fits.as_slice()) {
            (_, []) => None,
            // A dated claim joins the first position it is compatible with.
            (Some(_), [first, ..]) => Some(*first),
            (None, [only]) => Some(*only),
            (None, many) => {
                let blank: Vec<_> = many
                    .iter()
                    .filter(|&&i| clusters[i].start.is_none())
                    .collect();
                match blank.as_slice() {
                    [only] => Some(**only),
                    _ => {
                        unplaced.push(s.claim);
                        continue;
                    }
                }
            }
        };
        match slot {
            Some(i) => clusters[i].join(s),
            None => {
                let mut cluster = open(s);
                cluster.join(s);
                clusters.push(cluster);
            }
        }
    }

    for presence in seen {
        for cluster in &mut clusters {
            let (first, last) = cluster.span();
            if cluster.institution == presence.institution
                && presence.years.iter().any(|y| (first..=last).contains(y))
            {
                cluster.seen.push(presence);
            }
        }
    }

    // Chronology. Overlapping positions are normal. These three patterns are not.
    for a in 0..clusters.len() {
        for b in a + 1..clusters.len() {
            let (x, y) = (&clusters[a], &clusters[b]);
            if x.rejected() || y.rejected() || (x.members.is_empty() && y.members.is_empty()) {
                continue;
            }
            let overlap = x.span().0 <= y.span().1 && y.span().0 <= x.span().1;
            let same_role = x.institution == y.institution
                && kinds(x.kind, y.kind)
                && x.studied.zip(y.studied).is_none_or(|(a, b)| a == b)
                && titled(x.kind, &x.title, y.kind, &y.title)
                && overlap;
            let two_doctorates = x.kind == PositionKind::Doctoral
                && y.kind == PositionKind::Doctoral
                && x.institution != y.institution
                && !provisional.contains(&x.institution)
                && !provisional.contains(&y.institution);
            let early = |post: &Cluster, phd: &Cluster| {
                post.kind == PositionKind::Postdoctoral
                    && phd.kind == PositionKind::Doctoral
                    && post
                        .start
                        .zip(match phd.end() {
                            End::Ended(year, _) => Some(year),
                            _ => phd.start,
                        })
                        // A postdoc often starts in the year before the degree is conferred.
                        .is_some_and(|(post, phd)| post + 1 < phd)
            };
            if same_role || two_doctorates || early(x, y) || early(y, x) {
                let left: Vec<Uuid> = x.agreeing().map(|m| m.claim).collect();
                let right: Vec<Uuid> = y.agreeing().map(|m| m.claim).collect();
                clusters[a].against.extend(right);
                clusters[a].clash = true;
                clusters[b].against.extend(left);
                clusters[b].clash = true;
            }
        }
    }

    // Reuse undecided rows so their UUIDs and revisions stay meaningful.
    let mut spare: Vec<&Fact> = facts.iter().filter(|f| !decided(f)).collect();
    spare.sort_by_key(|f| f.id);
    let mut candidates = Vec::new();
    for cluster in &clusters {
        if cluster.members.is_empty() && cluster.fact.is_none() {
            continue;
        }
        let end = cluster.end();
        let last_seen = cluster
            .agreeing()
            .filter_map(|m| match m.end {
                End::Ongoing(day) => Some(day),
                _ => None,
            })
            .max();
        let support: BTreeSet<Uuid> = cluster
            .agreeing()
            .map(|m| m.claim)
            .chain(cluster.seen.iter().map(|s| s.claim))
            .collect();
        let mut contradiction = cluster.against.clone();
        contradiction.extend(cluster.dissent().map(|m| m.claim));
        let origins: BTreeSet<Origin> = cluster
            .agreeing()
            .map(|m| m.origin)
            .chain(cluster.seen.iter().map(|s| s.origin))
            .collect();
        let computed = if cluster.clash || cluster.dissent().next().is_some() {
            FactStatus::Conflicting
        } else if origins.len() >= 2 || origins.contains(&Origin::Institution) {
            FactStatus::Corroborated
        } else {
            FactStatus::Reported
        };
        if let Some(fact) = cluster.fact {
            // A decision stands. Only a contradiction the curator has not
            // seen reopens an accepted fact.
            let fresh = |claim: &Uuid| {
                stated
                    .iter()
                    .find(|s| s.claim == *claim)
                    .zip(fact.decided_at)
                    .is_some_and(|(s, at)| s.first_seen > at)
            };
            let status = if fact.status == FactStatus::Accepted && contradiction.iter().any(fresh) {
                FactStatus::Conflicting
            } else {
                fact.status
            };
            candidates.push(Candidate {
                fact: Some(fact.id),
                decided: true,
                institution: fact.institution,
                kind: fact.kind,
                title: fact.title.clone(),
                department: None,
                start: fact.start_year.map(|y| (y, None)),
                end,
                last_seen,
                status,
                support,
                contradiction,
            });
            continue;
        }
        let first = cluster.members.iter().find(|m| m.start.is_some());
        let start = cluster.start.map(|year| {
            let month = cluster
                .members
                .iter()
                .find_map(|m| m.start.filter(|d| d.0 == year).and_then(|d| d.1));
            (year, month)
        });
        debug_assert_eq!(first.and_then(|m| m.start).map(|d| d.0), cluster.start);
        let exact = |f: &&Fact| {
            f.kind == cluster.kind
                && f.title.as_deref().map(words) == cluster.title.as_deref().map(words)
                && f.start_year == cluster.start
        };
        let loose = |f: &&Fact| {
            kinds(f.kind, cluster.kind)
                && titled(f.kind, &f.title, cluster.kind, &cluster.title)
                && f.start_year.is_some() == cluster.start.is_some()
                && near(f.start_year, cluster.start)
        };
        let here = |f: &&Fact| f.institution == cluster.institution;
        let reuse = spare
            .iter()
            .position(|f| here(f) && exact(f))
            .or_else(|| spare.iter().position(|f| here(f) && loose(f)))
            .map(|i| spare.remove(i).id);
        candidates.push(Candidate {
            fact: reuse,
            decided: false,
            institution: cluster.institution,
            kind: cluster.kind,
            title: cluster.title.clone(),
            department: cluster.members.iter().find_map(|m| m.department.clone()),
            start,
            end,
            last_seen,
            status: computed,
            support,
            contradiction,
        });
    }
    Outcome {
        candidates,
        unplaced,
        orphaned: spare.into_iter().map(|f| f.id).collect(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn compare(facts: &[Fact], stated: &[Stated], seen: &[Seen]) -> Outcome {
        super::compare(facts, stated, seen, &BTreeSet::new())
    }

    fn id(n: u128) -> Uuid {
        Uuid::from_u128(n)
    }
    fn at(day: i64) -> i64 {
        day * 86_400_000_000
    }
    fn seen_on() -> NaiveDate {
        NaiveDate::from_ymd_opt(2026, 11, 30).unwrap()
    }
    fn claim(n: u128, origin: Origin, inst: u128, kind: PositionKind, start: i32) -> Stated {
        Stated {
            claim: id(n),
            origin,
            first_seen: at(2),
            institution: id(inst),
            kind,
            studied: None,
            title: None,
            department: None,
            start: Some((start, None)),
            end: End::Unknown,
        }
    }
    fn fact(n: u128, inst: u128, kind: PositionKind, start: i32, status: FactStatus) -> Fact {
        Fact {
            id: id(n),
            institution: id(inst),
            kind,
            title: None,
            start_year: Some(start),
            end_year: None,
            current_as_of: None,
            status,
            decided_at: matches!(status, FactStatus::Accepted | FactStatus::Rejected)
                .then(|| at(10)),
        }
    }

    #[test]
    fn a_field_added_to_the_same_rank_is_one_title() {
        let t = |a: &str, b: &str| super::titles(&Some(a.into()), &Some(b.into()));
        assert!(t("Professor", "professor of Psychoceramics"));
        assert!(t("Postdoctoral Fellow in Astronomy", "Postdoctoral fellow"));
        assert!(t("Assoc. Professor", "assoc professor"));
        assert!(!t("Professor", "Assistant Professor"));
        assert!(!t("Professor", "Professor Emeritus"));
        assert!(!t("Professor of Physics", "Professor of Chemistry"));
        assert!(!t("Research Scientist", "Research Scientist III"));
        assert!(super::titles(&None, &Some("Professor".into())));
    }

    #[test]
    fn two_origins_within_a_year_corroborate_and_one_reports() {
        use PositionKind::*;
        let mut orcid = claim(1, Origin::Own, 100, Doctoral, 2006);
        orcid.end = End::Ended(2011, Some(5));
        orcid.start = Some((2006, Some(9)));
        let mut wikidata = claim(2, Origin::ThirdParty, 100, Other, 2007);
        wikidata.end = End::Ended(2012, None);
        let mut cv = claim(3, Origin::Own, 200, Postdoctoral, 2011);
        cv.title = Some("Research Fellow".into());
        let out = compare(&[], &[cv, wikidata, orcid], &[]);
        assert_eq!(out.candidates.len(), 2);
        let phd = &out.candidates[0];
        assert_eq!(
            (phd.kind, phd.start, phd.end, phd.status),
            (
                Doctoral,
                Some((2006, Some(9))),
                End::Ended(2011, Some(5)),
                FactStatus::Corroborated
            )
        );
        assert_eq!(phd.support, BTreeSet::from([id(1), id(2)]));
        let postdoc = &out.candidates[1];
        assert_eq!(postdoc.status, FactStatus::Reported);
        assert_eq!(postdoc.title.as_deref(), Some("Research Fellow"));
    }

    #[test]
    fn one_person_typing_the_same_role_twice_is_one_origin() {
        use PositionKind::*;
        let orcid = claim(1, Origin::Own, 100, Faculty, 2019);
        let page = claim(2, Origin::Own, 100, Faculty, 2019);
        let out = compare(&[], &[orcid.clone(), page], &[]);
        assert_eq!(out.candidates[0].status, FactStatus::Reported);
        // The employer adding the entry is enough on its own.
        let mut employer = orcid;
        employer.origin = Origin::Institution;
        let out = compare(&[], &[employer], &[]);
        assert_eq!(out.candidates[0].status, FactStatus::Corroborated);
    }

    #[test]
    fn papers_support_an_interval_and_never_create_a_position() {
        use PositionKind::*;
        let mut role = claim(1, Origin::Own, 100, Faculty, 2014);
        role.end = End::Ended(2019, None);
        let inside = Seen {
            claim: id(7),
            origin: Origin::Publication,
            institution: id(100),
            years: vec![2016, 2017],
        };
        let outside = Seen {
            claim: id(8),
            origin: Origin::Publication,
            institution: id(100),
            years: vec![2022],
        };
        let elsewhere = Seen {
            claim: id(9),
            origin: Origin::Publication,
            institution: id(300),
            years: vec![2016],
        };
        let out = compare(&[], &[role], &[inside, outside, elsewhere]);
        assert_eq!(out.candidates.len(), 1);
        assert_eq!(out.candidates[0].status, FactStatus::Corroborated);
        assert_eq!(out.candidates[0].support, BTreeSet::from([id(1), id(7)]));
        assert_eq!(compare(&[], &[], &[]).candidates, vec![]);
    }

    #[test]
    fn disagreeing_ends_and_chronology_are_conflicts_naming_both_claims() {
        use PositionKind::*;
        // One source says the role ended. Another still lists it as current.
        let mut ended = claim(1, Origin::Institution, 100, Faculty, 2014);
        ended.end = End::Ended(2019, None);
        let mut current = claim(2, Origin::Own, 100, Faculty, 2014);
        current.end = End::Ongoing(seen_on());
        let out = compare(&[], &[current, ended], &[]);
        let role = &out.candidates[0];
        assert_eq!(
            (role.status, role.end),
            (FactStatus::Conflicting, End::Ended(2019, None))
        );
        assert_eq!(role.support, BTreeSet::from([id(1)]));
        assert_eq!(role.contradiction, BTreeSet::from([id(2)]));

        // A second doctorate elsewhere, and a postdoc before the doctorate ends.
        let mut first = claim(3, Origin::Own, 100, Doctoral, 2006);
        first.end = End::Ended(2011, None);
        let planted = claim(4, Origin::ThirdParty, 200, Doctoral, 2001);
        let postdoc = claim(5, Origin::Own, 300, Postdoctoral, 2009);
        let later = claim(6, Origin::Own, 300, Postdoctoral, 2011);
        let out = compare(&[], &[first.clone(), planted, postdoc], &[]);
        assert!(out
            .candidates
            .iter()
            .all(|c| c.status == FactStatus::Conflicting));
        let phd = out
            .candidates
            .iter()
            .find(|c| c.start == Some((2006, None)));
        assert_eq!(phd.unwrap().contradiction, BTreeSet::from([id(4), id(5)]));
        let out = compare(&[], &[first, later], &[]);
        assert!(out
            .candidates
            .iter()
            .all(|c| c.status == FactStatus::Reported));

        // The same role with starts three years apart is a date disagreement.
        let a = claim(7, Origin::Own, 100, Faculty, 2014);
        let b = claim(8, Origin::ThirdParty, 100, Other, 2017);
        let out = compare(&[], &[a, b], &[]);
        assert_eq!(out.candidates.len(), 2);
        assert!(out
            .candidates
            .iter()
            .all(|c| c.status == FactStatus::Conflicting));
    }

    #[test]
    fn a_promotion_and_a_return_are_separate_positions_without_conflict() {
        use PositionKind::*;
        let mut assistant = claim(1, Origin::Own, 100, Faculty, 2014);
        assistant.title = Some("Assistant Professor".into());
        assistant.end = End::Ended(2019, None);
        let mut associate = claim(2, Origin::Own, 100, Faculty, 2019);
        associate.title = Some("Associate  professor".into());
        associate.end = End::Ongoing(seen_on());
        let mut again = claim(3, Origin::ThirdParty, 100, Faculty, 2019);
        again.title = Some("Associate Professor".into());
        let mut visit = claim(4, Origin::Own, 200, Visiting, 2016);
        visit.end = End::Ended(2016, None);
        let mut back = claim(5, Origin::Own, 200, Visiting, 2022);
        back.end = End::Ended(2023, None);
        let out = compare(&[], &[assistant, associate, again, visit, back], &[]);
        assert_eq!(out.candidates.len(), 4);
        let statuses: Vec<_> = out.candidates.iter().map(|c| c.status).collect();
        assert_eq!(
            statuses
                .iter()
                .filter(|s| **s == FactStatus::Corroborated)
                .count(),
            1
        );
        assert!(!statuses.contains(&FactStatus::Conflicting));
    }

    #[test]
    fn decisions_stand_and_only_a_new_contradiction_reopens_an_accepted_fact() {
        use PositionKind::*;
        let mut accepted = fact(50, 100, Faculty, 2014, FactStatus::Accepted);
        accepted.end_year = Some(2019);
        let rejected = fact(51, 200, Doctoral, 2001, FactStatus::Rejected);
        let stale = fact(52, 300, Other, 1999, FactStatus::Reported);
        let mut agree = claim(1, Origin::Own, 100, Other, 2015);
        agree.end = End::Ended(2019, None);
        // Seen before the decision. The curator already weighed it.
        let mut known = claim(2, Origin::ThirdParty, 100, Faculty, 2014);
        known.end = End::Ongoing(seen_on());
        let again = claim(3, Origin::ThirdParty, 200, Doctoral, 2001);
        let facts = [accepted.clone(), rejected, stale];
        let out = compare(&facts, &[agree.clone(), known.clone(), again], &[]);
        assert_eq!(out.orphaned, vec![id(52)]);
        assert_eq!(out.candidates.len(), 2);
        let kept = &out.candidates[0];
        assert_eq!(
            (kept.fact, kept.decided, kept.status),
            (Some(id(50)), true, FactStatus::Accepted)
        );
        assert_eq!(kept.contradiction, BTreeSet::from([id(2)]));
        // The rejected row absorbs the repeated claim. No new row appears.
        assert_eq!(
            (out.candidates[1].fact, out.candidates[1].status),
            (Some(id(51)), FactStatus::Rejected)
        );

        known.first_seen = at(20);
        let out = compare(&[accepted], &[agree, known], &[]);
        assert_eq!(out.candidates[0].status, FactStatus::Conflicting);
        assert!(out.candidates[0].decided);
    }

    #[test]
    fn undecided_rows_are_reused_and_ambiguous_undated_claims_support_nothing() {
        use PositionKind::*;
        let row = fact(60, 100, Faculty, 2019, FactStatus::Reported);
        let a = claim(1, Origin::Own, 100, Faculty, 2020);
        let b = claim(2, Origin::Own, 100, Faculty, 2010);
        let mut vague = claim(3, Origin::ThirdParty, 100, Other, 0);
        vague.start = None;
        let out = compare(&[row], &[a.clone(), b, vague.clone()], &[]);
        assert_eq!(out.unplaced, vec![id(3)]);
        assert_eq!(out.orphaned, Vec::<Uuid>::new());
        let reused: Vec<_> = out.candidates.iter().map(|c| c.fact).collect();
        assert_eq!(reused, vec![None, Some(id(60))]);
        // With one position at that institution the undated claim joins it.
        let out = compare(&[], &[a, vague], &[]);
        assert_eq!(out.candidates.len(), 1);
        assert_eq!(out.candidates[0].status, FactStatus::Corroborated);
    }

    #[test]
    fn degree_wording_never_splits_a_degree_and_an_unregistered_name_proves_no_second_doctorate() {
        use PositionKind::{Doctoral, Other};
        let mut orcid = claim(1, Origin::Own, 100, Doctoral, 2004);
        orcid.title = Some("DPhil Planetary Physics".into());
        let mut wikidata = claim(2, Origin::ThirdParty, 100, Doctoral, 2004);
        wikidata.title = Some("Doctor of Philosophy".into());
        // A job at the same place and time keeps its own row.
        let mut job = claim(3, Origin::Own, 100, Other, 2004);
        job.title = Some("Demonstrator".into());
        let out = compare(&[], &[wikidata.clone(), orcid.clone(), job], &[]);
        assert_eq!(out.candidates.len(), 2);
        let degree = &out.candidates[0];
        assert_eq!(degree.status, FactStatus::Corroborated);
        assert_eq!(degree.title.as_deref(), Some("DPhil Planetary Physics"));
        assert_eq!(out.candidates[1].title.as_deref(), Some("Demonstrator"));

        // The same doctorate under a name no registry resolved is not a second one.
        let mut variant = claim(4, Origin::ThirdParty, 200, Doctoral, 2004);
        variant.title = Some("PhD".into());
        let unknown = BTreeSet::from([id(200)]);
        let out = super::compare(&[], &[orcid.clone(), variant.clone()], &[], &unknown);
        assert!(out
            .candidates
            .iter()
            .all(|c| c.status == FactStatus::Reported));
        let out = compare(&[], &[orcid, variant], &[]);
        assert!(out
            .candidates
            .iter()
            .all(|c| c.status == FactStatus::Conflicting));
    }

    #[test]
    fn an_employer_statement_never_supports_a_degree_and_a_postdoc_may_start_a_year_early() {
        use PositionKind::{Doctoral, Other, Postdoctoral};
        let degree = claim(1, Origin::Own, 100, Doctoral, 1980);
        let mut employer = claim(2, Origin::ThirdParty, 100, Other, 1980);
        employer.start = None;
        employer.studied = Some(false);
        let mut educated = employer.clone();
        educated.claim = id(3);
        educated.studied = Some(true);
        let out = compare(&[], &[degree.clone(), employer], &[]);
        assert_eq!(out.candidates.len(), 2);
        assert!(out
            .candidates
            .iter()
            .all(|c| c.status == FactStatus::Reported));
        let out = compare(&[], &[degree, educated], &[]);
        assert_eq!(out.candidates.len(), 1);
        assert_eq!(out.candidates[0].status, FactStatus::Corroborated);

        let mut phd = claim(4, Origin::Own, 100, Doctoral, 2011);
        phd.end = End::Ended(2017, None);
        let soon = claim(5, Origin::Own, 200, Postdoctoral, 2016);
        let out = compare(&[], &[phd.clone(), soon], &[]);
        assert!(out
            .candidates
            .iter()
            .all(|c| c.status == FactStatus::Reported));
        let early = claim(6, Origin::Own, 200, Postdoctoral, 2015);
        let out = compare(&[], &[phd, early], &[]);
        assert!(out
            .candidates
            .iter()
            .all(|c| c.status == FactStatus::Conflicting));
    }
}
