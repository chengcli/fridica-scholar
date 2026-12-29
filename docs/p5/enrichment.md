# Enrich the trusted catalogue

Use the Python distribution of `fridica-scholar` with a trusted curator
credential. This command can create profiles, confirm author positions,
record directed references and publish verified facts to the shared
catalogue. For published editions it can append newly verified references
after review. Use the
[correction workflow](corrections.md) for existing decisions.

## Preview the evidence

Set `SCHOLAR_URL` and `SCHOLAR_TOKEN` in the curator's protected
environment. Choose a separate workspace for each deployment. Anyone
who can read it can see which DOIs and author positions you are curating.

```sh
umask 077
work="$HOME/.local/share/fridica-scholar/enrichment"
fridica-scholar enrich --workspace "$work" --ads
```

An online preview sends DOIs from the trusted workspace to Crossref and
OpenAlex. It excludes personal library endpoints. It sends no PDF, notes,
source keys or author lists. Set `SCHOLAR_OPENALEX_API_KEY` if available.
With `ADS_TOKEN`, Scholar can ask NASA ADS about DOIs that both providers
missed. Include `--ads` to check the full selection against ADS.

The preview writes a private `plan-<sha256>.json` file and prints the path,
digest and counts. The service stays unchanged. Inspect the following
sections before approving publication.

- **articles** requires agreement with at least two provider records on
  DOI and title, with a one-year tolerance when the local year is known.
  A journal needs a valid OpenAlex ISSN-L and a matching ISSN from another
  source. A verified paper can lack a journal.
- **people and links** require a checked ORCID at the matching author
  position with a publisher or author claim and a second provider.
  Names alone cannot assign a person. Multiple OpenAlex clusters for
  one ORCID can leave the OpenAlex ID unset.
- **citations** includes only directed references between verified
  editions in this inventory, corroborated by two or more providers.
  Coverage depends on deposited references.
- **reference_appends** groups new citations by previously published edition.
  Review the target DOIs and expected revision alongside the citation evidence.
  Apply checks the directed links again and preserves every existing reference,
  author, journal and edition field. A changed revision blocks new writes.
  References already in the trusted graph are excluded from new proposals.
- **held and provider_errors** explain unresolved decisions and missing
  responses. A hold on a person or journal can coexist with verified
  edition metadata. Source names without sufficient evidence retain
  their provisional UUIDs. A lack of candidates is a valid result.

Use `--offline` to consult the cache without contacting any provider.
Keep `--ads` when replaying a preview that used it. Scholar still reads
the current inventory from the API. A normal preview retries missing
responses. Use `--refresh` to request fresh evidence.

## Apply a reviewed plan

Pause competing curator edits. Use the digest printed by the preview
after reviewing the corresponding file.

```sh
fridica-scholar enrich --workspace "$work" --apply "$digest"
```

The command verifies the digest and paper identities, then uses the
curator API without contacting providers. Each successful operation
persists independently. An interrupted run can resume with the same
digest. Replaying it preserves existing links, citations and editions.

Review `result-<sha256>.json` for new writes and conflicts. Conflict
indices are zero-based within the named plan section. Conflicts produce
a nonzero exit. Rebuild the preview if the underlying evidence changed.
Run [integrity checks](integrity.md) after the batch and repeat the
offline preview to check for unexpected new decisions. Keep caches,
plans and reports private.
