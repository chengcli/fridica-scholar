-- Evidence for a research profile moves through four steps. A source is one
-- place that describes a person. A snapshot is one retrieval of it. A claim is
-- one statement taken from one snapshot. Claims support or contradict facts.
-- Comparison rules set reported, corroborated or conflicting. They never accept.

-- Registry details stay beside the institution so its own digest is unchanged.
CREATE TABLE scholar_institution_details (
    institution_id uuid PRIMARY KEY REFERENCES scholar_institutions,
    aliases text[] NOT NULL DEFAULT '{}',
    country text CHECK (country ~ '^[A-Z]{2}$'),
    kinds text[] NOT NULL DEFAULT '{}',
    parent_ror text CHECK (parent_ror ~ '^0[0-9a-hjkmnp-tv-z]{6}[0-9]{2}$'),
    checked_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX scholar_institution_aliases ON scholar_institution_details USING gin (aliases);

CREATE TABLE scholar_institution_ids (
    institution_id uuid NOT NULL REFERENCES scholar_institutions,
    scheme text NOT NULL CHECK (scheme IN
        ('grid','isni','wikidata','fundref','openalex','ringgold')),
    value text NOT NULL CHECK (btrim(value) <> '' AND octet_length(value) <= 128),
    PRIMARY KEY (scheme, value)
);
CREATE INDEX scholar_institution_ids_by_institution ON scholar_institution_ids(institution_id);

-- A source supports nothing until it is bound to this person. An identifier
-- chain, a publication fingerprint or a curator decision binds it.
CREATE TABLE scholar_profile_sources (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    author_id uuid NOT NULL REFERENCES scholar_authors,
    kind text NOT NULL CHECK (kind IN ('orcid','openalex','wikidata','thesis','genealogy',
        'page','cv','google_scholar','linkedin')),
    locator text NOT NULL CHECK (btrim(locator) <> '' AND octet_length(locator) <= 2048),
    origin text NOT NULL CHECK (origin IN
        ('self','institution','publication','registry','third_party')),
    access text NOT NULL CHECK (access IN ('api','agent','assisted','upload')),
    binding text NOT NULL DEFAULT 'unbound' CHECK (binding IN
        ('unbound','identifier','fingerprint','curator','rejected')),
    binding_evidence text,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','collected','unreachable')),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    checked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (author_id, locator),
    CHECK (binding = 'unbound' OR coalesce(btrim(binding_evidence),'') <> '')
);

-- Normalized text is kept so a quote can be checked again. It may hold
-- personal details beyond the accepted facts, so only curator work reads it.
CREATE TABLE scholar_profile_snapshots (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_id uuid NOT NULL REFERENCES scholar_profile_sources ON DELETE CASCADE,
    method text NOT NULL CHECK (method IN ('api','agent','assisted','upload')),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    body text NOT NULL CHECK (octet_length(body) BETWEEN 1 AND 1048576),
    retrieved_at timestamptz NOT NULL DEFAULT now(),
    -- An unchanged retrieval refreshes the time instead of adding a copy.
    UNIQUE (source_id, sha256)
);
ALTER TABLE scholar_profile_snapshots ENABLE ROW LEVEL SECURITY;
CREATE POLICY profile_curator ON scholar_profile_snapshots USING (
    current_setting('scholar.profile_curator', true) = 'on');

CREATE TABLE scholar_profile_claims (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    snapshot_id uuid NOT NULL REFERENCES scholar_profile_snapshots ON DELETE CASCADE,
    -- position: a dated role. presence: an institution in given years, which
    -- can support a position and never creates one. link: a page the source lists.
    predicate text NOT NULL CHECK (predicate IN ('position','presence','identifier','link')),
    value jsonb NOT NULL CHECK (jsonb_typeof(value) = 'object'),
    quote text NOT NULL CHECK (btrim(quote) <> '' AND octet_length(quote) <= 4096),
    location text,
    extractor text NOT NULL CHECK (btrim(extractor) <> ''),
    origin text NOT NULL CHECK (origin IN
        ('self','institution','publication','registry','third_party')),
    labels jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(labels) = 'object'),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    institution_id uuid REFERENCES scholar_institutions,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (snapshot_id, digest)
);
CREATE INDEX scholar_profile_claims_by_institution ON scholar_profile_claims(institution_id);

-- Derived by the comparison rules and rewritten on each comparison.
CREATE TABLE scholar_profile_support (
    claim_id uuid NOT NULL REFERENCES scholar_profile_claims ON DELETE CASCADE,
    position_id uuid REFERENCES scholar_positions ON DELETE CASCADE,
    id_scheme text,
    id_value text,
    role text NOT NULL CHECK (role IN ('support','contradiction')),
    FOREIGN KEY (id_scheme, id_value) REFERENCES scholar_person_ids ON DELETE CASCADE,
    CHECK ((position_id IS NULL) <> (id_scheme IS NULL)),
    CHECK ((id_scheme IS NULL) = (id_value IS NULL))
);
CREATE UNIQUE INDEX scholar_profile_support_position
    ON scholar_profile_support(claim_id, position_id) WHERE position_id IS NOT NULL;
CREATE UNIQUE INDEX scholar_profile_support_identifier
    ON scholar_profile_support(claim_id, id_scheme, id_value) WHERE id_scheme IS NOT NULL;
CREATE INDEX scholar_profile_support_by_position ON scholar_profile_support(position_id);

-- A run is a saved plan for one person. Each step leases the run, makes at
-- most one provider request and commits one task.
CREATE TABLE scholar_profile_runs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    author_id uuid NOT NULL REFERENCES scholar_authors,
    author_revision bigint NOT NULL,
    options jsonb NOT NULL,
    state text NOT NULL CHECK (state IN
        ('ready','running','paused','complete','cancelled','stale')),
    reason text,
    steps integer NOT NULL DEFAULT 0 CHECK (steps >= 0),
    requests integer NOT NULL DEFAULT 0 CHECK (requests >= 0),
    tokens bigint NOT NULL DEFAULT 0 CHECK (tokens >= 0),
    lease uuid,
    expires_at timestamptz,
    retry_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((lease IS NULL) = (expires_at IS NULL))
);
-- One unfinished run per person keeps two plans from racing.
CREATE UNIQUE INDEX scholar_profile_run_active ON scholar_profile_runs(author_id)
    WHERE state IN ('ready','running','paused');

CREATE TABLE scholar_profile_tasks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES scholar_profile_runs ON DELETE CASCADE,
    seq integer NOT NULL,
    kind text NOT NULL CHECK (kind IN ('fetch','resolve','compare')),
    subject text NOT NULL,
    input jsonb NOT NULL DEFAULT '{}',
    input_digest text NOT NULL CHECK (input_digest ~ '^[0-9a-f]{64}$'),
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','done','skipped','failed')),
    attempts integer NOT NULL DEFAULT 0,
    requests integer NOT NULL DEFAULT 0,
    tokens bigint NOT NULL DEFAULT 0,
    outcome jsonb,
    finished_at timestamptz,
    UNIQUE (run_id, seq),
    -- The same unit of work is planned once per run.
    UNIQUE (run_id, input_digest)
);

-- The last evaluated state of each part of a profile. A read reports current
-- as stale once checked_at is older than the recheck interval.
CREATE TABLE scholar_profile_sections (
    author_id uuid NOT NULL REFERENCES scholar_authors,
    section text NOT NULL CHECK (section IN
        ('identity','sources','employment','education','publications','corpus','lineage')),
    state text NOT NULL CHECK (state IN
        ('empty','queued','collecting','review','blocked','current','stale')),
    reason text,
    detail jsonb NOT NULL DEFAULT '{}',
    -- Digest of the facts the state was computed from.
    basis text,
    -- A curator can record that nothing more was found for this basis.
    acknowledged_basis text,
    acknowledged_evidence text,
    checked_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (author_id, section),
    CHECK ((acknowledged_basis IS NULL) = (acknowledged_evidence IS NULL))
);
