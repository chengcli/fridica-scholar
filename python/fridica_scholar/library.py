"""Synchronous client for the optional Scholar library service."""

import json
import os
from collections.abc import Iterable, Mapping
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID


class LibraryError(RuntimeError):
    """An HTTP error from Scholar. On 409, refresh the record before editing."""

    def __init__(
        self, status: int, message: str, membership_revision: int | None = None
    ):
        super().__init__(f"Scholar HTTP {status}: {message}")
        self.status = status
        self.membership_revision = membership_revision


class Library:
    """Use SCHOLAR_URL and SCHOLAR_LIBRARY_TOKEN for the account's private library.

    For an agent, pass its restricted token explicitly. HTTP is allowed only on
    loopback. Requests use direct connections and never follow redirects.
    """

    def __init__(
        self, url: str | None = None, token: str | None = None, *, timeout: float = 30
    ):
        addr = urlsplit(url or os.getenv("SCHOLAR_URL", "http://127.0.0.1:8710"))
        local = addr.hostname in ("localhost", "127.0.0.1", "::1")
        if (
            not addr.hostname
            or addr.username is not None
            or addr.query
            or addr.fragment
            or not (addr.scheme == "https" or (local and addr.scheme == "http"))
        ):
            raise ValueError(
                "Use HTTPS or loopback HTTP without credentials, query or fragment"
            )
        if token is None:
            token = os.getenv("SCHOLAR_LIBRARY_TOKEN", os.getenv("SCHOLAR_TOKEN", ""))
        self._token = token
        if not self._token or not all("!" <= ch <= "~" for ch in self._token):
            raise ValueError(
                "Provide a Scholar token or set SCHOLAR_LIBRARY_TOKEN or SCHOLAR_TOKEN"
            )
        self._connection = HTTPSConnection if addr.scheme == "https" else HTTPConnection
        self._host, self._port = addr.hostname, addr.port
        self._prefix = addr.path.rstrip("/") + "/v1/"
        self._timeout = timeout

    def _request(self, method: str, path: str, data: Any = None) -> Any:
        # The server-side DOI agent can take two minutes plus registry verification.
        timeout = (
            max(150, self._timeout) if path == "papers/resolve-doi" else self._timeout
        )
        if path.startswith(("discovery-runs/", "profile-runs/")):
            timeout = max(timeout, 50)
        conn = self._connection(self._host, self._port, timeout=timeout)
        try:
            conn.request(
                method,
                self._prefix + path,
                body=None if data is None else json.dumps(data, allow_nan=False),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + self._token,
                },
            )
            response = conn.getresponse()
            if response.status != 200:
                message = response.reason
                revision = None
                if response.getheader("Content-Type", "").startswith(
                    "application/json"
                ):
                    try:
                        payload = json.loads(response.read(16384))
                        if isinstance(payload, dict):
                            message = payload.get("error", message)
                            revision = payload.get("membership_revision")
                    except ValueError:
                        pass
                raise LibraryError(response.status, message, revision)
            return json.load(response)
        finally:
            conn.close()

    def health(self) -> dict:
        return self._request("GET", "health")

    def me(self) -> dict:
        """Return the authenticated account and its private library."""
        return self._request("GET", "library/me")

    def catalogue(
        self,
        *,
        text: str | None = None,
        issn: str | None = None,
        orcid: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """Browse verified editions across all libraries without exposing user memberships."""
        return self._request(
            "POST",
            "catalogue/query",
            {
                "text": text,
                "issn": issn,
                "orcid": orcid,
                "limit": limit,
                "offset": offset,
            },
        )

    def catalogue_article(self, doi: str) -> dict:
        """Look up the verified shared record without saving a copy."""
        return self._request("POST", "catalogue/lookup", {"doi": doi})

    def curate_article(self, record: Mapping[str, Any]) -> dict:
        """Publish verified bibliographic facts with a catalogue curator credential."""
        return self._request("POST", "catalogue/articles", dict(record))

    def inventory(self) -> dict:
        """Count saved metadata, confirmed publications and citations across the library."""
        return self._request("GET", "inventory")

    def authors(self) -> list[dict]:
        return self._request("GET", "authors")

    def create_author(
        self,
        name: str,
        *,
        id: str | None = None,
        orcid: str | None = None,
        openalex_id: str | None = None,
        aliases: Iterable[str] = (),
    ) -> dict:
        """Supply a stable UUID or ORCID for retryable creation. Names may repeat."""
        return self._request(
            "POST",
            "authors",
            {
                "id": id,
                "name": name,
                "orcid": orcid,
                "openalex_id": openalex_id,
                "aliases": list(aliases),
            },
        )

    def update_author(self, author: Mapping[str, Any]) -> dict:
        """Replace a fetched profile's name, ORCID and aliases. Set orcid to None to clear it."""
        return self._request(
            "PUT",
            f"authors/{UUID(author['id'])}",
            {
                "expected_revision": author["revision"],
                "name": author["name"],
                "aliases": author["aliases"],
                "orcid": author["orcid"],
                **(
                    {"openalex_id": author["openalex_id"]}
                    if "openalex_id" in author
                    else {}
                ),
            },
        )

    def author_identity(self, author_id: str) -> dict:
        """Resolve a profile UUID and inspect any redirect as a curator."""
        return self._request("GET", f"authors/{UUID(author_id)}/identity")

    def preview_correction(self, request: Mapping[str, Any]) -> dict:
        """Preview a curator's merge, split or undo without changing the library."""
        return self._request("POST", "identity-corrections/preview", dict(request))

    def apply_correction(self, preview: Mapping[str, Any], *, evidence: str) -> dict:
        """Apply a reviewed preview. On HTTP 409, fetch and review a fresh preview."""
        return self._request(
            "POST",
            "identity-corrections",
            {
                "request": preview["request"],
                "token": preview["token"],
                "evidence": evidence,
            },
        )

    def correction(self, correction_id: str) -> dict:
        """Read the curator audit record of an identity correction by UUID."""
        return self._request("GET", f"identity-corrections/{UUID(correction_id)}")

    def import_paper(self, paper: Mapping[str, Any], *, restore: bool = False) -> dict:
        """Save bibliographic fields from a search hit or an external library item.

        Use restore=True to explicitly re-add a removed entry. Author strings
        from a search never create or confirm author profiles.
        """
        fields = (
            "title",
            "year",
            "doi",
            "arxiv_id",
            "bibcode",
            "journal",
            "issns",
            "external",
            "openalex_id",
            "contributors",
            "topics",
        )
        payload = {k: paper[k] for k in fields if k in paper}
        if restore:
            payload["restore"] = True
        # Discovery results carry a list of byline strings. Never treat a
        # Scholar paper's existing reviewed link objects as a raw byline.
        if "contributors" not in paper and isinstance(paper.get("authors"), list):
            payload["contributors"] = [
                {"name": name}
                for name in paper["authors"]
                if isinstance(name, str) and name.strip()
            ]
        return self._request("POST", "papers", payload)

    def import_ris(
        self,
        path: str | Path,
        *,
        stream: str,
        version: int = 1,
        lookup_doi: bool = True,
    ) -> list[dict]:
        """Save an RIS export to this account. Reuse the stream name on each sync.

        Increase version when updating existing source records. Each row is
        committed independently. Replaying an export after interruption is safe.
        Set lookup_doi=False to disable the server's external citation lookup.
        """
        from .ris import records

        papers = records(Path(path), stream, version)
        self.me()  # Require an account before sending personal reference data.
        saved = []
        for paper in papers:
            if (
                lookup_doi
                and "doi" not in paper
                and paper.get("year")
                and paper.get("contributors")
            ):
                citation = {k: v for k, v in paper.items() if k != "issns"}
                citation["external"] = {
                    k: v for k, v in paper["external"].items() if k != "tags"
                }
                try:
                    match = self._request("POST", "papers/resolve-doi", citation)
                except LibraryError as exc:
                    if exc.status != 502:
                        raise
                    # Provider unavailable. Preserve the unresolved citation.
                else:
                    if match.get("doi"):
                        paper["doi"] = match["doi"]
            saved.append(self.import_paper(paper))
        return saved

    def update_paper(
        self,
        id: str,
        *,
        expected_revision: int,
        notes: str | None = None,
        tags: Iterable[str] | None = None,
        collections: Iterable[str] | None = None,
    ) -> dict:
        """Update private fields only. Pass an empty string or list to clear a field."""
        edits: dict[str, Any] = {"expected_revision": expected_revision}
        if notes is not None:
            edits["notes"] = notes
        for key, values in (("tags", tags), ("collections", collections)):
            if values is not None:
                if isinstance(values, str):
                    raise ValueError(f"Provide {key} as a list")
                edits[key] = list(values)
        return self._request("PATCH", f"papers/{UUID(id)}", edits)

    def detach_source(self, source_id: str) -> dict:
        """Stop syncing one source without removing the saved article."""
        return self._request("DELETE", f"library/sources/{UUID(source_id)}")

    def remove_paper(self, id: str) -> dict:
        """Remove a private library entry using its entry UUID."""
        return self._request("DELETE", f"papers/{UUID(id)}")

    def start_scan(self, author_id: str, **options: Any) -> dict:
        """Save a bounded discovery plan without contacting any provider."""
        return self._request("POST", f"authors/{UUID(author_id)}/scans", options)

    def scan(self, run_id: str) -> dict:
        """Recheck saved references against the current catalogue."""
        return self._request("GET", f"discovery-runs/{UUID(run_id)}")

    def advance_scan(self, run_id: str, step: int) -> dict:
        """Fetch at most one page. Reuse the expected step on a lost response."""
        return self._request("POST", f"discovery-runs/{UUID(run_id)}", {"step": step})

    def cancel_scan(self, run_id: str) -> dict:
        """Cancel pending discovery and retain the pages already saved."""
        return self._request("POST", f"discovery-runs/{UUID(run_id)}", "cancel")

    def discover(
        self, author_id: str, *, provider: str = "local", limit: int = 50
    ) -> dict:
        """Refresh local proposals or explicitly look up recent OpenAlex works."""
        return self._request(
            "POST",
            f"authors/{UUID(author_id)}/discover",
            {"provider": provider, "limit": limit},
        )

    def suggestions(self, author_id: str) -> list[dict]:
        """Return the pending authorships with evidence and revision numbers."""
        return self._request("GET", f"authors/{UUID(author_id)}/suggestions")

    def trajectory(self, author_id: str) -> dict:
        """List confirmed papers, topic history, collaborators and dated affiliations."""
        return self._request("GET", f"authors/{UUID(author_id)}/trajectory")

    def evolution(
        self,
        author_id: str,
        *,
        year_from: int | None = None,
        year_to: int | None = None,
        topic: str | None = None,
        seed_ids: Iterable[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        citation_limit: int | None = None,
        citation_offset: int | None = None,
    ) -> dict:
        """Read confirmed papers, topic sources and adjacent citations without discovery.

        Choose a topic or seed paper UUIDs, optionally restricted by publication years.
        Page papers and citations independently using next_offset and next_citation_offset.
        """
        filters = {
            "year_from": year_from,
            "year_to": year_to,
            "topic": topic,
            "limit": limit,
            "offset": offset,
            "citation_limit": citation_limit,
            "citation_offset": citation_offset,
        }
        if seed_ids is not None:
            if topic is not None:
                raise ValueError("Choose either topic or seed_ids")
            seeds = ",".join(str(UUID(seed)) for seed in seed_ids)
            if not seeds:
                raise ValueError("Provide at least one seed paper UUID")
            filters["seed_ids"] = seeds
        query = urlencode({k: v for k, v in filters.items() if v is not None})
        path = f"authors/{UUID(author_id)}/evolution"
        return self._request("GET", f"{path}?{query}" if query else path)

    def paper(self, id: str) -> dict:
        return self._request("GET", f"papers/{UUID(id)}")

    def papers(self, **filters: Any) -> list[dict]:
        """Query confirmed authorships and metadata. The default page size is 100."""
        return self._request("POST", "papers/query", filters)

    def bylines(self, paper_id: str) -> list[dict]:
        """List each source's byline entries, one-based positions and reviewed profile links."""
        return self._request("GET", f"papers/{UUID(paper_id)}/bylines")

    def byline_candidates(self, entry_id: str) -> dict:
        """Compare saved profiles for one byline entry without changing any links.

        The "review" outcome calls for curator verification. Only "linked"
        means an assignment is already on record.
        """
        return self._request("GET", f"bylines/{UUID(entry_id)}/candidates")

    def link_byline(
        self,
        entry_id: str,
        author_id: str | None,
        *,
        expected_revision: int,
        evidence: str,
    ) -> dict:
        """Link an entry to a confirmed author or pass None to clear the entry's link."""
        return self._request(
            "PUT",
            f"bylines/{UUID(entry_id)}",
            {
                "author_id": str(UUID(author_id)) if author_id is not None else None,
                "expected_revision": expected_revision,
                "evidence": evidence,
            },
        )

    def set_authorship(
        self,
        paper_id: str,
        author_id: str,
        status: str,
        *,
        expected_revision: int,
        evidence: str | None = None,
    ) -> dict:
        """Use revision zero for a new link. Suggestions require evidence."""
        return self._request(
            "PUT",
            f"papers/{UUID(paper_id)}/authors/{UUID(author_id)}",
            {
                "status": status,
                "expected_revision": expected_revision,
                "evidence": evidence,
            },
        )

    def events(self, id: str) -> list[dict]:
        return self._request("GET", f"events/{UUID(id)}")

    def citations(self, paper_id: str) -> list[dict]:
        """Return local outgoing and incoming citation records."""
        return self._request("GET", f"papers/{UUID(paper_id)}/citations")

    def add_citation(self, citing: str, cited: str, *, evidence: str) -> dict:
        return self._request(
            "POST",
            f"papers/{UUID(citing)}/citations",
            {
                "cited": cited,
                "evidence": evidence,
            },
        )

    def affiliations(self, author_id: str) -> list[dict]:
        return self._request("GET", f"authors/{UUID(author_id)}/affiliations")

    def add_affiliation(
        self,
        author_id: str,
        institution: str,
        *,
        start_year: int,
        evidence: str,
        end_year: int | None = None,
        ror: str | None = None,
        department: str | None = None,
        research_group: str | None = None,
    ) -> dict:
        return self._request(
            "POST",
            f"authors/{UUID(author_id)}/affiliations",
            {
                "institution": institution,
                "start_year": start_year,
                "end_year": end_year,
                "ror": ror,
                "department": department,
                "research_group": research_group,
                "evidence": evidence,
            },
        )

    def profile(self, author_id: str) -> dict:
        """Read one person's identifiers, dated career and publication counts.

        A private library sees accepted facts for authors of its own articles.
        Institutions printed on papers are listed separately from positions.
        """
        return self._request("GET", f"authors/{UUID(author_id)}/profile")

    def add_position(
        self,
        author_id: str,
        institution: str,
        kind: str,
        *,
        evidence: str,
        ror: str | None = None,
        title: str | None = None,
        department: str | None = None,
        research_group: str | None = None,
        start_year: int | None = None,
        start_month: int | None = None,
        end_year: int | None = None,
        end_month: int | None = None,
        current_as_of: str | None = None,
    ) -> dict:
        """Record a verified position as curator. Repeating the same details is safe.

        Use current_as_of (YYYY-MM-DD) for an ongoing role instead of an end year.
        """
        return self._request(
            "POST",
            f"authors/{UUID(author_id)}/positions",
            {
                "institution": institution,
                "ror": ror,
                "kind": kind,
                "title": title,
                "department": department,
                "research_group": research_group,
                "start_year": start_year,
                "start_month": start_month,
                "end_year": end_year,
                "end_month": end_month,
                "current_as_of": current_as_of,
                "evidence": evidence,
            },
        )

    def decide_position(
        self, position_id: str, status: str, *, expected_revision: int, evidence: str
    ) -> dict:
        """Accept or reject a position at the revision you reviewed."""
        return self._request(
            "PUT",
            f"positions/{UUID(position_id)}",
            {
                "status": status,
                "expected_revision": expected_revision,
                "evidence": evidence,
            },
        )

    def lineage(self, author_id: str, *, depth: int | None = None) -> dict:
        """Read who trained a person and whom they trained, up to four generations.

        ``named`` lists people a source names who match no profile. ``probable``
        lists co-authors who may have supervised. Neither is a recorded fact.
        """
        query = "" if depth is None else f"?depth={int(depth)}"
        return self._request("GET", f"authors/{UUID(author_id)}/lineage{query}")

    def add_mentorship(
        self,
        mentee_id: str,
        mentor_id: str,
        kind: str,
        *,
        evidence: str,
        position_id: str | None = None,
    ) -> dict:
        """Record with evidence who mentored a person, as curator.

        ``kind`` is doctoral_advisor, doctoral_coadvisor, masters_advisor,
        undergraduate_advisor or postdoctoral_mentor.
        """
        body = {"mentor": str(UUID(mentor_id)), "kind": kind, "evidence": evidence}
        if position_id is not None:
            body["position_id"] = str(UUID(position_id))
        return self._request("POST", f"authors/{UUID(mentee_id)}/mentors", body)

    def decide_mentorship(
        self, mentorship_id: str, status: str, *, expected_revision: int, evidence: str
    ) -> dict:
        """Accept or reject a mentorship at the revision you reviewed."""
        return self._request(
            "PUT",
            f"mentorships/{UUID(mentorship_id)}",
            {
                "status": status,
                "expected_revision": expected_revision,
                "evidence": evidence,
            },
        )

    def add_identifier(
        self, author_id: str, scheme: str, value: str, *, evidence: str
    ) -> dict:
        """Attach a verified identifier other than ORCID or OpenAlex to a person."""
        return self._request(
            "POST",
            f"authors/{UUID(author_id)}/identifiers",
            {"scheme": scheme, "value": value, "evidence": evidence},
        )

    def decide_identifier(
        self,
        scheme: str,
        value: str,
        status: str,
        *,
        expected_revision: int,
        evidence: str,
    ) -> dict:
        """Accept or reject an identifier at the revision you reviewed."""
        return self._request(
            "PUT",
            f"identifiers/{quote(scheme, safe='')}/{quote(value, safe='')}",
            {
                "status": status,
                "expected_revision": expected_revision,
                "evidence": evidence,
            },
        )

    def profile_evidence(self, author_id: str) -> dict:
        """Read the sources, quotes and comparisons behind each fact as curator."""
        return self._request("GET", f"authors/{UUID(author_id)}/profile-evidence")

    def accept_profile_facts(
        self,
        author_id: str,
        *,
        evidence: str,
        positions: list[dict] | None = None,
        identifiers: list[dict] | None = None,
    ) -> dict:
        """Accept corroborated facts of one person in a single decision.

        Pass each position as {"id", "expected_revision"} and each identifier as
        {"scheme", "value", "expected_revision"}. Nothing changes if any fact
        moved on or is not corroborated.
        """
        return self._request(
            "POST",
            f"authors/{UUID(author_id)}/profile-facts",
            {
                "positions": positions or [],
                "identifiers": identifiers or [],
                "evidence": evidence,
            },
        )

    def acknowledge_section(
        self, author_id: str, section: str, *, evidence: str
    ) -> dict:
        """Record that nothing more was found for an empty or blocked part."""
        return self._request(
            "PUT",
            f"authors/{UUID(author_id)}/profile-sections/{quote(section, safe='')}",
            {"evidence": evidence},
        )

    def remove_profile(self, author_id: str, *, evidence: str) -> dict:
        """Delete what was collected about a person's career, as curator.

        Sources with their texts, positions, identifiers, mentorships and
        progress are deleted for good. Nothing can be recorded for the person
        until ``restore_profile``. Confirmed papers and the ORCID iD stay.
        """
        return self._request(
            "PUT",
            f"authors/{UUID(author_id)}/profile-removal",
            {"removed": True, "evidence": evidence},
        )

    def restore_profile(self, author_id: str, *, evidence: str) -> dict:
        """Allow a removed profile to be built again. Nothing comes back."""
        return self._request(
            "PUT",
            f"authors/{UUID(author_id)}/profile-removal",
            {"removed": False, "evidence": evidence},
        )

    def profile_sources(self, author_id: str) -> list[dict]:
        """List a person's sources and what each still needs. No text or evidence."""
        return self._request("GET", f"authors/{UUID(author_id)}/profile-sources")

    def add_profile_source(self, author_id: str, kind: str, locator: str) -> dict:
        """Register a page, CV, LinkedIn or Google Scholar profile for a person.

        The source supports nothing until a text from it is bound to the person.
        """
        return self._request(
            "POST",
            f"authors/{UUID(author_id)}/profile-sources",
            {"kind": kind, "locator": locator},
        )

    def submit_profile_snapshot(
        self,
        source_id: str,
        *,
        text: str,
        claims: list[dict],
        method: str,
        extractor: str,
    ) -> dict:
        """Submit one reading of a source with the claims extracted from it.

        Scholar discards a claim whose quote is not in the text.
        """
        return self._request(
            "POST",
            f"profile-sources/{UUID(source_id)}/snapshots",
            {"method": method, "text": text, "extractor": extractor, "claims": claims},
        )

    def decide_profile_source(
        self,
        source_id: str,
        decision: str,
        *,
        expected_revision: int,
        evidence: str,
        origin: str | None = None,
    ) -> dict:
        """Bind a source to its person, reject it, or mark it unreachable as curator."""
        body = {
            "decision": decision,
            "expected_revision": expected_revision,
            "evidence": evidence,
        }
        if origin:
            body["origin"] = origin
        return self._request("PUT", f"profile-sources/{UUID(source_id)}", body)

    def known_works(self, author_id: str) -> dict:
        """List the works bound sources name for a person.

        Each work is confirmed, rejected, in review or missing from the library.
        """
        return self._request("GET", f"authors/{UUID(author_id)}/known-works")

    def import_known_work(self, author_id: str, work_id: str) -> dict:
        """Import a listed work the library does not have, as curator.

        The authorship is only suggested. Confirm it with ``set_authorship``.
        """
        return self._request(
            "POST", f"authors/{UUID(author_id)}/known-works/{UUID(work_id)}/import"
        )

    def mark_unobtainable(
        self, author_id: str, paper_id: str, *, evidence: str, unobtainable: bool = True
    ) -> dict:
        """Record that nobody can obtain a text of a confirmed paper, as curator."""
        return self._request(
            "PUT",
            f"authors/{UUID(author_id)}/corpus-gaps/{UUID(paper_id)}",
            {"unobtainable": unobtainable, "evidence": evidence},
        )

    def start_profile_run(self, author_id: str, **options: Any) -> dict:
        """Save a plan to collect registry records. No provider is contacted yet.

        Options are sources (orcid, openalex, wikidata), requests and institutions.
        """
        return self._request("POST", f"authors/{UUID(author_id)}/profile-runs", options)

    def profile_run(self, run_id: str) -> dict:
        """Read a run's state, tasks and request count."""
        return self._request("GET", f"profile-runs/{UUID(run_id)}")

    def advance_profile_run(self, run_id: str, step: int) -> dict:
        """Run one task. Reuse the expected step on a lost response."""
        return self._request("POST", f"profile-runs/{UUID(run_id)}", {"step": step})

    def cancel_profile_run(self, run_id: str) -> dict:
        """Stop a run and keep what it already collected."""
        return self._request("POST", f"profile-runs/{UUID(run_id)}", "cancel")

    def profile_queue(self) -> list[dict]:
        """List people whose profiles are in progress, with sections and waiting facts."""
        return self._request("GET", "profile-runs")
