-- Canonical records survive removal of any particular reference manager.
CREATE TABLE scholar_papers (
    id uuid PRIMARY KEY,
    title text NOT NULL CHECK (btrim(title) <> ''),
    year integer CHECK (year BETWEEN 1 AND 9999),
    journal text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE scholar_paper_ids (
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    scheme text NOT NULL CHECK (scheme IN ('doi', 'arxiv', 'bibcode')),
    value text NOT NULL,
    PRIMARY KEY (scheme, value),
    UNIQUE (paper_id, scheme)
);
CREATE TABLE scholar_versions (
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    kind text NOT NULL,
    identifier text NOT NULL,
    PRIMARY KEY (paper_id, kind, identifier)
);
CREATE TABLE scholar_external_items (
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    manager text NOT NULL,
    library text NOT NULL,
    key text NOT NULL,
    version bigint NOT NULL CHECK (version >= 0),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    collections text[] NOT NULL,
    tags text[] NOT NULL,
    canonical boolean NOT NULL DEFAULT false,
    snapshot jsonb NOT NULL,
    PRIMARY KEY (manager, library, key)
);
CREATE INDEX scholar_items_by_paper ON scholar_external_items(paper_id);
CREATE UNIQUE INDEX scholar_primary_item ON scholar_external_items(paper_id) WHERE canonical;
CREATE INDEX scholar_collections ON scholar_external_items USING gin (collections);
CREATE INDEX scholar_tags ON scholar_external_items USING gin (tags);

-- Names are not identities. In particular, two people can share a display name.
CREATE TABLE scholar_authors (
    id uuid PRIMARY KEY,
    name text NOT NULL CHECK (btrim(name) <> ''),
    aliases text[] NOT NULL DEFAULT '{}',
    orcid text UNIQUE,
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE scholar_authorships (
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    author_id uuid NOT NULL REFERENCES scholar_authors,
    status text NOT NULL CHECK (status IN ('confirmed','suggested','rejected','unlinked')),
    revision bigint NOT NULL CHECK (revision > 0),
    evidence text,
    PRIMARY KEY (paper_id, author_id)
);
CREATE INDEX scholar_links_by_author ON scholar_authorships(author_id, paper_id)
    WHERE status = 'confirmed';
-- History includes superseded and rejected assertions and their original evidence.
CREATE TABLE scholar_events (
    id bigserial PRIMARY KEY,
    actor text NOT NULL,
    action text NOT NULL,
    entity_id uuid NOT NULL,
    details jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX scholar_history ON scholar_events(entity_id, id);

CREATE TABLE scholar_institutions (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    ror text UNIQUE
);
CREATE TABLE scholar_affiliations (
    author_id uuid NOT NULL REFERENCES scholar_authors,
    institution_id uuid NOT NULL REFERENCES scholar_institutions,
    start_year integer NOT NULL,
    end_year integer CHECK (end_year >= start_year),
    evidence text NOT NULL,
    PRIMARY KEY (author_id, institution_id, start_year)
);
CREATE TABLE scholar_citations (
    citing uuid NOT NULL REFERENCES scholar_papers,
    cited uuid NOT NULL REFERENCES scholar_papers,
    evidence text NOT NULL,
    PRIMARY KEY (citing, cited),
    CHECK (citing <> cited)
);
CREATE INDEX scholar_cited_by ON scholar_citations(cited);

-- Repeated changes coalesce into one transactional index job per paper.
CREATE TABLE scholar_jobs (
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    kind text NOT NULL CHECK (kind = 'index'),
    requested_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    PRIMARY KEY (paper_id, kind)
);
CREATE INDEX scholar_pending ON scholar_jobs(requested_at) WHERE completed_at IS NULL;
CREATE TABLE scholar_index (
    paper_id uuid PRIMARY KEY REFERENCES scholar_papers,
    document tsvector NOT NULL
);
CREATE INDEX scholar_search ON scholar_index USING gin(document);

CREATE VIEW scholar_records AS
SELECT p.id, p.title, p.year, p.journal,
    (SELECT value FROM scholar_paper_ids WHERE paper_id=p.id AND scheme='doi') AS doi,
    (SELECT value FROM scholar_paper_ids WHERE paper_id=p.id AND scheme='arxiv') AS arxiv_id,
    (SELECT value FROM scholar_paper_ids WHERE paper_id=p.id AND scheme='bibcode') AS bibcode,
    COALESCE((SELECT jsonb_agg(jsonb_build_object('id', a.id, 'name', a.name,
        'status', l.status, 'revision', l.revision) ORDER BY a.name, a.id)
        FROM scholar_authorships l JOIN scholar_authors a ON a.id=l.author_id
        WHERE l.paper_id=p.id), '[]') AS authors,
    COALESCE((SELECT jsonb_agg(jsonb_build_object('manager', i.manager, 'library', i.library,
        'key', i.key, 'version', i.version, 'collections', i.collections, 'tags', i.tags,
        'modified_at', i.snapshot #>> '{external,modified_at}') ORDER BY i.manager, i.library, i.key)
        FROM scholar_external_items i WHERE i.paper_id=p.id), '[]') AS external_items,
    COALESCE((SELECT jsonb_agg(jsonb_build_object('kind', v.kind, 'identifier', v.identifier)
        ORDER BY v.kind, v.identifier) FROM scholar_versions v WHERE v.paper_id=p.id), '[]') AS versions
FROM scholar_papers p;
