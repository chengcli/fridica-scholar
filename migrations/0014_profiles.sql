-- A research profile adds a person's career to their verified papers. Every
-- row carries a review status. Only a curator decision sets accepted or
-- rejected. The earlier affiliation table and its integrity digest stay as is.
LOCK TABLE scholar_entity_ids, scholar_institutions IN SHARE ROW EXCLUSIVE MODE;
ALTER TABLE scholar_entity_ids DROP CONSTRAINT scholar_entity_ids_kind_check,
    ADD CHECK (kind IN ('paper','author','byline','article','journal','institution','position'));

-- Fail on a legacy collision rather than rewriting an existing identity.
INSERT INTO scholar_entity_ids SELECT id,'institution' FROM scholar_institutions;
CREATE TRIGGER scholar_institution_id AFTER INSERT OR UPDATE OF id ON scholar_institutions
    FOR EACH ROW EXECUTE FUNCTION scholar_reserve_id('institution');

-- ORCID and OpenAlex stay on the profile, where the byline rules read them.
-- An identifier names one person. A competing claim is a conflict to review.
CREATE TABLE scholar_person_ids (
    author_id uuid NOT NULL REFERENCES scholar_authors,
    scheme text NOT NULL CHECK (scheme IN
        ('wikidata','isni','astrogen','mgp','scopus','google_scholar','linkedin')),
    value text NOT NULL CHECK (btrim(value) <> '' AND octet_length(value) <= 256),
    status text NOT NULL CHECK (status IN
        ('reported','corroborated','conflicting','accepted','rejected')),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    evidence text,
    -- When a curator last accepted or rejected the row. Later claims can reopen it.
    decided_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scheme, value),
    CHECK (status NOT IN ('accepted','rejected')
        OR (coalesce(btrim(evidence),'') <> '' AND decided_at IS NOT NULL))
);
CREATE INDEX scholar_person_ids_by_author ON scholar_person_ids(author_id);

-- One person in one role at one institution. A promotion is a new row.
-- A null start is unknown. current_as_of records an open end and the day it
-- was last seen. Both ends null means the end is unknown.
CREATE TABLE scholar_positions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    author_id uuid NOT NULL REFERENCES scholar_authors,
    institution_id uuid NOT NULL REFERENCES scholar_institutions,
    kind text NOT NULL CHECK (kind IN ('undergraduate','masters','doctoral','postdoctoral',
        'faculty','research_staff','visiting','emeritus','industry','other')),
    title text CHECK (btrim(title) <> ''),
    department text CHECK (btrim(department) <> ''),
    research_group text CHECK (btrim(research_group) <> ''),
    start_year integer CHECK (start_year BETWEEN 1 AND 9999),
    start_month integer CHECK (start_month BETWEEN 1 AND 12),
    end_year integer CHECK (end_year BETWEEN 1 AND 9999),
    end_month integer CHECK (end_month BETWEEN 1 AND 12),
    current_as_of date,
    status text NOT NULL CHECK (status IN
        ('reported','corroborated','conflicting','accepted','rejected')),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    evidence text,
    decided_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (start_month IS NULL OR start_year IS NOT NULL),
    CHECK (end_month IS NULL OR end_year IS NOT NULL),
    CHECK (current_as_of IS NULL OR end_year IS NULL),
    CHECK (start_year IS NULL OR end_year IS NULL OR end_year > start_year
        OR (end_year = start_year AND coalesce(end_month,12) >= coalesce(start_month,1))),
    CHECK (status NOT IN ('accepted','rejected')
        OR (coalesce(btrim(evidence),'') <> '' AND decided_at IS NOT NULL))
);
-- A rejected row keeps its key, so the same claim cannot return as new.
CREATE UNIQUE INDEX scholar_position_key ON scholar_positions
    (author_id, institution_id, kind, lower(coalesce(title,'')), coalesce(start_year,0));
CREATE INDEX scholar_positions_by_institution ON scholar_positions(institution_id);
CREATE TRIGGER scholar_position_id AFTER INSERT OR UPDATE OF id ON scholar_positions
    FOR EACH ROW EXECUTE FUNCTION scholar_reserve_id('position');

-- Readers of documented affiliations also see accepted, dated positions. A
-- curator's original affiliation row wins when both describe the same start.
CREATE OR REPLACE VIEW scholar_affiliation_records AS
SELECT a.*, i.name AS institution, i.ror
FROM scholar_affiliations a JOIN scholar_institutions i ON i.id=a.institution_id
UNION ALL
SELECT p.author_id, p.institution_id, p.start_year, p.end_year, p.evidence,
       p.department, p.research_group, i.name, i.ror
FROM (
    SELECT DISTINCT ON (author_id, institution_id, start_year) *
    FROM scholar_positions WHERE status='accepted' AND start_year IS NOT NULL
    ORDER BY author_id, institution_id, start_year, end_year DESC NULLS FIRST, id
) p JOIN scholar_institutions i ON i.id=p.institution_id
WHERE NOT EXISTS (SELECT FROM scholar_affiliations a WHERE a.author_id=p.author_id
    AND a.institution_id=p.institution_id AND a.start_year=p.start_year);
