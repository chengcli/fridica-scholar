-- Only the trusted curator API can start discovery or inspect these checkpoints.
CREATE TABLE scholar_discovery_runs (
    id uuid PRIMARY KEY,
    author_id uuid NOT NULL REFERENCES scholar_authors,
    author_revision bigint NOT NULL,
    seed_count integer NOT NULL,
    seed_digest text NOT NULL,
    options jsonb NOT NULL,
    checkpoint jsonb NOT NULL,
    state text NOT NULL CHECK (state IN ('ready','running','paused','complete','cancelled','stale')),
    requests integer NOT NULL DEFAULT 0 CHECK (requests BETWEEN 0 AND 40),
    lease uuid,
    expires_at timestamptz,
    retry_at timestamptz,
    reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((state='running') = (lease IS NOT NULL)),
    CHECK ((lease IS NULL) = (expires_at IS NULL))
);
CREATE INDEX scholar_discovery_due ON scholar_discovery_runs(state,retry_at);
CREATE INDEX scholar_discovery_by_author ON scholar_discovery_runs(author_id,created_at);
CREATE TABLE scholar_discovery_pages (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES scholar_discovery_runs,
    operation text NOT NULL CHECK (operation IN ('works','references')),
    subject_id uuid NOT NULL,
    input_cursor text NOT NULL,
    response_digest text NOT NULL,
    next_cursor text,
    outcome text NOT NULL,
    records integer NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(run_id,operation,subject_id,input_cursor)
);
CREATE TABLE scholar_reference_observations (
    id uuid PRIMARY KEY,
    page_id uuid NOT NULL REFERENCES scholar_discovery_pages,
    citing uuid NOT NULL REFERENCES scholar_papers,
    scheme text NOT NULL,
    identifier text NOT NULL,
    record jsonb NOT NULL,
    position integer NOT NULL CHECK (position > 0),
    UNIQUE(page_id,scheme,identifier)
);
CREATE INDEX scholar_observation_target ON scholar_reference_observations(scheme,identifier);
CREATE INDEX scholar_observation_citing ON scholar_reference_observations(citing);
