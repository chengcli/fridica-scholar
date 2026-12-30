-- P7.3: the works a source lists for a person, and the person's writing corpus.

-- When a source last gave its whole list of the person's works.
ALTER TABLE scholar_profile_sources ADD COLUMN works_at timestamptz;

-- One entry of one source's publication list. It is matched to a paper by
-- identifier each time it is read. It never creates a paper.
CREATE TABLE scholar_known_works (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_id uuid NOT NULL REFERENCES scholar_profile_sources ON DELETE CASCADE,
    -- The identifier the entry is filed under. An entry without a DOI, arXiv
    -- ID, bibcode or OpenAlex ID is never saved. A title alone matches nothing.
    scheme text NOT NULL CHECK (scheme IN ('doi','arxiv','bibcode','openalex')),
    identifier text NOT NULL CHECK (btrim(identifier) <> '' AND octet_length(identifier) <= 2048),
    doi text,
    arxiv text,
    bibcode text,
    openalex text,
    -- Title, year, venue, type and an open-access address, as the source gave them.
    record jsonb NOT NULL CHECK (jsonb_typeof(record) = 'object'),
    seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, scheme, identifier),
    CHECK (CASE scheme WHEN 'doi' THEN doi WHEN 'arxiv' THEN arxiv
                       WHEN 'bibcode' THEN bibcode ELSE openalex END = identifier)
);
CREATE INDEX scholar_known_works_doi ON scholar_known_works (doi) WHERE doi IS NOT NULL;

-- The paper each entry of a bound source names. DOI first, then arXiv,
-- bibcode and OpenAlex. A source that is not bound to the person lists nothing.
CREATE VIEW scholar_known_work_papers AS
SELECT w.id AS work_id, s.author_id, (
    SELECT i.paper_id FROM scholar_paper_ids i
    WHERE (i.scheme = 'doi' AND i.value = w.doi) OR (i.scheme = 'arxiv' AND i.value = w.arxiv)
       OR (i.scheme = 'bibcode' AND i.value = w.bibcode)
       OR (i.scheme = 'openalex' AND i.value = w.openalex)
    ORDER BY array_position(ARRAY['doi','arxiv','bibcode','openalex'], i.scheme)
    LIMIT 1) AS paper_id
FROM scholar_known_works w JOIN scholar_profile_sources s ON s.id = w.source_id
WHERE s.binding NOT IN ('unbound','rejected');

-- The byline position a curator linked to a person on a confirmed paper, and
-- the attribution tier it gives. Sole, lead, senior or contributing author.
-- A confirmed paper without a linked position has no row and waits for review.
CREATE VIEW scholar_author_tiers AS
SELECT a.author_id, a.paper_id, e.source, e.position, n.authors,
       CASE WHEN n.authors = 1 THEN 'A'
            WHEN e.position = 1 THEN 'B'
            WHEN e.position = n.authors AND n.authors >= 3 THEN 'C'
            ELSE 'D' END AS tier
FROM scholar_authorships a
JOIN LATERAL (
    -- One reviewed position per paper. Prefer the longest byline, then the name.
    SELECT b.source, b.position,
           (SELECT count(*) FROM scholar_byline_entries o
            WHERE o.paper_id = b.paper_id AND o.source = b.source AND o.retired_at IS NULL) AS authors
    FROM scholar_byline_entries b
    WHERE b.paper_id = a.paper_id AND b.author_id = a.author_id AND b.retired_at IS NULL
    ORDER BY authors DESC, b.source LIMIT 1
) e ON true
CROSS JOIN LATERAL (SELECT e.authors::integer AS authors) n
WHERE a.status = 'confirmed';

-- A curator's record that nobody can obtain a text of this paper. It stops
-- counting as missing from the person's corpus.
CREATE TABLE scholar_corpus_gaps (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    author_id uuid NOT NULL REFERENCES scholar_authors,
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    evidence text NOT NULL CHECK (btrim(evidence) <> ''),
    decided_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (author_id, paper_id)
);

-- One parsed copy of one of the person's confirmed papers, inside one content
-- scope. It pins the parse and the tier and copies no text. The counts are
-- private article content, so the row follows the content scope.
CREATE TABLE scholar_corpus_entries (
    scope text NOT NULL CHECK (scope <> 'catalogue'),
    author_id uuid NOT NULL REFERENCES scholar_authors,
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    parse_id uuid NOT NULL,
    tier text NOT NULL CHECK (tier IN ('A','B','C','D')),
    tier_evidence jsonb NOT NULL CHECK (jsonb_typeof(tier_evidence) = 'object'),
    blocks integer NOT NULL CHECK (blocks >= 0),
    words integer NOT NULL CHECK (words >= 0),
    stale boolean NOT NULL DEFAULT false,
    built_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, author_id, parse_id),
    FOREIGN KEY (scope, parse_id) REFERENCES scholar_parses (scope, id) ON DELETE CASCADE
);
ALTER TABLE scholar_corpus_entries ENABLE ROW LEVEL SECURITY;
CREATE POLICY content_scope ON scholar_corpus_entries
    USING (scope = current_setting('scholar.scope', true));

-- A replaced parse no longer describes the paper. The next read rebuilds.
CREATE FUNCTION scholar_stale_corpus() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    UPDATE scholar_corpus_entries SET stale = true
    WHERE scope = NEW.scope AND parse_id = NEW.id AND NOT stale;
    RETURN NULL;
END $$;
CREATE TRIGGER scholar_retire_corpus AFTER UPDATE OF status ON scholar_parses
    FOR EACH ROW WHEN (OLD.status = 'current' AND NEW.status <> 'current')
    EXECUTE FUNCTION scholar_stale_corpus();
