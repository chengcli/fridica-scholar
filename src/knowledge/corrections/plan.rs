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

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(super) struct State {
    pub profiles: Vec<Profile>,
    pub decisions: Vec<Assignment>,
    pub positions: Vec<Position>,
    pub editions: Vec<Edition>,
    pub affiliations: Vec<Affiliation>,
    pub hints: Vec<Value>,
    papers: Vec<Value>,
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
            }
            CorrectionRequest::Split {
                source,
                target,
                paper_ids,
                affiliations,
            } => {
                let ids = paper_ids.iter().copied().collect::<BTreeSet<_>>();
                let keys = affiliations.iter().copied().collect::<BTreeSet<_>>();
                if ids.len() != paper_ids.len()
                    || keys.len() != affiliations.len()
                    || (ids.is_empty() && keys.is_empty())
                {
                    return Err(Error::Invalid(
                        "select distinct papers or affiliations to split".into(),
                    ));
                }
                next.move_decisions(*source, *target, Some(&ids))?;
                next.move_affiliations(*source, *target, Some(keys))?;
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
        Ok(())
    }
}
