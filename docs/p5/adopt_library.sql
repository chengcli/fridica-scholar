-- Stop ingestion and workers first. Use psql as the schema owner.
-- Supply the verified Scholar account UUID, manager and external library
-- as psql variables. No account or service bearer token is needed.
--
-- BEGIN;
-- \i docs/p5/adopt_library.sql
-- SELECT * FROM pg_temp.scholar_adopt_library(:'account_id', :'manager', :'external_library');
-- Check counts and ownership before COMMIT. Use ROLLBACK to rehearse.
--
-- Each external library has a single assignment. Unknown sources, missing
-- or conflicting DOI bindings and removed entries stay in the old workspace.
-- Scopes with mixed or unknown ownership must stay unassigned. Never use
-- this helper to guess ownership from an account name or a paper identifier.
-- Use adopt_parse.sql separately for each authorized and verified file.
-- Shared by initial ownership assignment and subsequent checked imports.
CREATE OR REPLACE FUNCTION pg_temp.scholar_attach_source(
    target_library_id uuid, adoption_connection uuid, source_manager text,
    external_library text, source_key text
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    source_row record;
    item uuid;
    adopted_source_id uuid;
    observation text;
BEGIN
    SELECT e.*,a.id AS article_id INTO STRICT source_row
    FROM scholar_external_items e
    JOIN scholar_legacy_ownership o ON (o.manager,o.library)=(e.manager,e.library)
    LEFT JOIN scholar_articles a ON a.paper_id=e.paper_id AND a.doi=e.snapshot->>'doi'
    WHERE (e.manager,e.library,e.key)=(source_manager,external_library,source_key)
      AND (o.library_id,o.connection_id)=(target_library_id,adoption_connection)
    FOR SHARE OF e,o;
    -- Only this manager's snapshot is private to the assigned account.
    -- The old aggregated bibliography may include other libraries' labels.
    IF source_row.article_id IS NULL OR
       nullif(btrim(source_row.snapshot->>'title'),'') IS NULL OR
       NOT (source_row.snapshot @> jsonb_build_object('external',jsonb_build_object(
           'manager',source_manager,'library',external_library,'key',source_row.key,
           'version',source_row.version))) OR
       source_row.snapshot#>'{external,collections}' IS DISTINCT FROM to_jsonb(source_row.collections) OR
       source_row.snapshot#>'{external,tags}' IS DISTINCT FROM to_jsonb(source_row.tags) THEN
        RETURN false;
    END IF;
    -- Several copies of the same edition share one private library entry.
    -- Preserve any earlier private notes and metadata. Never restore a tombstone.
    INSERT INTO scholar_library_items AS i(library_id,article_id,metadata)
        VALUES (target_library_id,source_row.article_id,
                jsonb_strip_nulls(source_row.snapshot-'external'))
        ON CONFLICT (library_id,article_id) DO UPDATE SET revision=i.revision+1
        WHERE i.removed_at IS NULL RETURNING id INTO item;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    INSERT INTO scholar_sources(library_id,item_id,connection_id,manager,library,
                                key,version,revision,snapshot)
        VALUES (target_library_id,item,adoption_connection,source_manager,external_library,
                source_row.key,source_row.version,source_row.revision,source_row.snapshot)
        RETURNING id INTO adopted_source_id;
    -- Ingest serialized the source as a compact JSON array. Compare exact
    -- source, position and contributor. Leave fresh UUIDs for unmatched names.
    observation := '[' || to_jsonb(source_manager)::text || ',' ||
                   to_jsonb(external_library)::text || ',' || to_jsonb(source_row.key)::text || ']';
    UPDATE scholar_source_names n SET id=b.id
      FROM scholar_byline_entries b
     WHERE n.library_id=target_library_id AND n.source_id=adopted_source_id AND n.retired_at IS NULL
       AND b.paper_id=source_row.paper_id AND b.source=observation AND b.retired_at IS NULL
       AND b.position=n.position AND b.contributor=n.contributor;
    INSERT INTO scholar_library_events(library_id,item_id,action)
        VALUES (target_library_id,item,'adopted');
    RETURN true;
END
$$;

CREATE OR REPLACE FUNCTION pg_temp.scholar_adopt_library(
    target_account uuid, source_manager text, external_library text
) RETURNS TABLE(target_library_id uuid, adopted_sources bigint, quarantined_sources bigint)
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    adoption_connection uuid;
    source_row record;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_class WHERE oid='scholar_legacy_ownership'::regclass
                   AND relowner=current_user::regrole) THEN
        RAISE EXCEPTION 'Run adoption as the schema owner';
    END IF;
    -- The owner works on base tables. Scope each write by the verified
    -- target ID and leave the caller's library setting alone.
    SELECT l.id INTO target_library_id FROM scholar_libraries l
        WHERE l.account_id=target_account FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Unknown target account';
    END IF;
    IF NOT EXISTS (SELECT FROM scholar_external_items e
        WHERE e.manager=source_manager AND e.library=external_library) THEN
        RAISE EXCEPTION 'Unknown manager library';
    END IF;
    IF EXISTS (SELECT FROM scholar_legacy_ownership o
        WHERE o.manager=source_manager AND o.library=external_library) THEN
        RAISE EXCEPTION 'This manager library has already been adopted';
    END IF;
    INSERT INTO scholar_connections(library_id,manager,library)
        VALUES (target_library_id,source_manager,external_library)
        ON CONFLICT DO NOTHING RETURNING id INTO adoption_connection;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Resolve the existing private connection before adoption';
    END IF;
    INSERT INTO scholar_legacy_ownership(manager,library,library_id,connection_id)
        VALUES (source_manager,external_library,target_library_id,adoption_connection);

    adopted_sources := 0;
    quarantined_sources := 0;
    FOR source_row IN
        SELECT e.key FROM scholar_external_items e
        WHERE e.manager=source_manager AND e.library=external_library
        ORDER BY e.canonical DESC,e.key FOR SHARE OF e
    LOOP
        IF pg_temp.scholar_attach_source(target_library_id,adoption_connection,
                                         source_manager,external_library,source_row.key) THEN
            adopted_sources := adopted_sources + 1;
        ELSE
            quarantined_sources := quarantined_sources + 1;
        END IF;
    END LOOP;
    IF adopted_sources=0 THEN
        RAISE EXCEPTION 'No unambiguous source bindings to adopt';
    END IF;
    RETURN NEXT;
END
$$;
