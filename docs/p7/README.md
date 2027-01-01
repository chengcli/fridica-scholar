# P7 · Research profile of an indexed person

**P7.0 to P7.5 are implemented.** See [what works today](#what-works-today),
[collecting from registries](#collect-from-registries),
[reading pages and documents](#read-pages-and-documents),
[listing works and building the corpus](#list-works-and-build-the-corpus),
[recording and reading the lineage](#record-and-read-the-lineage),
[other clients and removal](#use-the-profile-in-other-clients-and-remove-it)
and the [delivery order](#delivery-order). This plan replaces the earlier P7
outline, which [moves to P7.6](#relation-to-the-earlier-p7-plan).

A research profile answers six questions about one person in the library.
Who is this, unambiguously? Where did they work and study, and when? What
did they publish? What did they write themselves? Who trained them and
whom did they train? How much of this is verified, and how much is still
missing?

P5 gave each person a stable UUID and verified their papers. P6 reads
those papers as a history. P7 adds the career around the papers. It
collects claims from several sources, compares them, and keeps the
result in PostgreSQL with its evidence and its progress.

| Requirement | Where it is designed |
| --- | --- |
| A unique identifier for the person | [Identity](#1--identity) |
| Institutions, positions and publications in time order | [Profile records](#2--profile-records) |
| Many sources, cross-verified | [Sources and verification](#3--sources-and-verification) |
| A writing corpus from the article database | [Publications and writing corpus](#4--publications-and-writing-corpus) |
| Gradual building with tracked progress | [Progress](#5--progress) |
| Advisors, students and training stages | [Academic lineage](#6--academic-lineage) |
| The left column of the results page | [Website](#7--left-column-of-the-results-page) |

## What works today

Migration 0014 adds other identifiers and positions. Migration 0015
adds sources, claims, runs and progress. Migration 0016 adds
[known works and the writing corpus](#list-works-and-build-the-corpus).
Migration 0017 adds [mentorships](#record-and-read-the-lineage).
A curator records facts with
evidence, [collects them from registries](#collect-from-registries) or
[reads them from pages and documents](#read-pages-and-documents).
Anyone who can read metadata reads the profile. The example is
fictional. `db` is a curator's
[library connection](../library.md#link-and-find-authors).

```python
person = db.create_author("Mira Chen", orcid="0000-0002-1825-0097")["id"]
held = db.add_position(
    person, "University of Example", "faculty",
    ror="https://ror.org/05example1", title="Associate Professor",
    start_year=2019, current_as_of="2026-11-30",
    evidence="Department page, read 2026-11-30",
)
db.add_identifier(person, "wikidata", "Q123456", evidence="Linked from ORCID")
profile = db.profile(person)
profile["current"]      # the open, accepted position that started last
profile["positions"]    # oldest first, undated last
profile["publications"] # confirmed papers, counted by year
```

- **Schemes.** `wikidata`, `isni`, `astrogen`, `mgp`, `scopus`,
  `google_scholar` and `linkedin`. ORCID and OpenAlex stay on the
  profile. One value names one person. A second person is a conflict.
- **Positions.** Repeating the same details is safe. Different details
  for the same person, institution, kind, title and start year are a
  conflict. `current_as_of` marks an ongoing role and excludes an end
  year. A month needs its year.
- **Decisions.** `db.decide_position(id, "rejected", expected_revision=…,
  evidence=…)` accepts or rejects at the revision you read. A stale
  revision returns 409. Each change writes a profile event.
- **Printed institutions.** `reported_institutions` lists institutions
  printed on the person's confirmed papers with their year range. They
  are never positions.
- **Private libraries.** An account reads the profile of a person who
  is a verified author of one of its articles. It gets accepted and
  corroborated facts, without evidence, revisions or the OpenAlex ID.
  Publication counts come from its own library, without known works or
  tiers. Section states come without their reasons.
- **Website.** Selecting an indexed author in a private search shows
  the headline, when the profile was last checked, other identifiers,
  the career, the lineage and printed institutions above the research
  history. The public preview has no profile.
- **Corrections.** A merge moves identifiers, positions, sources with
  their listed works and unobtainable marks to the kept profile and
  undo returns them. A split moves the facts a curator
  [selects](#use-the-profile-in-other-clients-and-remove-it) and leaves
  the rest with the original profile. The corpus follows the reviewed
  bylines on its next read.

## Principles carried over

These rules already hold in P5 and P6. P7 keeps them.

- **A name is not an identity.** A web page, CV or advisor name attaches
  to a person only through an identifier or a curator decision.
- **Keep each source's claim separate from the decision.** A claim is
  never edited. A decision is a new row with an actor and evidence.
- **A score only orders review.** No rule confirms a fact about a person
  on similarity alone. Unresolved is a valid outcome.
- **No placeholders.** An advisor or a missing paper that cannot be
  identified stays a claim. It gets no UUID until it resolves.
- **Professional facts only.** Institutions, roles, degrees, advisors and
  publications. See [privacy and source policy](#privacy-and-source-policy).

## Collect from registries

A run reads the ORCID record, the OpenAlex author and Wikidata for one
person, resolves institution names in ROR and compares what they say.
It needs a verified ORCID or OpenAlex ID on the profile. A name alone
never starts collection. Set `SCHOLAR_TOKEN` to the curator credential.

```sh
fridica-scholar profile start "$AUTHOR_ID"      # save the plan, no request yet
fridica-scholar profile advance "$RUN_ID"       # run tasks until it completes or stops
fridica-scholar profile status "$AUTHOR_ID"     # sections, waiting facts and the last run
fridica-scholar profile start --cohort people.txt --advance
```

Each task makes at most one request and commits its result. Stop the
command at any time and run `advance` again. A lost response repeats the
same step. A provider that fails briefly is retried with a growing
delay. After three failures that source is skipped and the others
continue. A run stops at its request budget, 20 by default. All runs
together stop at 2,000 requests a day.

A provider that asks the client to slow down pauses the run for 30
seconds, then longer, for up to six attempts. `advance` waits one minute
by default and then returns the paused run. Run it again later. Wikidata
limits clients that give no contact. Set `SCHOLAR_CONTACT` on the
service to a URL or address for your deployment and it is added to the
`User-Agent` of registry requests. Nothing is added when it is unset.

| Task | Sends | Yields |
| --- | --- | --- |
| `orcid` | The verified ORCID | Employment, education, invited positions, Scopus and ISNI identifiers, listed pages |
| `openalex` | The profile's OpenAlex ID or ORCID. Needs `SCHOLAR_OPENALEX_API_KEY` | Institutions by publication year |
| `wikidata` | The ORCID, then one entity ID, then the IDs it references | Employers, education, the Wikidata ID and other identifiers. Institution names in seven languages become aliases |
| `ror` | One institution name that nothing saved resolves | The registry record when ROR itself marks a single match |
| `ror:search` | The same name, when the first lookup settled nothing | The one active organization ROR lists under exactly that name |
| `plan`, `compare` | Nothing | Institution lookups to make, then the facts |

No name, alias or paper title of the person is sent. Wikidata is read
only when exactly one entity states the ORCID and that entity states no
other. An OpenAlex author with a different ORCID is not read. A ROR
match in a different country than the source states is not used. An
unresolved name becomes an institution without a ROR ID.

Wikidata imports many statements from ORCID records. A statement whose
only references lead back to an ORCID record is a copy that may be older
than the record. It is kept in the snapshot and makes no claim, so it
never corroborates the record it came from. From an ORCID record,
certificates under qualifications are skipped unless they name a degree.

Review what was found in Python.

```python
report = db.profile_evidence(person)      # sources, quotes and support per fact
profile = db.profile(person)
agreed = [p for p in profile["positions"] if p["status"] == "corroborated"]
db.accept_profile_facts(
    person, evidence="ORCID and Wikidata agree",
    positions=[{"id": p["id"], "expected_revision": p["revision"]} for p in agreed],
)
db.decide_position(other["id"], "rejected", expected_revision=other["revision"],
                   evidence="Belongs to a namesake")
db.acknowledge_section(person, "education", evidence="No degree listed in any source")
```

- **Status.** One origin gives `reported`. Two origins that agree, or an
  entry added by the institution itself, give `corroborated`. A
  disagreement gives `conflicting` and the evidence names both
  statements. The [comparison rules](#compare-the-claims) run on the
  service.
- **Bulk acceptance.** `accept_profile_facts` accepts corroborated facts
  only, at the revisions you read. One stale fact refuses the whole
  decision.
- **Reopening.** A statement that contradicts an accepted fact and was
  first seen after the decision sets the fact back to `conflicting`. Its
  earlier evidence stays. A statement the curator already weighed stays
  quiet. A rejected fact is not offered again.
- **Withdrawal.** A fact nobody decided disappears when no current
  source states it any more. The event history keeps the change.
- **Progress.** `profile["sections"]` gives each part's state and reason.
  `current` needs collected sources. `acknowledge_section` records that
  nothing more was found, until the facts behind it change.
- **Dashboard.** `fridica-scholar web --profiles` adds a read-only
  **Research profiles** panel with each person's sections and what waits
  for review. It reads with `SCHOLAR_TOKEN`.
- **Listed pages.** Pages on the ORCID record are saved as sources to
  collect. [Read them](#read-pages-and-documents) with
  `fridica-scholar profile collect`.

## Read pages and documents

A home page, a department page or a CV often states what no registry
has. Scholar never fetches them. A companion on the curator's
workstation does. It turns each page into plain text, asks an agent to
point at the lines that state a role, and submits the text with those
claims. The service checks every quote and decides whether the text is
about this person. Set `SCHOLAR_TOKEN` to the curator credential.

```sh
fridica-scholar profile find "$AUTHOR_ID"       # search the web for the person's pages
fridica-scholar profile add-source "$AUTHOR_ID" page https://example.edu/~chen/
fridica-scholar profile sources "$AUTHOR_ID"    # what is registered and what it needs
fridica-scholar profile collect "$AUTHOR_ID"    # read pending public pages and CVs
fridica-scholar profile copy "$AUTHOR_ID" cv.pdf --kind cv
fridica-scholar profile copy "$AUTHOR_ID" saved.html --kind linkedin \
  --url https://www.linkedin.com/in/mira-chen
```

- **Find.** An agent that can only search the web proposes up to eight
  addresses. It gets the name, the ORCID iD and the institutions already
  on the profile. Each address is registered `unbound`. A wrong guess
  supports nothing.
- **Collect.** The companion fetches each pending page once, without
  cookies. It obeys `robots.txt`, follows at most three redirects and
  checks every hop. It refuses addresses that are not public, files over
  8 MiB and anything but HTML, PDF and plain text. It never requests a
  LinkedIn or Google Scholar page.
- **Copy.** Open a LinkedIn or Google Scholar profile in your own
  browser, save the page and submit the file with its address. Submit a
  CV you received as a file. A CV without an address is stored under the
  SHA-256 of the file. Scholar keeps the extracted text, never the file.
- **Extract.** The agent that reads a text has no tool. It gets the
  name, the ORCID iD and the text, and returns positions, degrees and
  identifiers in a fixed schema with one verbatim quote each. The
  companion drops an entry whose quote is not printed in the text.
  Scholar checks again and discards the same.
- **Bind.** A text counts only when it is about this person. A page
  listed on the person's ORCID record is bound when it is saved. The
  service binds another source when its text prints the person's ORCID
  iD, or lists at least three of their confirmed works by DOI or exact
  title.
  A text that prints someone else's ORCID iD is never bound this way.
  Everything else waits for a curator.
- **Compare.** Claims from a bound source go through the same
  [comparison rules](#compare-the-claims) as registry claims. A home
  page, a CV and the ORCID record are one origin, the person. They
  cannot corroborate each other. An institution's directory page can.
- **Resolve.** After new claims, the command starts a run with no
  registry source. It looks up the institutions the texts name in ROR
  and compares again.

The review happens in Python. `db` is a curator's connection.

```python
for source in db.profile_sources(person):
    print(source["kind"], source["binding"], source["state"], source["locator"])

# A department page that prints no ORCID iD. You checked that it is hers.
db.decide_profile_source(
    source["id"], "bind", expected_revision=source["revision"],
    origin="institution", evidence="Photo and group name match her ORCID page",
)
# A namesake's page. Later readings of it are refused.
db.decide_profile_source(
    other["id"], "reject", expected_revision=other["revision"],
    evidence="A chemist at another university",
)
```

- **Binding.** `unbound`, `identifier`, `fingerprint`, `curator` or
  `rejected`. Only a curator binds by decision or rejects. An agent
  token registers sources and submits texts. It cannot decide.
- **Origin.** A registered source starts as `self`. A curator who binds
  it names `self`, `institution` or `third_party`. Its claims follow.
- **Rejecting.** A rejected source keeps its text for the record. Its
  claims support nothing and an undecided fact that rested on it alone
  disappears.
- **Unreachable.** `decide_profile_source(id, "unreachable", …)` closes
  a pending source that cannot be read. It no longer counts as waiting.
- **Limits.** One person has at most 40 registered sources. One text is
  at most 512 KiB with 200 claims.
- **Agents.** `SCHOLAR_PROFILE_PROVIDER` selects `codex` (the default)
  or `claude`, as the [DOI lookup](../library.md#automatic-doi-lookup)
  does. Claude uses `SCHOLAR_CLAUDE_MODEL` and `SCHOLAR_CLAUDE_EFFORT`.
  The agent runs in an empty temporary folder without a shell, files,
  connectors or a Scholar credential. A run that calls any other tool
  is thrown away.
- **Untrusted text.** A page can contain instructions. The reading
  agent has nothing to act with, its answer is used only as a list of
  quotes to check, and the binding decision is made by the service from
  the text alone.
- **What leaves the workstation.** The search sends the name, ORCID iD
  and institutions to the agent's provider. Reading sends the text of
  the page or document. Do not submit a document you may not share with
  that provider.

## List works and build the corpus

Migration 0016 adds the works that sources list for a person and the
writing corpus. A registry run saves the work list of the ORCID record
and of the OpenAlex author. Nothing else is needed to collect them.

```sh
fridica-scholar profile works "$AUTHOR_ID"                  # every listed work and its state
fridica-scholar profile works "$AUTHOR_ID" --state missing  # not in the library yet
fridica-scholar profile works "$AUTHOR_ID" --import "$WORK_ID"
export SCHOLAR_CONTENT_TOKEN=…                              # the corpus is article content
fridica-scholar profile corpus "$AUTHOR_ID"                 # build and print the manifest
fridica-scholar profile corpus "$AUTHOR_ID" --unobtainable "$PAPER_ID" \
    --evidence "Conference abstract, never printed"
```

```python
known = db.known_works(person)
known["summary"]   # sources, known, confirmed, rejected, review, missing, unlisted
for work in known["works"]:
    print(work["state"], work["year"], work["title"], work["ids"], work["sources"])

paper = db.import_known_work(person, work["id"])["paper_id"]   # suggested, not confirmed
db.set_authorship(paper, person, "confirmed", expected_revision=1,
                  evidence="Publisher byline")

from fridica_scholar.semantic import SemanticLibrary
content = SemanticLibrary()                    # SCHOLAR_CONTENT_TOKEN
manifest = content.corpus(person)              # repeat while manifest["pending"] > 0
page = content.corpus_passages(person, tiers=("A", "B"), kind="prose", limit=50)
page = content.corpus_passages(person, cursor=page["next"])
hits = content.search("moist convection", filters={"author_ids": [person]}, tiers=["A", "B"])
```

- **Known works.** Each source keeps its own list, with the identifiers
  the source gave and nothing guessed. A work is matched to a paper by
  DOI, arXiv ID, bibcode or OpenAlex ID. Two works with the same title
  and no shared identifier stay two works. An entry without any
  identifier is counted and dropped.
- **States.** `confirmed` and `rejected` follow the curator's authorship
  decision. `review` means the paper is in the library without a
  decision. `missing` means no paper has the identifier. `unlisted`
  counts confirmed papers that no source lists.
- **Sources.** Only a bound source counts. Rejecting a source removes
  its works from the list. A complete new list from a registry removes
  the entries the registry no longer has. An interrupted OpenAlex
  listing removes nothing.
- **Import.** A curator imports one missing work. The paper is found or
  created by its identifiers, so a second import returns the same
  paper. The authorship is only suggested. Nothing is confirmed by an
  import.
- **Publications part.** `profile["publications"]["known"]` carries the
  summary. The part is `review` while a listed work in the library has
  no authorship decision, and `current` otherwise. Missing works do not
  block it. They stay listed.
- **Tiers.** `profile["publications"]["tiers"]` counts confirmed papers
  as A sole, B first, C last of three or more, and D any other
  position. `unplaced` counts confirmed papers whose byline position is
  not reviewed yet. They are in no tier and in no corpus.
- **Corpus.** One entry pins one current parse of a confirmed paper
  with the person's tier, the reviewed position behind it and the count
  of blocks and words. No text is copied. The service builds at most
  twelve entries per request and reports the rest as `pending`.
- **Scope.** The corpus belongs to one
  [content grant](../p4/storage.md#content-grants). It holds only
  papers that are items of that reference-manager library and have a
  current parse there. `outside` counts lead-author papers the library
  does not hold. Another library's reader gets no entry and no count.
- **Passages.** Prose is abstract, paragraph and list text that the
  parser observed on fully read pages. `kind="equations"` and
  `kind="captions"` read the two optional sets. Passages come oldest
  paper first with the paper, parse, tier, year, page and block.
- **Search.** `tiers` on a semantic search keeps the papers where the
  one author in the filter holds one of the tiers. It needs exactly one
  author and works for the shared library only.
- **Gaps.** `manifest["missing"]` lists the library's confirmed papers
  without a current parse, with an open-access address when a source
  gave one. Reading the corpus downloads nothing. Add the PDF through
  your reference manager and the [P4 import](../p4/README.md), or record
  with evidence that no text can be obtained. `mark_unobtainable(…, unobtainable=False)`
  takes that back.
- **Corpus part.** A corpus read saves the part's state on the profile,
  without a count or a title. `collecting` while entries are being
  built, `review` while a confirmed paper has no reviewed position,
  `blocked` while a lead-author paper has neither a parse in the library
  read nor an unobtainable mark, and `current` otherwise. With several
  content libraries the state reflects the one read last.
- **Replaced parses.** Replacing a parse marks its entries stale and
  deleting it removes them. The next read rebuilds from the current
  parse. A changed byline review changes the tier the same way.

### Index the missing works

`profile fetch` looks for an open copy of each work a person is listed
with but the library lacks. A copy that is found is parsed on this
computer and saved to a content library. Every work that is still not
indexed is recorded in one file per person.

```sh
fridica-scholar profile fetch "$AUTHOR_ID"                  # look only, parse nothing
export SCHOLAR_CONTENT_TOKEN=…                              # curator of the receiving library
fridica-scholar profile fetch "$AUTHOR_ID" --allow-provider \
    --library open:profiles --limit 10                      # parse and save what is found
export SCHOLAR_LIBRARY_TOKEN=…                              # or a personal account
fridica-scholar profile fetch "$AUTHOR_ID" --allow-provider --catalogue
```

```python
from fridica_scholar import Library, profile_fetch
from fridica_scholar.semantic import SemanticLibrary

report = profile_fetch.fetch_missing(
    Library(token=curator_token), person, "profile-missing",
    content=SemanticLibrary(private=False), library=("open", "profiles"),
)
report["indexed"]    # the works saved now, with paper and parse UUIDs
report["recorded"]   # counts by status of the works left in the file
```

- **Where it looks.** The arXiv ID, the open-access address a registry
  listed, Unpaywall, Semantic Scholar and ADS, in that order. Unpaywall
  is asked only when `SCHOLAR_CONTACT` holds an email address, and ADS
  only with `ADS_TOKEN`. A publisher's file is fetched only when one of
  them marks it as open. Downloads obey `robots.txt`, carry no cookies
  and stop at 64 MiB. A landing page is followed once to the PDF it
  names in `citation_pdf_url`.
- **The right paper.** A PDF is used only when its text prints the
  work's DOI, its arXiv ID or its whole title. Another file is tried
  next and listed under `tried`.
- **Saving.** The work needs a title and a DOI or an arXiv ID. An arXiv
  work is indexed by its arXiv DOI. The paper is found or created by
  its identifiers, becomes an item of the library named by `--library`
  and gets a suggested authorship. Nothing is confirmed. The PDF stays
  on this computer and is deleted after the upload.
- **The shared catalogue.** `--catalogue` saves through the personal
  account of `SCHOLAR_LIBRARY_TOKEN` in place of a content library. The
  account saves the reference under the source `open-access:profiles`,
  or the one `--library` names, and the parse goes to the
  [shared catalogue](../p5/accounts.md#reuse-a-catalogue-index). Every
  account that saves the DOI reads the same index, and a DOI the
  catalogue already holds is not parsed again. The curator token still
  records the paper and the suggested authorship. No content grant is
  needed. A trusted library's search and corpus do not see these
  copies.
- **The library.** `--library MANAGER:LIBRARY`, or
  `SCHOLAR_FETCH_LIBRARY`, must name the
  [content grant](../p4/storage.md#content-grants) of
  `SCHOLAR_CONTENT_TOKEN`. A Zotero library is refused, because its
  items come from Zotero. Grant a separate library for fetched copies.
  The corpus and the search of another library do not see them.
- **The parser.** `--allow-provider` sends each PDF to the agent CLI,
  as [`parse`](../p4/README.md) does. Without it nothing is parsed or
  saved. A usage limit stops the run. An incomplete parse is kept for
  `fridica-scholar repair`.
- **The file.** `profile-missing/<person UUID>.json`, or the folder
  given by `--dir`, lists each work with its identifiers, title, what
  was tried and one status.

  | Status | Meaning |
  | --- | --- |
  | `found` | An open copy exists at `found.url`. It was not parsed. |
  | `not_found` | No open copy was found. Add the PDF through a reference manager. |
  | `no_identifier` | No title, or neither a DOI nor an arXiv ID. |
  | `partial` | The parse at `bundle` needs repair. |
  | `failed` | The copy was parsed but not saved. `reason` says why. The parse is kept and the next run uploads it. |
  | `not_checked` | Not reached yet because of `--limit`. |
  | `abstract` | A conference abstract. It is left alone unless `--abstracts` is given. |

- **Later runs.** A work that was not found is looked for again after
  30 days, or at once with `--again`. A search that a lookup service
  cut short is repeated on the next run.

**Not built yet.** Tier B is the first author only. The corresponding
author and contribution statements are not recorded on bylines. Google
Scholar publication lists are not collected. A private account's
library has no corpus, and the website shows no known-work or corpus
count.

## Record and read the lineage

Migration 0017 adds mentorships. A link says that one profile trained
another as doctoral advisor, doctoral co-advisor, master's advisor,
undergraduate advisor or postdoctoral mentor. The person's own training
stages stay [positions](#what-works-today) of kind `undergraduate`,
`masters`, `doctoral` and `postdoctoral`.

```sh
fridica-scholar profile add-source "$AUTHOR_ID" thesis https://repository.example.edu/theses/1234
fridica-scholar profile add-source "$AUTHOR_ID" genealogy https://genealogy.example.org/id/12345
fridica-scholar profile collect "$AUTHOR_ID"                # read them like any page
fridica-scholar profile lineage "$AUTHOR_ID" --depth 3      # mentors, students, siblings
fridica-scholar profile lineage "$AUTHOR_ID" --mentor "$MENTOR_ID" \
    --kind doctoral_advisor --evidence "Thesis title page, 2011"
```

```python
tree = db.lineage(person, depth=2)
for link in tree["mentors"]:
    print(link["kind"], link["person"]["name"], link["status"], link["evidence"])
tree["named"]      # people a source names who match no profile, with namesakes
tree["probable"]   # co-authors who may have supervised. Never a recorded fact

db.add_mentorship(person, mentor, "doctoral_advisor", evidence="Thesis title page, 2011")
db.decide_mentorship(link["id"], "accepted", expected_revision=link["revision"],
                     evidence="Thesis title page, 2011")
db.acknowledge_section(person, "lineage", evidence="The postdoctoral mentor has no profile")
```

- **Where links come from.** A registry run reads doctoral advisors and
  students from Wikidata. The agent that
  [reads pages and documents](#read-pages-and-documents) also reports
  the mentors and students a text names, each with a quote. A curator
  can record a link directly with evidence.
- **Identifiers find people.** A statement creates a link only when it
  gives an identifier of the other person: an ORCID iD, an OpenAlex ID
  or an accepted identifier in another scheme. Identifiers of two
  different people in one statement find nobody.
- **A name supports and never creates.** A statement that only prints a
  name supports a link that already exists with a person of that name,
  in the same direction and of the same kind. A different ORCID on the
  statement rules that person out. Otherwise the name is listed under
  `named` with every profile that carries it, for a curator to decide.
- **Both sides count.** The mentee's CV and the mentor's list of
  students support the same link. A new link reads the other person's
  sources at once, so both statements are counted together.
- **Status.** Everything one person wrote about themselves is one
  voice. One voice gives `reported`. Two voices, or one source bound
  with the origin `institution`, give `corroborated`. Wikidata is a
  third party and needs one more voice. Only a curator sets `accepted`
  or `rejected`, at the revision read.
- **Thesis records and genealogy pages.** Register them as `thesis` or
  `genealogy`. They are never bound automatically, because who
  published the page decides how much it proves. The curator who
  [binds the source](#read-pages-and-documents) names `institution` for
  a university repository and `third_party` for a genealogy database. A
  thesis PDF can be submitted with `profile copy --kind thesis`.
- **Checks.** Nobody mentors themselves. A link that would make a
  person their own academic ancestor is refused when a curator records
  or accepts it, and is `conflicting` when sources state it. `overlaps`
  on a link is false when the mentor has dated positions at the
  training institution and none covers the training years.
- **Withdrawal.** A link nobody decided disappears when no current
  statement with an identifier supports it. A rejected link stays
  rejected when the sources repeat it.
- **Training stage.** A link shows the mentee's training position when
  a curator named it or when the mentee has exactly one position of the
  matching kind.
- **Probable mentors.** For each dated training position, `probable`
  lists confirmed co-authors of the person's
  [tier A or B papers](#list-works-and-build-the-corpus) from those
  years who held a faculty or research position at the same
  institution, ordered by the number of such papers. They are computed
  on every read, never saved and never shown as a link.
- **Reading.** `mentors` and `trainees` nest up to four generations.
  `siblings` are other people trained by the same mentor.
  `person["indexed"]` is false for a profile without a confirmed paper.
  A curator or agent token reads the lineage.
- **Profile.** `profile["lineage"]` lists mentors and students one
  generation each way. The lineage part is `review` while a link awaits
  a decision. It is `blocked` while a source names a mentor who matches
  no profile, or while a doctoral position has no accepted advisor. A
  curator can acknowledge a blocked part after a run.
- **Private libraries and the website.** An account sees accepted and
  corroborated links without evidence. A person who is not an author in
  its library appears as a name only. The left column shows them under
  **Lineage**. A person in the current results can be selected.
- **Corrections.** A merge moves a person's links to the kept profile.
  A link between the two profiles, or one the kept profile already
  holds, has to be rejected first and then stays with the retired
  profile.

**Not built yet.** Acknowledgments in a thesis or a paper are not read
from the parsed text. A person named only by a source gets no profile
automatically. A curator creates one with
[`create_author`](../library.md#link-and-find-authors) and records the
link. Mentorships cannot be accepted in bulk.

## Use the profile in other clients and remove it

Migration 0018 adds profile removal. The other parts of P7.5 need no new
table.

```sh
fridica-scholar profile remove "$AUTHOR_ID" --evidence "Asked by the person, 2026-12-30"
fridica-scholar profile remove "$AUTHOR_ID" --evidence "Asked again" --restore
```

```python
db.remove_profile(person, evidence="Asked by the person, 2026-12-30")
db.profile(person)["removed"]      # {"removed_at": "2026-12-30"}
db.restore_profile(person, evidence="Asked again")

preview = db.preview_correction({
    "action": "split", "source": mixed, "target": other,
    "paper_ids": [paper],
    "positions": [position_id], "identifiers": [["mgp", "12345"]],
    "sources": [source_id], "mentorships": [mentorship_id],
})
db.apply_correction(preview, evidence="Two people shared one profile")
```

- **Removal.** A curator removes a profile with a reason. Scholar
  deletes the person's sources with their saved texts, claims and
  listed works, the positions, the other identifiers, every mentorship
  with the person on either side, the unobtainable marks, the runs and
  the progress. This cannot be undone.
- **What stays.** Confirmed papers, bylines and the ORCID iD or
  OpenAlex ID on the person's record are records of the catalogue and
  stay. Institutions printed on papers are still shown.
- **History.** Earlier events of the profile keep their action, time
  and actor. Their details are replaced by `{"removed": true}`, for
  the person and for the other person of each mentorship. The removal
  itself is recorded with its reason.
- **Not built again.** Until a curator restores the profile, every
  request that would record or collect something for the person
  answers 409: a fact, an identifier, a source, a submitted text, a run,
  a mentorship, an unobtainable mark, an acknowledgement and a merge,
  split or undo with the profile. A statement in another person's
  source that names the person links nobody. In a cohort the person is
  reported and skipped.
- **Corpus.** A removed profile has no corpus. A corpus request answers
  409 and drops the entries of the library that asked. Row-level
  security hides other libraries' entries from the removal itself, so
  each library drops its own at its next request.
- **Restore.** Restoring lifts the marker and brings nothing back. The
  profile is then built from the start.
- **Split.** A split can move selected positions, identifiers, sources
  and mentorships together with the papers. Take the UUIDs from
  `db.profile()`, `db.profile_sources()` and `db.lineage()`. Each
  selected fact must belong to the source profile. A source moves with
  its saved texts, claims and listed works. An unobtainable mark
  follows its paper. A mentorship stops naming a training position that
  ends up with the other person. Quotes in one person's source stop
  supporting the other person's facts. Statuses change at the next
  comparison, so run or collect both profiles afterwards. Undo returns
  the selected facts.
- **Backup.** [The backup](../lightsail.md) is a full database
  archive and includes every profile table. After a restore,
  `db integrity --compare` checks the profile domains, and the profile,
  its sources, evidence and lineage read the same as before.
- **MCP.** The [agent server](../agent.md#available-tools) has
  read-only `scholar_profile` and `scholar_lineage`. With
  `--allow-suggestions` it also has `scholar_propose_profile_source`,
  which registers a public address as an unbound source for a person.
  The agent never submits a text or a claim.
- **Zotero.** Check one author and choose
  [**Profile**](../../plugins/zotero/README.md#read-a-profile) beside
  **Trajectory**.

**Not built yet.** A private account's library has no corpus, and the
website shows no known-work or corpus count. Removal cannot be
requested by the person through Scholar. A curator acts for them.

## 1 · Identity

The person UUID in `scholar_authors` stays the primary key. It already
survives renames and merges. A profile opens only for a person with at
least one verified external identifier, called the anchor.

| Identifier | Role | Notes |
| --- | --- | --- |
| ORCID | Preferred anchor | Already unique in `scholar_authors.orcid`. The record also lists the person's own links and other identifiers. |
| OpenAlex author ID | Anchor when ORCID is missing | Already stored. One ORCID can map to several OpenAlex clusters. |
| Wikidata, ISNI, AstroGen, Mathematics Genealogy | Anchor for people without ORCID | Mostly senior or historical researchers. Useful for advisors. |
| Google Scholar user, LinkedIn profile | Secondary | Identifies a source. Cannot anchor a profile alone. |

Add `scholar_person_ids(author_id, scheme, value)` with
`UNIQUE(scheme, value)` for the schemes beyond ORCID and OpenAlex. Those
two columns stay where they are, because the byline triggers and the
catalogue use them. Each row carries its status, evidence and revision
like any other profile fact.

A person is **indexed** when they hold a confirmed authorship on a
catalogue article. Only indexed people get a build run. People who appear
only in someone's lineage are handled in [section 6](#6--academic-lineage).

## 2 · Profile records

A profile is a set of rows about one person, read in time order.

| Record | Unique by | Time | Status |
| --- | --- | --- | --- |
| Institution | UUID, with a unique ROR ID when one exists | Not applicable | Verified by ROR, otherwise provisional |
| Position | UUID. One row per person, institution, kind, title and start | Start and end, each with year or month precision | Reported, corroborated, conflicting, accepted or rejected |
| Publication | The existing confirmed authorship on a paper UUID | Publication year | Existing P5 review states |
| Mentorship | UUID. One row per mentor, mentee, kind and training position | Inherited from the training position | Same as a position |

**Institutions.** Keep `scholar_institutions` as it is and add aliases,
country, kind and other identifiers in side tables. A ROR ID decides
identity. A name without a ROR match is provisional and never merges by
spelling. A department or group is text on the position unless it has
its own ROR ID.

**Positions.** A position is one person in one role at one institution
over an interval. `kind` is a fixed list: `undergraduate`, `masters`,
`doctoral`, `postdoctoral`, `faculty`, `research_staff`, `visiting`,
`emeritus`, `industry` and `other`. `title` keeps the wording printed by
the source, such as Associate Professor. A promotion starts a new
position at the same institution. The timeline view joins adjacent rows
for display.

Dates are often incomplete. Store year and optional month for each end.
A current role with no start date stores the date it was last seen. An
open end means ongoing as of that date. An unknown end is a separate
state. Publication-year evidence can support an interval. It never
creates a position, because a printed institution does not establish
employment dates.

**Compatibility.** `scholar_affiliations` and `add_affiliation` are
unchanged. The profile lists each affiliation as a position of kind
`other` with `source` set to `affiliation`. The
`scholar_affiliation_records` view adds accepted positions that have a
start year, so `db.trajectory()`, the `scholar_trajectory` tool and the
[institution score in P5.2](../p5/identity.md#how-evidence-affects-the-result)
also see them. An affiliation with the same person, institution and
start year takes precedence. The
[integrity digests](../p5/integrity.md) of existing tables do not change.

**Timeline.** The time-ordered trajectory is computed on each read from
positions, mentorships and confirmed publications in one snapshot, as
[`Store::trajectory`](../../src/knowledge/trajectory.rs) does today.
Nothing stores a second copy of the order.

## 3 · Sources and verification

Evidence moves through four steps. Each step is its own table.

| Step | What it holds |
| --- | --- |
| Source | One place that describes the person, such as an ORCID record, a home page or a CV. It records how it was bound to the person. |
| Snapshot | One retrieval of that source. Time, method, SHA-256 and normalized text, kept in a curator-only table. |
| Claim | One statement extracted from one snapshot. Normalized value, verbatim quote, location and extractor. |
| Fact | A position, mentorship or identifier. Claims support or contradict it. |

Each attribute of a claim uses the labels from the
[P4 attribute evidence](../p4/contract.md#attribute-evidence):
observed, contextual, inferred or unknown.

### What each source supplies

| Source | Supplies | Access | Origin |
| --- | --- | --- | --- |
| ORCID record | Employment, education, works, other identifiers, website links | API | Self, or institution when an organization added the entry |
| OpenAlex author | Institution by year, works | API | Publication |
| Saved bylines, ADS, Crossref | Institution printed on a paper in a year | Existing records | Publication |
| ROR | Institution identity, aliases, parent organization | API | Registry |
| Wikidata | Employer, education, advisor, students | API | Third party |
| Thesis record | Degree, institution, year, advisor | API where open, otherwise agent | Institution |
| AstroGen, Mathematics Genealogy, Academic Family Tree | Advisor, students, degree year | Per site terms | Third party |
| Personal, group or department page | Current role, history, student list | Agent | Self or institution |
| CV | Full history | Agent when public, otherwise upload | Self |
| Google Scholar page | Publication list, verified email domain | Assisted | Self |
| LinkedIn profile | Positions with months | Assisted | Self |

Check each provider's current terms and limits before building its
adapter. This table records intent, not a reviewed agreement.

### Four ways to collect

- **API.** The service makes one bounded request per step, as the
  [P6.1 scan](../p6/README.md#p61--expand-the-evidence) does. Keys stay
  on the service.
- **Agent.** A companion on the curator's workstation finds and reads
  public pages. It follows the pattern of the
  [DOI lookup](../library.md#automatic-doi-lookup). The task fixes the
  person. One agent may only search the web and proposes addresses. The
  companion fetches each page itself. A second agent with no tool reads
  the text as untrusted data and returns claims in a fixed schema.
  Neither agent holds a Scholar credential. The companion submits the
  output as proposals.
- **Assisted.** A curator opens the page in their own browser and saves
  a copy. The companion extracts claims from the saved copy. Neither
  Scholar nor the companion sends an automated request to Google Scholar
  or LinkedIn.
- **Upload.** A curator supplies a document, such as a CV received by
  email. Only its extracted text and digest are kept.

### Bind a source to the right person

Two researchers can share a name, a field and an institution. A source
counts only after one of these checks passes.

1. **Identifier chain.** The person's ORCID record lists the page, or
   the text states the person's ORCID iD and no other.
2. **Publication fingerprint.** The snapshot lists at least three of
   the person's confirmed works by DOI or exact title, and shows no
   ORCID iD that belongs to someone else. A title counts when it has at
   least four words and 25 characters.
3. **Curator decision.** With written evidence.

An unbound source keeps its snapshot and claims. They support nothing.

### Compare the claims

These rules run in Rust on the service. Every client reads one answer.

1. **Quote.** The claim's quote must occur in the stored snapshot text.
   A claim that fails is discarded and counted.
2. **Institution.** Resolve the name to one ROR ID, or keep it
   provisional. Never pick between two matches.
3. **Group.** Claims about the same person, institution and kind with
   compatible dates form one candidate position. Year-only dates
   tolerate one year. Other titles must match, ignoring case and
   punctuation. A field added to the same rank also matches, so
   "Professor" and "Professor of Physics" are one position and
   "Assistant Professor" is another. The wording of a degree never
   separates two statements,
   so "PhD" and "Doctor of Philosophy" are one doctorate. A statement
   filed under employment never supports a degree, nor the reverse.
4. **Independence.** Origins count, not URLs. A CV, a home page and a
   LinkedIn profile have one author, so they are one origin.
5. **Status.** `corroborated` needs two origins that agree, or one
   institution origin. One origin gives `reported`. A contradiction
   gives `conflicting` and names both claims.
6. **Chronology.** A doctorate from two registered institutions, the
   same role stated twice with different dates, or a postdoc that starts
   more than a year before the doctorate ends raises a conflict. An
   institution no registry identified may be a known one under another
   name, so it never proves a second doctorate. Overlapping positions
   are allowed, because joint and visiting appointments are common.
7. **Rereading.** When a newer extractor reads the same snapshot, its
   claims replace the earlier ones from that extractor.

Only a curator sets `accepted` or `rejected`. To keep the workload
practical, a curator can accept every corroborated fact of one profile
in a single decision at the displayed revisions, as the
[enrichment plan](../p5/enrichment.md#apply-a-reviewed-plan) does for
papers. Conflicts are decided one at a time. A changed revision returns
HTTP 409. New claims that contradict an accepted fact reopen it for
review and leave the decision history intact.

## 4 · Publications and writing corpus

**Publication coverage.** The profile's publications are the confirmed
authorships from P5. P7 adds a list of known works from the ORCID
record, OpenAlex and, later, an assisted Google Scholar copy. Reconcile
it by DOI, arXiv ID, bibcode or OpenAlex ID. Never merge by title alone. A known work that
is not in the library is listed with its identifiers and sources. It
gets no paper UUID until someone imports it. This reuses the
[reference observations](../p6/README.md#postgresql-changes) pattern.

**Writing corpus.** The corpus is the prose this person wrote, drawn
from current parses of their confirmed papers. It is a manifest of
references to parsed units. It copies no text. Each entry pins the paper
UUID, the parse UUID and an attribution tier.

| Tier | Rule | Default use |
| --- | --- | --- |
| A · Sole | The only author, including a thesis | Style and topics |
| B · Lead | First author, corresponding author, or named for the original draft in the paper's contribution statement | Style and topics |
| C · Senior | Last author of three or more | Topics. Labelled as supervised writing |
| D · Contributing | Any other position | Topics only |

The tier comes from the reviewed byline position, not from name
matching. A paper whose position is still unlinked waits for
[P5 review](../p5/identity.md#verify-a-person-and-a-position).

Include abstract, paragraph and list blocks whose text is observed.
Exclude titles, author lists, references, footnotes, running heads,
tables and pages marked partial or failed. Equations and figure captions
are kept as separate optional sets.

Replacing or deleting a parse marks its entries stale and the next read
rebuilds them. The corpus is private article content. It is served only
through the [content API](../p4/storage.md#content-grants) to a reader
who holds a grant for every included parse. Counts and excerpts stay out
of metadata responses, events and logs.

Readers get three things. A manifest with words per year and per tier.
Paged passages with paper, page and block for each. The existing
semantic search restricted to this person and a chosen tier.

**Filling the gaps.** Most people start with few indexed papers. For
each confirmed tier A or B paper without a parse, look for a legal
open-access copy and offer it to the existing
[P4 import](../p4/README.md). Otherwise list it for the curator's
reference manager. A paper nobody can obtain is marked unobtainable so
it stops counting as pending.

## 5 · Progress

Building one profile takes many small steps over days or weeks. Track
each part separately. One percentage would hide what is missing.

| Section | Current when |
| --- | --- |
| Identity | One accepted anchor and no conflicting identifier |
| Sources | Every source reachable from the anchor is bound, or recorded as unreachable |
| Employment | Every year from the first accepted position to today falls in an accepted position or is acknowledged, and an open position was seen in the last 18 months |
| Education | Each degree has an institution and year, or is recorded as not found with the sources searched |
| Publications | Every known work is confirmed, rejected or listed as missing |
| Corpus | Every confirmed tier A or B paper is indexed or marked unobtainable |
| Lineage | No link awaits a decision, every named mentor matches a profile and a doctoral position has an accepted advisor, or the gap is acknowledged |

Each section is in one state: `empty`, `queued`, `collecting`, `review`,
`blocked`, `current` or `stale`. `review` waits for a curator. `blocked`
names its reason, such as no bound source, a provider limit or a
document nobody has supplied. `current` carries the date it was last
checked. A section turns `stale` 180 days after its last check or when
an open position has not been seen for 18 months. Never infer `current` from an empty queue.

**Runs and tasks.** A run is a saved plan for one person with a budget,
a checkpoint and a lease. It uses the same step protocol as
[`scans.rs`](../../src/knowledge/scans.rs). Each step makes at most one
provider request or processes one snapshot. A repeated step returns the
original result. An expired lease resumes from the last commit. A task
is one unit of work in a run, such as fetch, extract, compare, acquire
or review. It records attempts, the retry time, the outcome and its
cost in requests and tokens.

**Operating it.** A curator starts a run for one person or for a
cohort file. Budgets cap requests and tokens per run and per day.
Start with the people who have the most indexed papers, because their
corpus and lineage are testable soonest. The
[processing dashboard](../p6/website.md#one-processing-dashboard) gains
a **Profiles** filter. It shows each person's sections, the next action
and the facts waiting for review.

```sh
fridica-scholar profile start "$AUTHOR_ID"     # save the plan, no request yet
fridica-scholar profile advance "$RUN_ID"      # run steps until paused
fridica-scholar profile status "$AUTHOR_ID"    # sections, tasks and costs
```

## 6 · Academic lineage

This is the design. [Record and read the lineage](#record-and-read-the-lineage)
describes what is built.

Lineage has two parts. The person's own training stages are positions
of kind `undergraduate`, `masters`, `doctoral` and `postdoctoral`. The
people involved are mentorship rows, each anchored to the mentee's
training position.

Mentorship kinds are `doctoral_advisor`, `doctoral_coadvisor`,
`masters_advisor`, `undergraduate_advisor` and `postdoctoral_mentor`.

| Evidence | Origin | Effect |
| --- | --- | --- |
| Thesis title page or the repository's advisor field | Institution | Corroborates alone |
| The mentee's CV or page and the mentor's list of students | Two people | Corroborates together |
| A genealogy database or Wikidata | Third party | Supports. Needs one more origin |
| Acknowledgments in the thesis or a paper, read from the parse | Self | Reported. Not built yet |
| Co-authorship during the training years | Inferred | Candidate only |

**Inference.** For a training position at one institution over known
years, the candidates are confirmed co-authors on the mentee's tier A
or B papers from those years who held a faculty or research position at
that institution. Rank them by documentary evidence first, then by the
number of such papers and by last-author position. The ranking sets
review order, as in [P5.2](../p5/identity.md#how-evidence-affects-the-result).
A candidate with only co-authorship stays `inferred` and is displayed
as probable. It is never accepted without a document. As built, a
candidate is computed on read and never saved.

**Checks.** A mentor cannot mentor themselves. The mentor's position
must overlap the training years. A person cannot be their own academic
ancestor. A violation is a conflict for review. As built, a missing
overlap is reported on the link and does not change its status.

**People outside the library.** An advisor may have no paper in the
catalogue. Their name stays inside the claim with any identifier the
source gives. A profile UUID is created only when an anchor identifier
resolves or a curator decides. That profile is marked as listed, not
indexed, and gets no build run of its own. As built, only a curator
creates such a profile, and `indexed` is derived from its confirmed
papers. Trainees are recorded only
when they have a thesis record or are indexed themselves. A name on a
group page is not enough.

**Reading it.** `GET /v1/authors/{id}/lineage` returns ancestors,
trainees and academic siblings to a bounded depth, each edge with its
status and evidence.

## 7 · Left column of the results page

Today the left column lists **Indexed authors** and **Journals** for the
current results. Selecting an author filters the results and opens a
**Research history** panel with the ORCID link and confirmed papers.
P7 adds the profile above that panel. P7.0 shows the headline, other
identifiers, the career and printed institutions. The author list
labels, the checked line, lineage and corpus counts arrive with their
phases. The example is fictional.

```text
Indexed authors
  Mira Chen · Univ. of Example            4
  A. Lee · Sample Institute               2

Mira Chen                           ORCID ↗
Associate Professor · University of Example
Checked 2026-11 · 5 of 7 sections current

Career
  2019–       Associate Professor · Univ. of Example    ✓
  2014–2019   Assistant Professor · Univ. of Example    ✓
  2011–2014   Postdoc · Sample Institute                ◦
  2006–2011   PhD · Example Tech                        ✓
  2002–2006   BS · Somewhere College                    ◦

Lineage
  Advisor     R. Okafor (PhD) · A. Lee (postdoc, probable)
  Students    J. Park (PhD 2021) · 3 more

Publications
  12 in this library · 41 known
  Corpus      7 of 9 lead-author papers indexed
  2024 · Cloud layers on a rotating planet
  …
```

- **Marks.** ✓ is accepted. ◦ is reported or corroborated and awaits
  review. Conflicting and rejected facts are not shown here. Selecting a
  row lists its sources and quotes.
- **Author list.** Each indexed author shows their current institution.
  This replaces the ORCID or UUID prefix now used to tell namesakes apart.
- **Lineage links.** Selecting a person who is in the current results
  filters to them. Otherwise it opens their profile and leaves the
  ranking alone.
- **Publications.** Keeps today's behaviour. A paper in the results
  selects that result. Others link to their DOI.
- **Partial profiles.** An empty section says what is missing and
  whether a run is queued. A profile with no facts still shows the
  ORCID link and the confirmed papers, as today.
- **Public preview.** Shows accepted facts with at least one public
  source. Corpus counts, pending facts and facts known only from an
  upload or an assisted copy stay private.

The browser calls the web server's new `profile` action. The server
calls `GET /v1/authors/{id}/profile`. The response uses one snapshot and
`Cache-Control: no-store`. The front end changes are in
[`website.js`](../../python/fridica_scholar/website.js), in `buildIndex`,
`focusResults` and `study`.

## API and clients

| Surface | Contract |
| --- | --- |
| `GET /v1/authors/{id}/profile` | **P7.0.** Metadata readers. Identifiers, positions, printed institutions and publication counts. Lineage summary and section states are added later. A read never starts collection. |
| `POST /v1/authors/{id}/positions`, `PUT /v1/positions/{id}` | **P7.0.** Curator. Record an accepted position, or accept or reject one with `expected_revision`. |
| `POST /v1/authors/{id}/identifiers` | **P7.0.** Curator. Attach an identifier in another scheme. |
| `GET /v1/authors/{id}/lineage` | **P7.4.** Curator or agent token. Mentors, trainees and siblings to `depth` 1 to 4, with status, evidence and source origins per link. Named people without a profile and probable mentors are listed apart. |
| `POST /v1/authors/{id}/mentors` | **P7.4.** Curator. Record with evidence who mentored the person in the path. The link is accepted. |
| `PUT /v1/mentorships/{id}` | **P7.4.** Curator. Accept or reject a link with `expected_revision`. |
| `PUT /v1/authors/{id}/profile-removal` | **P7.5.** Curator. `{"removed": true, "evidence": …}` deletes what was collected and refuses further collection. `false` lifts the marker. |
| `POST /v1/authors/{id}/profile-runs` | **P7.1.** Curator. Save a plan and budget. No external request. |
| `GET` and `POST /v1/profile-runs/{id}` | **P7.1.** Curator. Read progress, advance one step with `{"step": n}` or send `"cancel"`. |
| `GET /v1/profile-runs` | **P7.1.** Curator. Everyone with a profile in progress, their sections and waiting facts. |
| `GET /v1/authors/{id}/profile-evidence` | **P7.1.** Curator. Sources, current claims with quotes, and the facts each one supports or contradicts. |
| `POST /v1/authors/{id}/profile-facts` | **P7.1.** Curator. Accept listed corroborated facts in one decision. |
| `PUT /v1/identifiers/{scheme}/{value}` | **P7.1.** Curator. Accept or reject an identifier with `expected_revision`. Positions use `PUT /v1/positions/{id}`. |
| `PUT /v1/authors/{id}/profile-sections/{section}` | **P7.1.** Curator. Acknowledge an empty or blocked part with evidence. |
| `GET` and `POST /v1/authors/{id}/profile-sources` | **P7.2.** Curator or agent token. List a person's sources without text, or register a page, CV, thesis record, genealogy page, LinkedIn or Google Scholar address. Private accounts have no access. |
| `POST /v1/profile-sources/{id}/snapshots` | **P7.2.** Curator or agent token. Submit one text with proposed claims. The service runs the binding and quote checks. |
| `PUT /v1/profile-sources/{id}` | **P7.2.** Curator. Bind a source with its origin, reject it or mark it unreachable, with `expected_revision` and evidence. |
| `GET /v1/authors/{id}/known-works` | **P7.3.** Curator or agent token. The works bound sources list, each with its state, identifiers and sources, and the summary. |
| `POST /v1/authors/{id}/known-works/{work}/import` | **P7.3.** Curator. Find or create the paper by its identifiers and suggest the authorship. |
| `PUT /v1/authors/{id}/corpus-gaps/{paper}` | **P7.3.** Curator. Record with evidence that no text of a confirmed paper can be obtained, or take it back. |
| `GET /v1/content/authors/{id}/corpus` | **P7.3.** Content reader. Build pending entries and return the manifest within the reader's library. |
| `GET /v1/content/authors/{id}/corpus/passages` | **P7.3.** Content reader. Paged passages with `tiers`, `set`, `cursor` and `limit`. |
| `POST /v1/search/semantic` | **P7.3.** Content reader. `tiers` with one author in the filter restricts the search to that person's tiers. |

Python has `Library.profile()`, `add_position()`, `decide_position()`,
`add_identifier()`, `decide_identifier()`, `profile_evidence()`,
`accept_profile_facts()`, `acknowledge_section()` and the run methods
`start_profile_run()`, `profile_run()`, `advance_profile_run()`,
`cancel_profile_run()` and `profile_queue()`. Sources use
`profile_sources()`, `add_profile_source()`,
`submit_profile_snapshot()` and `decide_profile_source()`. Works use
`known_works()`, `import_known_work()` and `mark_unobtainable()`.
`SemanticLibrary` has `corpus()`, `corpus_passages()` and the `tiers`
option of `search()`. Lineage uses `lineage()`, `add_mentorship()` and
`decide_mentorship()`. The MCP server gains read-only `scholar_profile`
and `scholar_lineage`. A proposal tool for claims sits behind
`--allow-suggestions`, as [authorship proposals](../agent.md#propose-a-link)
do. Zotero gains a **Profile** view beside
[Trajectory](../../plugins/zotero/README.md#explore-a-trajectory).

## PostgreSQL changes

All names carry the `scholar_` prefix. Each phase ships one migration.
0014 to 0018 are applied by this release.

| Migration and table | Key and durable state |
| --- | --- |
| 0014 · `person_ids` | Author FK, scheme, value, `PRIMARY KEY (scheme, value)`, status, revision, evidence. |
| 0014 · `positions` | UUID, author and institution FKs, kind, title, department, group, start and end year with optional month, last seen date, status, revision, evidence. Unique per person, institution, kind, title and start year. `affiliation_records` also reads accepted, dated positions. |
| 0015 · `institution_details`, `institution_ids` | Aliases, country, kinds and the parent's ROR ID. Other identifier schemes, unique per scheme and value. |
| 0015 · `profile_sources` | UUID, author FK, kind, locator, origin, access mode, binding method and evidence, collection state, revision. Unique per author and locator. |
| 0015 · `profile_snapshots` | UUID, source FK, retrieved time, method, SHA-256, normalized text. Unique per source and digest, so an unchanged retrieval adds no copy. Row-level security, curator work only. |
| 0015 · `profile_claims`, `profile_support` | Claim UUID, snapshot FK, predicate, value, quote, location, extractor, origin, attribute labels and resolved institution. Unique per snapshot and digest. Support rows link a claim to a position or identifier as support or contradiction, and are rewritten by each comparison. |
| 0015 · `profile_runs`, `profile_tasks`, `profile_sections` | Run options, step count, request count and lease. One active run per person. One task per unit of work, unique by input digest. Last evaluated state, reason, basis and acknowledgement per person and section. |
| 0016 · `known_works` | UUID, source FK, the scheme and identifier that key the entry, DOI, arXiv ID, bibcode and OpenAlex ID as given, and the listed record. Unique per source, scheme and identifier. `profile_sources.works_at` is the time of the last complete list. No placeholder paper. |
| 0016 · `known_work_papers`, `author_tiers` (views) | A work of a bound source matched to papers by identifier. The tier of each confirmed authorship with a reviewed byline position. |
| 0016 · `corpus_entries` | Scope, author FK and parse UUID as key, paper FK, tier, tier evidence, blocks, words and a stale flag. The parse FK cascades on delete and a trigger marks entries stale when a parse stops being current. Row-level security by content scope. |
| 0016 · `corpus_gaps` | UUID, author and paper FKs, evidence. One mark per person and paper. |
| 0017 · `mentorships` | UUID, mentor and mentee FKs, kind, optional training position FK, status, revision, evidence. `CHECK (mentor <> mentee)`. Unique per mentee, mentor and kind, so a rejected link is not offered again. Claims gain the predicates `mentor` and `trainee`, and `profile_support` can point at a mentorship. |
| 0018 · `profile_removals` | Author FK as key, evidence, actor and time. While the row exists nothing is recorded or collected for the person. |

Reserve the new UUIDs in `scholar_entity_ids`. 0014 adds the kinds
`institution` and `position`. 0017 adds `mentorship`. Write a
`scholar_events` row in the same transaction as every decision.

Two existing features learn each new table in the phase that adds it. A
[merge](../p5/corrections.md) moves a person's identifiers, positions
and sources with their claims, and undo restores them. A source both
people hold stays where it is. Progress is recomputed for whoever still
has a profile. From 0016 listed works travel with their source and
unobtainable marks move like sources. Corpus entries are derived and
are rebuilt on the next read. From 0017 mentorships move with either
person. A link between the two profiles, or one the kept profile
already holds, must be rejected first and stays behind. A split moves
the positions, identifiers, sources and mentorships a curator selects
and leaves the rest with the original profile. A removed profile takes
part in no correction. The
[integrity check](../p5/integrity.md) compares identifiers and positions
across a sync, an upgrade and a restore. From 0015 it also digests
institution registry details, sources and claims. From 0016 it digests
known works and unobtainable marks. Corpus entries are derived and are
not compared. From 0017 it digests mentorships and checks that each is
registered, carries evidence when decided, links current profiles and
closes no loop of accepted links. From 0018 it digests removals and
checks that a removed profile holds nothing that was collected.

## Privacy and source policy

A profile describes a real person. These limits are part of the design.

- **Scope.** Record institutions, roles, degrees, advisors, trainees
  and publications. Never record a home address, birth date, family,
  nationality, health, photographs or personal social media. The claim
  schema has no field for them.
- **People.** Build profiles only for indexed authors and for mentors
  identified through them.
- **Sources.** Read only pages that are public without signing in.
  Follow each site's access rules and rate limits. Never automate a
  signed-in session.
- **Removal.** Deleting a profile removes its sources, snapshots,
  claims and facts and leaves a marker that stops the next run from
  rebuilding it. Confirmed authorships are P5 records and stay. See
  [removal as built](#use-the-profile-in-other-clients-and-remove-it).
- **Agent safety.** Page text is untrusted. The agent cannot choose the
  person, cannot write to Scholar and cannot pass a claim whose quote
  is absent from the snapshot.
- **Legal review.** Confirm the data protection basis for people in
  jurisdictions that require one before the public rollout in P9.

## Delivery order

| Phase | Work | Exit check |
| --- | --- | --- |
| P7.0 · Profile records · **done** | Identifiers, institutions with ROR, positions and the profile read. Left column shows the profile from existing data. | A person with only an ORCID and confirmed papers renders without error. `db.trajectory()` output is unchanged. |
| P7.1 · Registry sources and progress · **done** | ORCID, OpenAlex, ROR and Wikidata adapters. Runs, tasks, sections, comparison rules, review and the dashboard panel. | Interrupt and resume a run without a duplicate claim. Two origins agreeing give `corroborated`. A contradiction stays `conflicting`. |
| P7.2 · Traced sources · **done** | Agent collection for public pages and CVs. Assisted copies and uploads. Source binding and quote checks. | A namesake's home page stays unbound. A claim with an invented quote is rejected. A page containing instructions changes nothing. |
| P7.3 · Publications and corpus · **done** | Known works, coverage, corpus manifest, tiers, the list of missing texts and the content API. | A known work imports to one paper UUID. Replacing a parse refreshes its entries. A reader without a grant gets no passage and no count. |
| P7.4 · Lineage · **done** | Thesis and genealogy sources, mentorships, inference and the lineage read. | A thesis record yields an accepted advisor. Co-authorship alone stays `inferred`. An unidentified advisor gets no UUID. |
| P7.5 · Clients and rollout · **done** | Zotero view, MCP tools, corrections, integrity, backup and removal. | Two clients show the same facts after a restore. A merge and its undo preserve every profile row. A removed profile is not rebuilt. |

**Acceptance test.** Use two fictional researchers with the same name
and the same institution. Give one an ORCID record, a home page, a CV
and a thesis record that disagree by one year on the doctorate. Build
both profiles with an interruption in the middle. Each source binds to
the right person. The doctorate is corroborated within the tolerance.
A planted second degree stays conflicting. The advisor is accepted from
the thesis record and a co-author is shown as probable. The corpus
holds only the right person's lead-author prose. The left column shows
the same timeline in the browser, Python and MCP. Removing one profile
leaves the other intact.

## Relation to the earlier P7 plan

The earlier outline had three parts. This is where each one goes.

| Earlier part | Decision |
| --- | --- |
| P7.0 · Interpret changes. Foundations, branches and convergence from citations. | Move after this work as P7.6. A branch is easier to support once positions and lineage give it dated context. Its tables and rules are unchanged. |
| P7.1 · Inspect private evidence | Absorbed. The corpus uses the same content grants and parse checks. |
| P7.2 · Clients and rollout | Absorbed into P7.5. |

The [roadmap](../roadmap.md), the
[P6 delivery order](../p6/README.md#delivery-order) and the
[website plan](../p6/website.md#phase-7--research-profile) follow this
order.

## Decisions

Approved on 2026-12-30.

1. **Earlier P7 outline.** Interpretation moves to P7.6.
2. **Google Scholar and LinkedIn.** Assisted copies only.
3. **Automatic status.** Corroborated facts are displayed with a mark
   and accepted in bulk by a curator.
4. **Snapshot text.** Normalized text is kept in a curator-only table
   so a quote can be rechecked.
5. **Purpose of the corpus.** Reading, search and style analysis.
   Generating text in a person's voice would need its own review and is
   out of scope.
6. **Pilot cohort.** Start with the people who have the most indexed
   papers.
