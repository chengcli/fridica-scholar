-- No implicit owner for a pre-upgrade team. Account IDs are configured by
-- the operator. Changing a credential never changes the library identity.
CREATE TABLE scholar_accounts (
    id uuid PRIMARY KEY CHECK (id <> '00000000-0000-0000-0000-000000000000'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE scholar_libraries (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id uuid NOT NULL UNIQUE REFERENCES scholar_accounts
);
CREATE TABLE scholar_library_items (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    library_id uuid NOT NULL REFERENCES scholar_libraries,
    article_id uuid REFERENCES scholar_articles,
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    -- Private fallback when there is no verified catalogue value.
    metadata jsonb NOT NULL,
    notes text NOT NULL DEFAULT '',
    tags text[] NOT NULL DEFAULT '{}',
    collections text[] NOT NULL DEFAULT '{}',
    removed_at timestamptz,
    UNIQUE (library_id, id),
    UNIQUE (library_id, article_id)
);
CREATE TABLE scholar_connections (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    library_id uuid NOT NULL REFERENCES scholar_libraries,
    manager text NOT NULL,
    library text NOT NULL,
    UNIQUE (library_id, manager, library),
    UNIQUE (library_id, id, manager, library)
);
CREATE TABLE scholar_sources (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    library_id uuid NOT NULL,
    item_id uuid NOT NULL,
    connection_id uuid NOT NULL,
    manager text NOT NULL,
    library text NOT NULL,
    key text NOT NULL,
    version bigint NOT NULL CHECK (version >= 0),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    snapshot jsonb NOT NULL,
    detached_at timestamptz,
    UNIQUE (connection_id, key),
    UNIQUE (library_id, manager, library, key),
    UNIQUE (library_id, id),
    FOREIGN KEY (library_id, connection_id, manager, library)
        REFERENCES scholar_connections(library_id, id, manager, library),
    FOREIGN KEY (library_id, item_id) REFERENCES scholar_library_items(library_id, id)
);
CREATE INDEX scholar_sources_by_item ON scholar_sources(library_id,item_id) WHERE detached_at IS NULL;
CREATE TABLE scholar_source_names (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    library_id uuid NOT NULL,
    source_id uuid NOT NULL,
    position integer NOT NULL CHECK (position > 0),
    contributor jsonb NOT NULL,
    retired_at timestamptz,
    FOREIGN KEY (library_id,source_id) REFERENCES scholar_sources(library_id,id)
);
CREATE UNIQUE INDEX scholar_live_source_name ON scholar_source_names(source_id,position)
    WHERE retired_at IS NULL;

-- Keep the ID of each unchanged position. When identical names move or
-- disappear, a remaining namesake must not inherit the other person's ID.
CREATE FUNCTION scholar_source_byline() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE names jsonb := coalesce(nullif(NEW.snapshot->'contributors','null'), '[]');
BEGIN
    IF TG_OP='UPDATE' AND OLD.snapshot->'contributors' IS NOT DISTINCT FROM
        NEW.snapshot->'contributors' THEN RETURN NEW; END IF;
    UPDATE scholar_source_names n SET retired_at=now()
        WHERE n.source_id=NEW.id AND n.retired_at IS NULL AND (
          names->(n.position-1) IS DISTINCT FROM n.contributor
          OR (SELECT count(*) FROM jsonb_array_elements(names) WHERE value=n.contributor)>1
          OR (SELECT count(*) FROM scholar_source_names b WHERE b.source_id=NEW.id
              AND b.retired_at IS NULL AND b.contributor=n.contributor)>1);
    INSERT INTO scholar_source_names(library_id, source_id, position, contributor)
        SELECT NEW.library_id,NEW.id,n.pos,n.entry
        FROM jsonb_array_elements(names) WITH ORDINALITY n(entry,pos)
        ON CONFLICT (source_id,position) WHERE retired_at IS NULL DO NOTHING;
    RETURN NEW;
END
$$;
CREATE TRIGGER scholar_track_source_names AFTER INSERT OR UPDATE OF snapshot ON scholar_sources
    FOR EACH ROW EXECUTE FUNCTION scholar_source_byline();

CREATE TABLE scholar_library_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    library_id uuid NOT NULL,
    item_id uuid NOT NULL,
    action text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (library_id,item_id) REFERENCES scholar_library_items(library_id,id)
);
CREATE INDEX scholar_library_history ON scholar_library_events(library_id,item_id,created_at);
CREATE FUNCTION scholar_current_library() RETURNS uuid LANGUAGE sql STABLE AS $$
    SELECT nullif(current_setting('scholar.library_id',true),'')::uuid
$$;
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['scholar_library_items','scholar_connections','scholar_sources',
                              'scholar_source_names','scholar_library_events'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY private_library ON %I USING
          (library_id=scholar_current_library()) WITH CHECK (library_id=scholar_current_library())', t);
    END LOOP;
END $$;

-- Scope explicitly even in owner-run tests. Never project a different
-- library's raw snapshots, source keys or claims through a catalogue read.
CREATE VIEW scholar_library_records WITH (security_invoker=true) AS
SELECT i.id, i.article_id, i.revision, i.notes, i.collections, i.tags,
       a.doi, a.journal_id,
       coalesce(a.title,i.metadata->>'title') AS title,
       coalesce(a.year,(i.metadata->>'year')::integer) AS year,
       coalesce(a.journal_title,i.metadata->>'journal') AS journal,
       i.metadata->>'arxiv_id' AS arxiv_id, i.metadata->>'bibcode' AS bibcode,
       i.metadata->>'openalex_id' AS openalex_id,
       coalesce(nullif(i.metadata->'contributors','null'),'[]') AS contributors,
       coalesce(nullif(i.metadata->'topics','null'),'[]') AS topics,
       coalesce(i.metadata->'issns','[]') AS issns,
       coalesce((SELECT jsonb_agg(jsonb_build_object('id',p.id,'name',p.name,
            'orcid',p.orcid,'status','confirmed','revision',p.revision) ORDER BY v.ordinal)
           FROM scholar_article_authors v JOIN scholar_authors p
             ON p.id=v.author_id AND p.orcid=v.verified_orcid
           WHERE v.article_id=a.id),'[]') AS authors,
       coalesce((SELECT jsonb_agg((s.snapshot->'external') || jsonb_build_object(
           'source_id',s.id,'connection_id',s.connection_id,'revision',s.revision)
           ORDER BY s.manager,s.library,s.key) FROM scholar_sources s
           WHERE s.library_id=i.library_id AND s.item_id=i.id AND s.detached_at IS NULL),'[]') AS external_items,
       '[]'::jsonb AS versions
FROM scholar_library_items i LEFT JOIN scholar_articles a ON a.id=i.article_id
WHERE i.library_id=scholar_current_library() AND i.removed_at IS NULL;

-- A source filter must match a single connection. Personal tags also work
-- for entries saved directly, without any reference manager.
CREATE FUNCTION scholar_library_filter(
    mgr text, remote text, first_year integer, last_year integer, people uuid[],
    match_all boolean, folder text, tag text, terms text
) RETURNS SETOF scholar_library_records LANGUAGE sql STABLE AS $$
    SELECT r.* FROM scholar_library_records r
    WHERE (first_year IS NULL OR r.year>=first_year)
      AND (last_year IS NULL OR r.year<=last_year)
      AND (cardinality(people)=0 OR (
        SELECT count(*) FROM jsonb_array_elements(r.authors) a
        WHERE (a->>'id')::uuid=ANY(people)) >= CASE WHEN match_all THEN cardinality(people) ELSE 1 END)
      AND ((mgr IS NULL AND remote IS NULL AND (folder IS NULL OR folder=ANY(r.collections))
           AND (tag IS NULL OR tag=ANY(r.tags)))
        OR EXISTS (SELECT FROM jsonb_array_elements(r.external_items) s
            WHERE (mgr IS NULL OR s->>'manager'=mgr) AND (remote IS NULL OR s->>'library'=remote)
            AND (folder IS NULL OR s->'collections' ? folder OR folder=ANY(r.collections))
            AND (tag IS NULL OR s->'tags' ? tag OR tag=ANY(r.tags))))
      AND (terms IS NULL OR to_tsvector('simple',concat_ws(' ',r.title,r.journal,r.doi,r.notes))
            @@ plainto_tsquery('simple',terms))
$$;
