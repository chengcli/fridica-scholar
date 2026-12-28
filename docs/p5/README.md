# P5 · Curate the PostgreSQL library

P5 covers database curation. Curators verify papers, people, journals
and the relationships between them. PostgreSQL is the source of truth. Zotero
and external catalogues supply candidate records. Preserve each source's
claims separately from the curator's decision and supporting evidence.

**P5.0 through P5.4 are available in this checkout.** Use the
[candidate comparison](identity.md#compare-candidates-for-one-entry) to
check a name against existing profiles. A curator can [preview, apply and
undo a merge or split](corrections.md). The database operator can
[check integrity and compare snapshots](integrity.md) without writing
to the library. The
[research history view and analysis plan](../p6/README.md) use these records
and have their own acceptance checks.

[Private account setup](accounts.md) covers migrations 0006 through 0009,
multiple reference managers, journal identifiers and the default catalogue
index introduced in migration 0011. Migration 0012 adds [full document and
page access](accounts.md#read-a-shared-document). The [architecture review](catalogue.md) explains why account,
work, article and author UUIDs are independent. The curation operations
below use the trusted curator workspace.

Use [batch enrichment](enrichment.md) to compare DOI evidence from
Crossref, OpenAlex and NASA ADS, inspect a proposed set of decisions
and apply the reviewed plan. For an existing manager library, follow the
[ownership transfer](accounts.md#upgrade-a-trusted-workspace) to preserve
verified indexes when users move to private accounts.

## Delivery order

| Phase | Work | Exit check |
| --- | --- | --- |
| P5.0 · Inventory | Count papers, metadata coverage, profiles, confirmed papers and citations. | Multiple sources for the same paper count once. An empty library gives actionable next steps. |
| P5.1 · Stable identities | Give each name in each source’s author list its own UUID. Link verified entries to a person UUID and pair the profile with an ORCID when known. | Reimport preserves unchanged IDs. Two identical names remain distinct. A conflicting identifier blocks a link. |
| P5.2 · Resolve namesakes | Compare competing profiles using saved identifiers, aliases, coauthors, affiliations and other source evidence. Explain conflicts and preserve unresolved entries. | Ties and contradictions stay unresolved. A matching name alone never confirms authorship. |
| P5.3 · Correct mistakes | Preview and reverse mistaken merges or splits. Preserve identifiers, supporting evidence and decision history. | A reversal restores all prior assignments. Stale edits fail and retired UUIDs stay reserved. |
| P5.4 · Verify database integrity | Reconcile papers, source positions, authorships, affiliations and directed citations across reimports, upgrades and restores. | The restored library has the same UUIDs, verified ORCIDs, unresolved entries, links and evidence as the original. |

## Check library coverage

Use a matching [service and Python client](../library.md#connect-a-workstation).
Either metadata role can read the inventory with `GET /v1/inventory`,
`Store::inventory()` in Rust or the following Python call.

```python
from fridica_scholar import Library

db = Library()
print(db.inventory())
```

`with_byline` counts papers with an author list. `confirmed_papers` counts
papers linked to at least one confirmed person. A paper can count toward
both while some individual names still need verification.

Run this read-only inventory on the database host. It counts each paper once
even when several sources supply the same byline or topic. Keep operational
counts in the deployment report.

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '15s';
SELECT count(*) AS papers, count(year) AS dated, count(doi) AS with_doi,
       count(*) FILTER (WHERE jsonb_array_length(contributors) > 0) AS with_byline,
       count(*) FILTER (WHERE cardinality(topics) > 0) AS with_topics,
       (SELECT count(*) FROM scholar_authors WHERE redirect_to IS NULL) AS profiles,
       (SELECT count(DISTINCT paper_id) FROM scholar_authorships
        WHERE status = 'confirmed') AS confirmed_papers,
       (SELECT count(*) FROM scholar_citations) AS citation_edges
FROM scholar_records;
COMMIT;
```

## Verify records and relationships

1. **Identify the paper.** Match normalized publication identifiers and
   [source mappings](../library.md#metadata-and-sync). Keep conflicting
   identifiers separate until reviewed. Preserve the paper UUID on reimport.
2. **Verify the person.** Compare profiles with `db.byline_candidates(entry_id)`.
   Verify the identity and confirm a known paper through
   [local discovery](../discovery.md#try-local-discovery). Check each
   [source position](identity.md#verify-a-person-and-a-position) separately.
   Keep a source's ORCID claim alongside the reviewed profile identifier.
   A name, collection, `Indexed` tag or embedding cannot confirm authorship.
3. **Record the evidence.** Keep documented affiliations separate from
   institutions printed on papers. For a citation, check the bibliography,
   resolve both paper UUIDs and save the direction and reference location
   with `db.add_citation`. Different evidence for the same pair requires review.
4. **Check corrections.** Read the affected [events](../library.md#api-reference).
   Verify that a rejected or revoked link stays cleared after synchronization.
   Keep the remaining provisional entries available for later review.

## Verify an upgrade or restore

[Migration 0005](../../migrations/0005_byline_identity.sql) adds source entry
UUIDs to existing bylines. Apply it as the schema owner, grant the
[runtime role access](../p4/storage.md#separate-the-runtime-from-the-owner)
and start the matching service. Existing bylines require no reimport.

[Migration 0010](../../migrations/0010_identity_corrections.sql) adds person
redirects and a correction ledger. Reapply the [API grants](../p4/storage.md#separate-the-runtime-from-the-owner)
after migrating. The inventory query above uses this schema. The integrity
command can also read a verified migration prefix starting at 0005.

Use a disposable database for the [integration tests](../library.md#integration-tests)
and [restore rehearsal](../library.md#backup-and-restore). Include two
identical names on one paper, link only the second, and verify both entry
UUIDs and the linked person's ORCID after restore. Remove one name on a
separate test copy and check that the remaining entry inherits no assignment.
Verify the citation endpoints, direction, evidence and audit history as well.

P5 is complete when the library can preserve and correct these records
through sync and recovery. Unresolved identities are valid database states.
