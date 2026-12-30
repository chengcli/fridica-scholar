# Verify catalogue integrity

Run `fridica-scholar db integrity` on the database host with
`SCHOLAR_DATABASE_URL` pointing to the intended Scholar database. Use a
role with read access to the trusted workspace, shared catalogue and
migration ledger. Run this command after synchronization and on restored
copies before switching clients to a new service.

The command uses one read-only, repeatable-read PostgreSQL transaction.
It makes no repairs and applies no migrations. It accepts a complete
prefix of the migrations embedded in the running build, starting at 0005.
An unknown version, failed migration or checksum mismatch stops the check.

## Check a sync

Save a baseline from a known good database. Keep reports private.
They contain counts, fingerprints and up to five affected UUIDs per
failed check. They omit names, notes, paper titles, source keys and
evidence text.

```sh
umask 077
fridica-scholar db integrity > before.json
```

After replaying the **same** source data without other writes, run

```sh
fridica-scholar db integrity --compare before.json > replay.json
```

A successful check exits with status 0 and writes JSON with `ok` set to
`true`. Violations or differences produce a JSON report on standard output
and exit status 1. Connection, schema or baseline errors also fail and may
leave the output file empty. Keep the original baseline until verification
is complete. Only a complete, successful report can serve as a baseline.

- **findings** identify inconsistent records at the time of the check.
  Each count refers to distinct entities affected by that check.
- **changed** names the domains whose counts or fingerprints differ from
  the baseline. A change can be legitimate. A new submission or a curator's
  decision changes the corresponding domains even when the data is valid.
  For an intentional change, inspect the relevant history and run the
  standalone check again before accepting a new baseline.
- **domains** report row counts and SHA-256 fingerprints of complete
  projected records, sorted by row digest. This also detects changes that
  preserve counts, such as swapped citation endpoints, a different author
  UUID, or edited supporting evidence. Timestamps use UTC. Observation
  refresh times and derived search keys are excluded. The provisional
  domain counts active positions with no person assigned. These are valid.

## Verify a restore and an upgrade

Pause writers for the baseline and [backup](../library.md#backup-and-restore)
so that both describe the same data. Restore into a separate database.
Use the same CLI build for both reports. In a shell with
`SCHOLAR_RESTORE_URL` set to that copy, verify the restore before the
upgrade, then verify the upgrade separately.

```sh
set -e
umask 077
export SCHOLAR_DATABASE_URL="${SCHOLAR_RESTORE_URL:?set the restored database URL}"
fridica-scholar db integrity --compare before.json > restored.json
fridica-scholar db migrate
fridica-scholar db integrity --compare restored.json > upgraded.json
```

Comparisons cover every domain present in the earlier schema. A migration
can introduce new domains, such as journal identities in 0006, identity
corrections in 0010, [profile facts](../p7/README.md#what-works-today) in 0014 or
[known works and unobtainable marks](../p7/README.md#list-works-and-build-the-corpus)
in 0016, [mentorships](../p7/README.md#record-and-read-the-lineage) in 0017 or
[profile removals](../p7/README.md#use-the-profile-in-other-clients-and-remove-it) in 0018. The new domains undergo structural checks and appear
in the new baseline. Corpus entries are rebuilt from parses and reviewed
bylines and are not compared. Downgrades are rejected.

## Investigate a finding

| Check | Where to look |
| --- | --- |
| `entity_reservation`, `catalogue_reservation` | Compare the affected entity's UUID and type against the persistent registry. |
| `canonical_identifier`, `version_binding`, `doi_binding`, `journal_assignment` | Inspect the paper, edition or journal and its normalized identifiers. A paper can have both a preprint and a published edition. |
| `source_binding`, `source_observation`, `source_positions` | Compare the saved source snapshot with its external key, version, contributor order and current entry UUIDs. A missing position is reported by paper UUID. |
| `verified_position`, `authorship_decision`, `published_author` | Compare assignments against current identifiers, [confirmed authorship decisions](identity.md) and the ORCID verified at publication. A changed ORCID may require fresh review of a catalogue entry. |
| `affiliation`, `directed_citation`, `article_citation` | Inspect the documented interval, evidence and the original citing and cited UUIDs. |
| `profile_reservation`, `profile_fact` | Compare the institution or position UUID against the registry. An accepted or rejected identifier or position must belong to a current profile and carry evidence. |
| `removed_profile` | A removed profile must be current and hold no source, position, identifier, mentorship, run, progress or unobtainable mark. |
| `lineage_link` | A mentorship must be registered, carry evidence once decided and link two current profiles. Only a rejected link may stay with a retired profile. Accepted links must not make a person their own academic ancestor. |
| `redirect_cycle`, `retired_profile`, `correction_history`, `merge_redirect` | Check [identity correction history](corrections.md) before considering another change. |

The Rust API exposes the same checks through `Store::integrity(None)` and
`Store::integrity(Some(&baseline))`. This report covers trusted records
and shared identities, including reserved editions. It does not read
private user libraries, content grants, page images or vectors. Check
[account isolation](accounts.md) and [article recovery](../p4/storage.md)
separately. A clean report cannot establish that a curator chose the
right person or that a backup is authentic.
