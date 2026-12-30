//! Preview and commit use the same projection. Names never select people.
use super::{conflict, AffiliationKey, CorrectionRequest};
use crate::knowledge::{Affiliation, Error, Result, Status};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct Profile {
    pub id: Uuid,
    pub name: String,
    pub aliases: Vec<String>,
    pub orcid: Option<String>,
    pub openalex_id: Option<String>,
    pub redirect_to: Option<Uuid>,
    pub revision: i64,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct Assignment {
    pub paper_id: Uuid,
    pub author_id: Uuid,
    status: Status,
    revision: i64,
    score: Option<i32>,
    evidence: Option<String>,
    source: Option<String>,
}

impl Assignment {
    fn key(&self) -> (Uuid, Uuid) {
        (self.paper_id, self.author_id)
    }
    fn decided(&self) -> bool {
        matches!(
            self.status,
            Status::Confirmed | Status::Rejected | Status::Unlinked
        )
    }
    fn clear(&mut self, withdrawn: bool) {
        // A withdrawn row preserves a revision and allows future discovery.
        self.status = if withdrawn {
            Status::Withdrawn
        } else {
            Status::Unlinked
        };
        self.score = withdrawn.then_some(0);
        self.source = Some("identity.correction".into());
        self.evidence = None;
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct Position {
    pub id: Uuid,
    pub paper_id: Uuid,
    pub author_id: Option<Uuid>,
    source: String,
    position: i32,
    contributor: Value,
    revision: i64,
    evidence: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct Edition {
    pub article_id: Uuid,
    pub author_id: Uuid,
    pub revision: i64,
    ordinal: i32,
    verified_orcid: String,
    paper_id: Option<Uuid>,
    doi: String,
}

/// A profile position or identifier. It follows its person through a merge.
/// In a split it stays with the source unless the curator selects it.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct Fact {
    /// A position UUID, or the scheme and value of an identifier.
    pub key: Value,
    pub author_id: Uuid,
    pub revision: i64,
    /// What one person may record only once. Null when the key is global.
    unique: Value,
}

/// A mentorship that involves either profile. It follows its person through
/// a merge unless the kept profile holds the same link or would mentor itself.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct Link {
    pub key: Uuid,
    pub mentor_id: Uuid,
    pub mentee_id: Uuid,
    kind: String,
    rejected: bool,
    /// The mentee's training position, while it still belongs to the mentee.
    #[serde(default)]
    position_id: Option<Uuid>,
    pub revision: i64,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct State {
    pub profiles: Vec<Profile>,
    pub decisions: Vec<Assignment>,
    pub positions: Vec<Position>,
    pub editions: Vec<Edition>,
    pub affiliations: Vec<Affiliation>,
    pub hints: Vec<Value>,
    papers: Vec<Value>,
    // Absent from corrections recorded before research profiles existed.
    #[serde(default)]
    pub career: Vec<Fact>,
    #[serde(default)]
    pub identifiers: Vec<Fact>,
    /// Sources that describe a person, keyed by UUID and unique by locator.
    #[serde(default)]
    pub sources: Vec<Fact>,
    /// Papers recorded as unobtainable for a person's corpus, unique by paper.
    #[serde(default)]
    pub gaps: Vec<Fact>,
    /// Who trained whom, for every link with either profile.
    #[serde(default)]
    pub lineage: Vec<Link>,
}

fn affiliation_key(item: &Affiliation) -> AffiliationKey {
    AffiliationKey {
        institution_id: item.institution_id,
        start_year: item.details.start_year,
    }
}

fn combine(left: &mut Option<String>, right: &mut Option<String>) -> Result<()> {
    if let Some(value) = left.take() {
        if right.as_ref().is_some_and(|s| s != &value) {
            return Err(conflict("profiles have conflicting verified identifiers"));
        }
        *right = Some(value);
    }
    Ok(())
}

impl State {
    fn merge_profiles(&mut self, source: Uuid, target: Uuid) -> Result<()> {
        let [first, second] = self.profiles.as_mut_slice() else {
            return Err(Error::NotFound);
        };
        let (from, to) = if first.id == source {
            (first, second)
        } else {
            (second, first)
        };
        combine(&mut from.orcid, &mut to.orcid)?;
        combine(&mut from.openalex_id, &mut to.openalex_id)?;
        from.redirect_to = Some(target);
        to.aliases.extend(from.aliases.clone());
        to.aliases.push(from.name.clone());
        to.aliases.retain(|s| *s != to.name);
        to.aliases.sort();
        to.aliases.dedup();
        Ok(())
    }

    fn move_affiliations(
        &mut self,
        source: Uuid,
        target: Uuid,
        mut selected: Option<BTreeSet<AffiliationKey>>,
    ) -> Result<()> {
        let mut result = BTreeMap::new();
        for mut item in self.affiliations.drain(..) {
            let key = affiliation_key(&item);
            if item.author_id == source && selected.as_mut().is_none_or(|keys| keys.remove(&key)) {
                item.author_id = target;
            }
            if let Some(previous) = result.insert((item.author_id, key), item.clone()) {
                if previous != item {
                    return Err(conflict("overlapping affiliation records differ"));
                }
            }
        }
        if selected.is_some_and(|keys| !keys.is_empty()) {
            return Err(conflict(
                "a selected affiliation no longer belongs to the source",
            ));
        }
        self.affiliations = result.into_values().collect();
        Ok(())
    }

    fn move_facts(&mut self, source: Uuid, target: Uuid) -> Result<()> {
        let mut held = BTreeSet::new();
        for fact in self.career.iter_mut().chain(&mut self.identifiers) {
            if fact.author_id == source {
                fact.author_id = target;
            }
            if !fact.unique.is_null() && !held.insert((fact.author_id, fact.unique.to_string())) {
                return Err(conflict(
                    "both profiles record the same position, reject one first",
                ));
            }
        }
        // A source both profiles hold stays where it is. The kept profile
        // already has its own copy with its own snapshots. The same holds for
        // a paper both recorded as unobtainable.
        for rows in [&mut self.sources, &mut self.gaps] {
            let held: BTreeSet<String> = rows
                .iter()
                .filter(|s| s.author_id == target)
                .map(|s| s.unique.to_string())
                .collect();
            for row in rows.iter_mut() {
                if row.author_id == source && !held.contains(&row.unique.to_string()) {
                    row.author_id = target;
                }
            }
        }
        // A link the kept profile already holds, or one between the two
        // profiles, cannot move. It has to be rejected first and then stays
        // with the retired profile.
        let mut held: BTreeSet<(Uuid, Uuid, String)> = self
            .lineage
            .iter()
            .map(|l| (l.mentor_id, l.mentee_id, l.kind.clone()))
            .collect();
        for link in &mut self.lineage {
            let swap = |id: Uuid| if id == source { target } else { id };
            let moved = (
                swap(link.mentor_id),
                swap(link.mentee_id),
                link.kind.clone(),
            );
            if (moved.0, moved.1) == (link.mentor_id, link.mentee_id) {
                continue;
            }
            if moved.0 == moved.1 || held.contains(&moved) {
                if !link.rejected {
                    return Err(conflict(if moved.0 == moved.1 {
                        "one profile is recorded as the other's mentor, reject that link first"
                    } else {
                        "both profiles record the same mentorship, reject one first"
                    }));
                }
                continue;
            }
            held.insert(moved.clone());
            (link.mentor_id, link.mentee_id) = (moved.0, moved.1);
        }
        self.anchor();
        Ok(())
    }

    /// A mentorship names a training position only while its mentee holds it.
    fn anchor(&mut self) {
        let holders: BTreeMap<String, Uuid> = self
            .career
            .iter()
            .map(|fact| (fact.key.to_string(), fact.author_id))
            .collect();
        for link in &mut self.lineage {
            let key = link
                .position_id
                .map(|id| Value::from(id.to_string()).to_string());
            if key.is_some_and(|key| holders.get(&key) != Some(&link.mentee_id)) {
                link.position_id = None;
            }
        }
    }

    /// Move the profile facts a curator selected for a split. Each one must
    /// belong to the source. An unobtainable mark follows its paper.
    fn split_facts(
        &mut self,
        source: Uuid,
        target: Uuid,
        papers: &BTreeSet<Uuid>,
        selected: [Vec<Value>; 3],
        mentorships: &[Uuid],
    ) -> Result<()> {
        let once = || Error::Invalid("select each profile fact once".into());
        let kinds = [
            (&mut self.career, "position"),
            (&mut self.identifiers, "identifier"),
            (&mut self.sources, "source"),
        ];
        for ((rows, what), keys) in kinds.into_iter().zip(selected) {
            let mut wanted: BTreeSet<String> = keys.iter().map(Value::to_string).collect();
            if wanted.len() != keys.len() {
                return Err(once());
            }
            let held: BTreeSet<String> = rows
                .iter()
                .filter(|row| row.author_id == target && !row.unique.is_null())
                .map(|row| row.unique.to_string())
                .collect();
            for row in rows.iter_mut() {
                if row.author_id == source && wanted.remove(&row.key.to_string()) {
                    if held.contains(&row.unique.to_string()) {
                        return Err(conflict(&format!(
                            "the target already records a selected {what}"
                        )));
                    }
                    row.author_id = target;
                }
            }
            if !wanted.is_empty() {
                return Err(conflict(&format!(
                    "a selected {what} no longer belongs to the source"
                )));
            }
        }
        let paper = |row: &Fact| {
            row.unique[0]
                .as_str()
                .and_then(|id| id.parse::<Uuid>().ok())
        };
        let marked: BTreeSet<Uuid> = self
            .gaps
            .iter()
            .filter(|row| row.author_id == target)
            .filter_map(paper)
            .collect();
        for row in &mut self.gaps {
            let moves = paper(row).is_some_and(|id| papers.contains(&id) && !marked.contains(&id));
            if row.author_id == source && moves {
                row.author_id = target;
            }
        }
        let mut wanted: BTreeSet<Uuid> = mentorships.iter().copied().collect();
        if wanted.len() != mentorships.len() {
            return Err(once());
        }
        let mut held: BTreeSet<(Uuid, Uuid, String)> = self
            .lineage
            .iter()
            .map(|l| (l.mentor_id, l.mentee_id, l.kind.clone()))
            .collect();
        for link in &mut self.lineage {
            if ![link.mentor_id, link.mentee_id].contains(&source) || !wanted.remove(&link.key) {
                continue;
            }
            let swap = |id: Uuid| if id == source { target } else { id };
            let moved = (
                swap(link.mentor_id),
                swap(link.mentee_id),
                link.kind.clone(),
            );
            if moved.0 == moved.1 || held.contains(&moved) {
                return Err(conflict(
                    "a selected mentorship is between the two profiles or already recorded for the target",
                ));
            }
            held.insert(moved.clone());
            (link.mentor_id, link.mentee_id) = (moved.0, moved.1);
        }
        if !wanted.is_empty() {
            return Err(conflict(
                "a selected mentorship no longer belongs to the source",
            ));
        }
        self.anchor();
        Ok(())
    }

    fn move_decisions(
        &mut self,
        source: Uuid,
        target: Uuid,
        selected: Option<&BTreeSet<Uuid>>,
    ) -> Result<()> {
        let mut links: BTreeMap<_, _> = self
            .decisions
            .iter()
            .map(|l| (l.key(), l.clone()))
            .collect();
        if let Some(ids) = selected {
            if ids.iter().any(|id| {
                !links
                    .get(&(*id, source))
                    .is_some_and(|l| l.status == Status::Confirmed)
            }) {
                return Err(conflict("split requires confirmed source papers"));
            }
        }
        for link in self.decisions.iter().filter(|l| l.author_id == source) {
            if selected.is_some_and(|ids| !ids.contains(&link.paper_id)) {
                continue;
            }
            let key = (link.paper_id, target);
            let current = links.get(&key);
            if let Some(other) = current {
                if link.decided()
                    && other.decided()
                    && (other.status != link.status || selected.is_some())
                {
                    return Err(conflict(
                        "paper has conflicting curator decisions or is already assigned",
                    ));
                }
            }
            // A suggestion never displaces a reviewed decision. Both sets
            // of evidence remain in the immutable correction record.
            if current.is_none_or(|other| {
                !other.decided()
                    && (link.decided()
                        || (link.status == Status::Suggested && other.status == Status::Withdrawn))
            }) {
                let mut moved = link.clone();
                moved.author_id = target;
                links.insert(key, moved);
            }
            links.get_mut(&link.key()).unwrap().clear(false);
        }
        self.decisions = links.into_values().collect();
        for entry in &mut self.positions {
            if entry.author_id == Some(source)
                && selected.is_none_or(|ids| ids.contains(&entry.paper_id))
            {
                entry.author_id = Some(target);
            }
        }
        for edition in &mut self.editions {
            if edition.author_id != source {
                continue;
            }
            match selected {
                None => edition.author_id = target,
                Some(ids) if edition.paper_id.is_some_and(|id| ids.contains(&id)) => {
                    return Err(conflict(
                        "resolve the edition's verified ORCID before splitting this work",
                    ));
                }
                _ => {}
            }
        }
        Ok(())
    }

    pub fn project(&self, request: &CorrectionRequest) -> Result<Self> {
        if self
            .profiles
            .iter()
            .any(|author| author.redirect_to.is_some())
        {
            return Err(conflict("a profile has already been merged"));
        }
        let mut next = self.clone();
        match request {
            CorrectionRequest::Merge { source, target } => {
                next.merge_profiles(*source, *target)?;
                next.move_decisions(*source, *target, None)?;
                next.move_affiliations(*source, *target, None)?;
                next.move_facts(*source, *target)?;
            }
            CorrectionRequest::Split {
                source,
                target,
                paper_ids,
                affiliations,
                positions,
                identifiers,
                sources,
                mentorships,
            } => {
                let ids = paper_ids.iter().copied().collect::<BTreeSet<_>>();
                let keys = affiliations.iter().copied().collect::<BTreeSet<_>>();
                let uuids = |ids: &[Uuid]| -> Vec<Value> {
                    ids.iter().map(|id| Value::from(id.to_string())).collect()
                };
                let facts = [
                    uuids(positions),
                    identifiers
                        .iter()
                        .map(|(scheme, value)| serde_json::json!([scheme, value]))
                        .collect(),
                    uuids(sources),
                ];
                let nothing = facts.iter().all(Vec::is_empty) && mentorships.is_empty();
                if ids.len() != paper_ids.len()
                    || keys.len() != affiliations.len()
                    || (ids.is_empty() && keys.is_empty() && nothing)
                {
                    return Err(Error::Invalid(
                        "select distinct papers, affiliations or profile facts to split".into(),
                    ));
                }
                next.move_decisions(*source, *target, Some(&ids))?;
                next.move_affiliations(*source, *target, Some(keys))?;
                next.split_facts(*source, *target, &ids, facts, mentorships)?;
            }
            CorrectionRequest::Undo { .. } => unreachable!("undo loads the original state"),
        }
        // Provider guesses and computed scores depended on the old seeds.
        next.hints.clear();
        for link in &mut next.decisions {
            if link.status == Status::Suggested && link.score.is_some() {
                link.clear(true);
            }
        }
        Ok(next)
    }

    // Never wind back a revision, even if undo restores the same contents.
    pub fn advance(&mut self, current: &State) -> Result<()> {
        for (new, old) in self.profiles.iter_mut().zip(&current.profiles) {
            new.revision = old.revision + 1;
        }
        let mut links: BTreeMap<_, _> = self.decisions.drain(..).map(|l| (l.key(), l)).collect();
        let mut original = BTreeSet::new();
        for old in &current.decisions {
            original.insert(old.key());
            let new = links.entry(old.key()).or_insert_with(|| {
                let mut withdrawn = old.clone();
                withdrawn.clear(true);
                withdrawn
            });
            new.revision = old.revision;
            if new != old {
                new.revision += 1;
            }
        }
        for (key, link) in &mut links {
            if !original.contains(key) {
                link.revision = 1;
            }
        }
        let mut assigned = BTreeSet::new();
        for (entry, old) in self.positions.iter_mut().zip(&current.positions) {
            entry.revision = old.revision + i64::from(entry.author_id != old.author_id);
            if let Some(person) = entry.author_id {
                let paper = entry.paper_id;
                if !assigned.insert((person, paper, &entry.source)) {
                    return Err(conflict(
                        "two positions in a single byline would refer to the same person",
                    ));
                }
                if self.profiles.iter().any(|p| p.id == person)
                    && !links
                        .get(&(paper, person))
                        .is_some_and(|d| d.status == Status::Confirmed)
                {
                    return Err(conflict("position lacks confirmed authorship"));
                }
            }
        }
        self.decisions = links.into_values().collect();
        let mut editions = BTreeSet::new();
        for (edition, old) in self.editions.iter_mut().zip(&current.editions) {
            if !editions.insert((edition.article_id, edition.author_id))
                || !self.profiles.iter().any(|p| {
                    p.id == edition.author_id && p.orcid.as_ref() == Some(&edition.verified_orcid)
                })
            {
                return Err(conflict(
                    "edition authorship conflicts with a verified ORCID",
                ));
            }
            edition.revision = old.revision + i64::from(edition.author_id != old.author_id);
        }
        let facts = self
            .career
            .iter_mut()
            .chain(&mut self.identifiers)
            .chain(&mut self.sources);
        // An unobtainable mark has no revision. It only changes hands.
        let before = current
            .career
            .iter()
            .chain(&current.identifiers)
            .chain(&current.sources);
        for (fact, old) in facts.zip(before) {
            fact.revision = old.revision + i64::from(fact.author_id != old.author_id);
        }
        for (link, old) in self.lineage.iter_mut().zip(&current.lineage) {
            let moved = (link.mentor_id, link.mentee_id, link.position_id)
                != (old.mentor_id, old.mentee_id, old.position_id);
            link.revision = old.revision + i64::from(moved);
        }
        Ok(())
    }
}
