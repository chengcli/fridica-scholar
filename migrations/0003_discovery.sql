-- Keep observations independent of human identities and decisions. One byline
-- per source lets a second catalogue supplement, never overwrite, the first.
ALTER TABLE scholar_authors ADD COLUMN openalex_id text UNIQUE;
ALTER TABLE scholar_paper_ids DROP CONSTRAINT scholar_paper_ids_scheme_check;
ALTER TABLE scholar_paper_ids ADD CHECK (scheme IN ('doi','arxiv','bibcode','openalex'));

CREATE TABLE scholar_observations (
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    source text NOT NULL,
    contributors jsonb NOT NULL,
    topics text[] NOT NULL,
    match_keys text[] NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (paper_id, source)
);
CREATE INDEX scholar_observation_keys ON scholar_observations USING gin(match_keys);

ALTER TABLE scholar_authorships DROP CONSTRAINT scholar_authorships_status_check;
ALTER TABLE scholar_authorships
    ADD COLUMN score integer CHECK (score BETWEEN 0 AND 100),
    ADD COLUMN source text,
    ADD CHECK (status IN ('confirmed','suggested','rejected','unlinked','withdrawn'));
CREATE INDEX scholar_by_review_state ON scholar_authorships(author_id,status);

-- A provider identity inferred through a confirmed DOI is only a matching
-- hint. Any profile edit or change to the seed set invalidates it.
CREATE TABLE scholar_discovery_hints (
    author_id uuid PRIMARY KEY REFERENCES scholar_authors,
    openalex_id text NOT NULL,
    seed_dois text[] NOT NULL
);

ALTER VIEW scholar_records RENAME TO scholar_bibliography;
CREATE VIEW scholar_records AS
SELECT b.*,
    (SELECT value FROM scholar_paper_ids WHERE paper_id=b.id AND scheme='openalex') AS openalex_id,
    COALESCE((SELECT jsonb_agg(DISTINCT c ORDER BY c) FROM scholar_observations o
              CROSS JOIN LATERAL jsonb_array_elements(o.contributors) c
              WHERE o.paper_id=b.id), '[]') AS contributors,
    ARRAY(SELECT DISTINCT t FROM scholar_observations o, unnest(o.topics) t
          WHERE o.paper_id=b.id ORDER BY t) AS topics
FROM scholar_bibliography b;
