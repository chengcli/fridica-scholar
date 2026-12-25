-- Private article content never enters scholar_records, events or the metadata index.
-- The extension is provisioned independently. Backups remain portable because
-- exact cosine search casts normalized real[] values to pgvector at query time.
CREATE TABLE scholar_parses (
    scope text NOT NULL,
    id uuid NOT NULL,
    manager text NOT NULL,
    library text NOT NULL,
    parent_key text NOT NULL,
    attachment_key text NOT NULL,
    version bigint NOT NULL CHECK (version >= 0),
    paper_id uuid NOT NULL REFERENCES scholar_papers,
    source_sha256 text NOT NULL,
    receipt jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('staging','current','retired')),
    predecessor uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, id),
    FOREIGN KEY (manager, library, parent_key)
        REFERENCES scholar_external_items(manager, library, key) ON DELETE CASCADE
);
CREATE UNIQUE INDEX scholar_current_attachment
    ON scholar_parses(scope, parent_key, attachment_key) WHERE status='current';
CREATE INDEX scholar_parse_status ON scholar_parses(scope, status, created_at);

-- Page zero is the exact manifest, including the producer's JSON formatting.
CREATE TABLE scholar_parts (
    scope text NOT NULL,
    parse_id uuid NOT NULL,
    page integer NOT NULL CHECK (page BETWEEN 0 AND 1000),
    part integer NOT NULL CHECK (part BETWEEN 0 AND 31),
    data bytea NOT NULL CHECK (octet_length(data) BETWEEN 1 AND 524288),
    PRIMARY KEY (scope, parse_id, page, part),
    FOREIGN KEY (scope, parse_id) REFERENCES scholar_parses ON DELETE CASCADE
);
CREATE TABLE scholar_units (
    scope text NOT NULL,
    parse_id uuid NOT NULL,
    unit_id text NOT NULL,
    kind text NOT NULL,
    evidence jsonb,
    document tsvector NOT NULL,
    PRIMARY KEY (scope, parse_id, unit_id),
    FOREIGN KEY (scope, parse_id) REFERENCES scholar_parses ON DELETE CASCADE
);
CREATE INDEX scholar_unit_search ON scholar_units USING gin(document);

CREATE TABLE scholar_generations (
    scope text NOT NULL,
    parse_id uuid NOT NULL,
    profile_id text NOT NULL,
    profile jsonb NOT NULL,
    ready boolean NOT NULL DEFAULT false,
    lease uuid UNIQUE,
    worker text,
    expires_at timestamptz,
    PRIMARY KEY (scope, parse_id, profile_id),
    FOREIGN KEY (scope, parse_id) REFERENCES scholar_parses ON DELETE CASCADE
);
CREATE TABLE scholar_vectors (
    scope text NOT NULL,
    parse_id uuid NOT NULL,
    profile_id text NOT NULL,
    unit_id text NOT NULL,
    embedding real[] NOT NULL CHECK (cardinality(embedding) BETWEEN 1 AND 16000),
    PRIMARY KEY (scope, parse_id, profile_id, unit_id),
    FOREIGN KEY (scope, parse_id, profile_id) REFERENCES scholar_generations ON DELETE CASCADE,
    FOREIGN KEY (scope, parse_id, unit_id) REFERENCES scholar_units ON DELETE CASCADE
);

-- Scope is set transaction-locally by the API, including on pooled connections.
-- A separate schema owner can still perform full backups and migrations.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['scholar_parses','scholar_parts','scholar_units',
                            'scholar_generations','scholar_vectors'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY content_scope ON %I USING
        (scope = current_setting(''scholar.scope'', true))', t);
  END LOOP;
END $$;
