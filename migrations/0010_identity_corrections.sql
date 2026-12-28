-- A merged person retains the original UUID, profile history and retired
-- source positions. Only active profiles may own external identifiers.
ALTER TABLE scholar_authors ADD COLUMN redirect_to uuid REFERENCES scholar_authors,
    ADD CHECK (redirect_to IS NULL OR
        (redirect_to <> id AND orcid IS NULL AND openalex_id IS NULL));
CREATE INDEX scholar_redirects ON scholar_authors(redirect_to) WHERE redirect_to IS NOT NULL;

-- Undo is another decision, never an edit to audit history.
CREATE TABLE scholar_identity_corrections (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source uuid NOT NULL REFERENCES scholar_authors,
    target uuid NOT NULL REFERENCES scholar_authors CHECK (source <> target),
    undo_of uuid UNIQUE REFERENCES scholar_identity_corrections,
    actor text NOT NULL CHECK (btrim(actor) <> ''),
    evidence text NOT NULL CHECK (btrim(evidence) <> ''),
    request jsonb NOT NULL CHECK (request ? 'action' AND request->>'action' IN ('merge','split','undo')),
    before_state jsonb NOT NULL,
    after_state jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((undo_of IS NOT NULL) = (request->>'action'='undo'))
);

-- Keep revision counters on the underlying rows so delayed approvals fail.
-- Omit retired profiles from regular paper lookups.
CREATE OR REPLACE VIEW scholar_bibliography AS
SELECT p.id, p.title, p.year, p.journal,
    (SELECT value FROM scholar_paper_ids WHERE paper_id=p.id AND scheme='doi') AS doi,
    (SELECT value FROM scholar_paper_ids WHERE paper_id=p.id AND scheme='arxiv') AS arxiv_id,
    (SELECT value FROM scholar_paper_ids WHERE paper_id=p.id AND scheme='bibcode') AS bibcode,
    COALESCE((SELECT jsonb_agg(jsonb_build_object('id', a.id, 'name', a.name,
        'status', l.status, 'revision', l.revision) ORDER BY a.name, a.id)
        FROM scholar_authorships l JOIN scholar_authors a ON a.id=l.author_id
        WHERE l.paper_id=p.id AND a.redirect_to IS NULL), '[]') AS authors,
    COALESCE((SELECT jsonb_agg(jsonb_build_object('manager', i.manager, 'library', i.library,
        'key', i.key, 'version', i.version, 'collections', i.collections, 'tags', i.tags,
        'modified_at', i.snapshot #>> '{external,modified_at}') ORDER BY i.manager, i.library, i.key)
        FROM scholar_external_items i WHERE i.paper_id=p.id), '[]') AS external_items,
    COALESCE((SELECT jsonb_agg(jsonb_build_object('kind', v.kind, 'identifier', v.identifier)
        ORDER BY v.kind, v.identifier) FROM scholar_versions v WHERE v.paper_id=p.id), '[]') AS versions
FROM scholar_papers p;
