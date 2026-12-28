"""Collect DOI evidence for curator review, without sending private library metadata."""

import hashlib
import json
import os
import re
import tempfile
import time
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import quote, urlencode

_HOST = {
    "openalex": "api.openalex.org",
    "crossref": "api.crossref.org",
    "ads": "api.adsabs.harvard.edu",
}
_FIELDS = {
    "openalex": (
        "id,doi,title,authorships,publication_year,primary_location,referenced_works,"
        "is_authors_truncated,is_retracted,topics,type"
    ),
    "crossref": (
        "DOI,title,subtitle,author,container-title,ISSN,issn-type,reference,publisher,"
        "issued,published,published-print,published-online,type,update-to,updated-by,relation"
    ),
    "ads": "bibcode,doi,title,author,year,reference,orcid_pub,orcid_user,orcid_other,issn,pub",
}
_MAX_BYTES = 24 * 1024 * 1024


def _doi(raw):
    if not isinstance(raw, str):
        return None
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", raw.strip().lower())
    if len(value.encode()) > 2048 or not re.fullmatch(
        r"10\.[0-9]{4,9}/[^\s\x00-\x1f\x7f-\x9f]+", value
    ):
        return None
    if value.startswith("10.48550/arxiv."):
        # As in PostgreSQL ingest, a revision does not create a new arXiv article.
        match = re.fullmatch(
            r"(10\.48550/arxiv\.(?:[0-9]{4}\.[0-9]{4,5}|[a-z.-]+/[0-9]{7}))(?:v[0-9]+)?",
            value,
        )
        return match[1] if match else None
    return value


def _identifiers(source, work):
    if not isinstance(work, dict):
        return set()
    if source == "ads":
        values = work.get("doi")
        return {_doi(raw) for raw in values} if isinstance(values, list) else set()
    return {_doi(work.get("DOI" if source == "crossref" else "doi"))}


def _batches(dois):
    # Keep reserved filter operators out of the providers' query languages.
    group = []
    for doi in dois:
        if not re.fullmatch(r"[a-z0-9./_();:-]+", doi) or len(doi) > 100:
            yield [doi]
        else:
            group.append(doi)
            if len(group) == 40:
                yield group
                group = []
    if group:
        yield group


def _request(source, batch, secret):
    headers = {"Accept": "application/json", "User-Agent": "Fridica-Scholar/1"}
    if source == "ads":
        headers["Authorization"] = "Bearer " + secret
        query = " OR ".join(f'doi:"{doi}"' for doi in batch)
        path = "/v1/search/query?" + urlencode(
            {"q": query, "fl": _FIELDS[source], "rows": 100}
        )
    else:
        params = {}
        path = "/works"
        if len(batch) == 1:
            if source == "openalex":
                path += "/https://doi.org"
            path += "/" + quote(batch[0], safe="/")
        else:
            params["select"] = _FIELDS[source]
            if source == "openalex":
                params.update(filter="doi:" + "|".join(batch), per_page=100)
            else:
                params.update(filter=",".join("doi:" + doi for doi in batch), rows=100)
        if source == "openalex" and secret:
            params["api_key"] = secret
        if params:
            path += "?" + urlencode(params)
    # Direct HTTPS. Never follow redirects or return provider error bodies or key-bearing URLs.
    conn = HTTPSConnection(_HOST[source], timeout=20)
    try:
        conn.request("GET", path, headers=headers)
        res = conn.getresponse()
        if res.status != 200:
            return [], f"http_{res.status}"
        body = res.read(_MAX_BYTES + 1)
        if len(body) > _MAX_BYTES:
            return [], "oversize"
        data = json.loads(body)
        serialized = json.dumps(data, ensure_ascii=False, allow_nan=False)
        if secret and (secret in serialized or quote(secret, safe="") in serialized):
            return [], "credential_echo"
        if source == "ads":
            rows = data["response"]["docs"]
        elif source == "crossref":
            rows = [data["message"]] if len(batch) == 1 else data["message"]["items"]
        else:
            rows = [data] if len(batch) == 1 else data["results"]
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            return [], "bad_response"
        return rows, None
    except (HTTPException, OSError):
        return [], "unavailable"
    except (KeyError, ValueError, TypeError, RecursionError):
        return [], "bad_response"
    finally:
        conn.close()


def _save(path, work):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(json.dumps(work, allow_nan=False).encode())
            tmp.flush()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _collect(source, result, folder, offline, refresh, secret, ads_all):
    pending = {}
    for doi, entry in result.items():
        if source == "ads" and not ads_all and (entry["crossref"] or entry["openalex"]):
            continue
        digest = hashlib.sha256(doi.encode()).hexdigest()
        path = folder / f"{source}-{digest}.json"
        if not refresh:
            try:
                if path.stat().st_size <= _MAX_BYTES:
                    work = json.loads(path.read_bytes())
                    if doi in _identifiers(source, work):
                        entry[source] = work
                        continue
            except (FileNotFoundError, ValueError, RecursionError):
                pass
        if offline:
            entry["errors"][source] = "cache_miss"
        elif source == "ads" and not secret:
            entry["errors"][source] = "no_token"
        elif source == "ads" and not re.fullmatch(r"[a-z0-9./_();:<>@-]+", doi):
            entry["errors"][source] = "unsupported_identifier"
        else:
            pending[doi] = path

    # Crossref's public list pool permits one request per second and one in flight.
    next_start = 0
    blocked = None
    consecutive_failures = 0
    for batch in _batches(pending):
        if blocked:
            for doi in batch:
                result[doi]["errors"][source] = blocked
            continue
        delay = next_start - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        interval = 1.1 if source == "crossref" and len(batch) > 1 else 0.25
        next_start = time.monotonic() + interval
        rows, error = _request(source, batch, secret)
        if error in ("http_401", "http_403", "http_429", "credential_echo"):
            blocked = error
        if error == "unavailable" or (error and error.startswith("http_5")):
            consecutive_failures += 1
            if consecutive_failures >= 3:
                blocked = "unavailable"
        else:
            consecutive_failures = 0
        matches = {doi: [] for doi in batch}
        for work in rows:
            for doi in _identifiers(source, work) & matches.keys():
                matches[doi].append(work)
        for doi, records in matches.items():
            if len(records) == 1:
                _save(pending[doi], records[0])
                result[doi][source] = records[0]
            else:
                # A later offline run must not revive withdrawn or ambiguous
                # evidence. An outage tells us nothing about the prior record.
                if refresh and error in (None, "http_404", "http_410"):
                    pending[doi].unlink(missing_ok=True)
                result[doi]["errors"][source] = error or (
                    "ambiguous" if records else "no_match"
                )


def fetch_sources(dois, cache_dir, *, offline=False, refresh=False, ads_all=False):
    """Return {normalized_doi: {openalex, crossref, ads, errors}}.

    Pass bare DOIs or doi.org links. Only exact provider DOI matches are cached.
    A rerun retries missing records. Use refresh for an intentional new snapshot
    or offline to read the existing cache without any external requests.
    SCHOLAR_OPENALEX_API_KEY is optional. ADS_TOKEN enables an ADS fallback
    when both public sources lack the work. Use ads_all=True for an independent
    comparison of byline positions and references across the whole selection.
    """
    if offline and refresh:
        raise ValueError("Choose either offline or refresh")
    if isinstance(dois, str):
        raise TypeError("Expected a collection of DOIs")
    result = {}
    for raw in dois:
        doi = _doi(raw)
        if doi is None:
            raise ValueError("Invalid DOI")
        result[doi] = {"openalex": None, "crossref": None, "ads": None, "errors": {}}
    folder = Path(cache_dir)
    if not offline:
        folder.mkdir(exist_ok=True, parents=True, mode=0o700)
    for source, env in (
        ("openalex", "SCHOLAR_OPENALEX_API_KEY"),
        ("crossref", ""),
        ("ads", "ADS_TOKEN"),
    ):
        secret = os.getenv(env, "") if env and not offline else ""
        if not all("!" <= char <= "~" for char in secret):
            raise ValueError(f"Invalid {env}")
        _collect(source, result, folder, offline, refresh, secret, ads_all)
    return result
