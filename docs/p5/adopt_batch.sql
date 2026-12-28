-- In the schema owner's psql session, first assign the verified manager
-- library with adopt_library.sql. Load adopt_parse.sql and this file.
-- Supply a reviewed JSON array of objects with parse_id, doi, parent_key,
-- attachment_key, version (of the attachment) and source_sha256.
--
-- BEGIN;
-- SELECT * FROM pg_temp.scholar_adopt_batch(
--     :'account_id', :'manager', :'external_library', :'manifest'::jsonb, 'copy');
-- Inspect every outcome before COMMIT. Use ROLLBACK for a rehearsal.
--
-- 'copy' preserves the trusted original for clients finishing a batch.
-- Repeat with a fresh manifest to catch up later. Allow temporary extra
-- disk space and use short transactions. Only after stopping writers and
-- workers, 'finalize' removes verified originals of copies. 'move' does
-- the one-step transfer while stopped. No mode replaces a destination.
CREATE OR REPLACE FUNCTION pg_temp.scholar_adopt_batch(
    target_account uuid, source_manager text, external_library text,
    manifest jsonb, operation text
) RETURNS TABLE(parse_id uuid, outcome text)
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    target_library uuid;
    target_connection uuid;
    legacy_scope text;
    f record;
    target record;
    original scholar_parses%ROWTYPE;
    saved scholar_parses%ROWTYPE;
    n_units bigint;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_class WHERE oid='scholar_parses'::regclass
                   AND relowner=current_user::regrole) THEN
        RAISE EXCEPTION 'Run adoption as the schema owner';
    END IF;
    IF operation IS NULL OR operation NOT IN ('copy','move','finalize')
       OR jsonb_typeof(manifest) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Supply a manifest array and copy, move or finalize';
    END IF;
    SELECT o.library_id,o.connection_id INTO target_library,target_connection
      FROM scholar_legacy_ownership o JOIN scholar_libraries l ON l.id=o.library_id
     WHERE l.account_id=target_account AND o.manager=source_manager AND o.library=external_library
     FOR SHARE OF o;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'No verified adoption for this account and manager library';
    END IF;
    legacy_scope := encode(sha256(convert_to(source_manager,'UTF8') || decode('00','hex')
                           || convert_to(external_library,'UTF8')),'hex');

    FOR f IN
        SELECT m.*,count(*) OVER (PARTITION BY m.parse_id) AS copies,
               count(*) OVER (PARTITION BY m.doi) AS editions
        FROM jsonb_to_recordset(manifest) AS m(parse_id uuid,doi text,parent_key text,
            attachment_key text,version bigint,source_sha256 text,manager text,library text)
        ORDER BY m.parse_id
    LOOP
        parse_id := f.parse_id;
        outcome := 'invalid';
        IF f.parse_id IS NULL OR f.doi IS NULL OR f.parent_key IS NULL
           OR f.attachment_key IS NULL OR f.version IS NULL OR f.version<0
           OR f.manager<>source_manager OR f.library<>external_library
           OR f.source_sha256 IS NULL OR f.source_sha256 !~ '^[0-9a-f]{64}$' THEN
            RETURN NEXT; CONTINUE;
        END IF;
        IF f.copies<>1 OR f.editions<>1 THEN
            outcome := 'ambiguous'; RETURN NEXT; CONTINUE;
        END IF;

        SELECT s.id AS source_id,s.item_id,s.revision,a.id AS article_id,a.paper_id
          INTO target
          FROM scholar_sources s JOIN scholar_library_items i
            ON (s.library_id,s.item_id)=(i.library_id,i.id)
          JOIN scholar_articles a ON a.id=i.article_id
          JOIN scholar_paper_ids d ON d.paper_id=a.paper_id AND d.scheme='doi' AND d.value=a.doi
          JOIN scholar_external_items e
            ON (e.manager,e.library,e.key,e.paper_id)=(s.manager,s.library,s.key,a.paper_id)
         WHERE s.library_id=target_library AND s.connection_id=target_connection
           AND (s.manager,s.library,s.key)=(source_manager,external_library,f.parent_key)
           AND s.detached_at IS NULL AND i.removed_at IS NULL
           AND a.doi=f.doi AND s.snapshot->>'doi'=a.doi AND e.snapshot->>'doi'=a.doi
         FOR SHARE OF s,i,e,d;
        IF NOT FOUND THEN RETURN NEXT; CONTINUE; END IF;

        IF EXISTS (SELECT FROM scholar_content_grants g WHERE g.article_id=target.article_id
                   AND target_library IN (g.library_id,g.reuse_scope))
           OR EXISTS (SELECT FROM scholar_parse_slots j WHERE j.article_id=target.article_id
                      AND j.reuse_scope IN (target_library,target.article_id))
           OR EXISTS (SELECT FROM scholar_parses p WHERE p.scope='catalogue'
                      AND p.article_id=target.article_id AND p.attachment_key=target.article_id::text
                      AND p.id<>f.parse_id AND p.status IN ('staging','current')) THEN
            outcome := 'conflict'; RETURN NEXT; CONTINUE;
        END IF;

        SELECT p.* INTO saved FROM scholar_parses p
         WHERE p.scope='catalogue' AND p.id=f.parse_id FOR UPDATE;
        IF FOUND AND (saved.article_id<>target.article_id OR saved.status<>'current'
            OR saved.attachment_key<>target.article_id::text OR saved.source_sha256<>f.source_sha256
            OR NOT EXISTS (SELECT FROM scholar_parse_receipts r WHERE r.parse_id=f.parse_id
                AND r.library_id=target_library AND r.source_id=target.source_id
                AND r.source_revision=target.revision AND r.attachment_key=f.attachment_key
                AND r.version=f.version AND r.source_sha256=f.source_sha256 AND r.lease IS NULL)) THEN
            outcome := 'conflict'; RETURN NEXT; CONTINUE;
        END IF;
        SELECT p.* INTO original FROM scholar_parses p
         WHERE p.scope=legacy_scope AND p.id=f.parse_id FOR UPDATE;
        IF NOT FOUND THEN
            IF saved.id IS NOT NULL THEN outcome := 'already_moved'; END IF;
            RETURN NEXT; CONTINUE;
        END IF;
        IF (original.manager,original.library,original.parent_key,original.attachment_key,
            original.version,original.source_sha256,original.paper_id)
           IS DISTINCT FROM (source_manager,external_library,f.parent_key,f.attachment_key,
                             f.version,f.source_sha256,target.paper_id) THEN
            RETURN NEXT; CONTINUE;
        END IF;
        IF original.status<>'current' OR EXISTS (
            SELECT FROM scholar_parses p WHERE p.scope=legacy_scope AND p.paper_id=target.paper_id
            AND p.status='staging') THEN
            outcome := 'deferred'; RETURN NEXT; CONTINUE;
        END IF;
        IF EXISTS (SELECT FROM scholar_parses p WHERE p.scope=legacy_scope
                   AND p.paper_id=target.paper_id AND p.status='current' AND p.id<>f.parse_id) THEN
            outcome := 'ambiguous'; RETURN NEXT; CONTINUE;
        END IF;

        -- Complete indexed generations have one vector for every unit.
        SELECT count(*) INTO n_units FROM scholar_units u
         WHERE u.scope=legacy_scope AND u.parse_id=f.parse_id;
        IF n_units=0 OR original.receipt->>'status' IS DISTINCT FROM 'complete'
           OR NOT EXISTS (SELECT FROM scholar_generations g
                          WHERE g.scope=legacy_scope AND g.parse_id=f.parse_id)
           OR EXISTS (SELECT FROM scholar_generations g WHERE g.scope=legacy_scope
                      AND g.parse_id=f.parse_id AND (NOT g.ready OR g.lease IS NOT NULL
                        OR n_units<>(SELECT count(*) FROM scholar_vectors v
                                     WHERE (v.scope,v.parse_id,v.profile_id)
                                          =(g.scope,g.parse_id,g.profile_id)))) THEN
            outcome := 'deferred'; RETURN NEXT; CONTINUE;
        END IF;
        IF (original.receipt->>'page_count')::int NOT BETWEEN 1 AND 1000
           OR original.receipt->'errors' IS DISTINCT FROM '[]'::jsonb
           OR original.receipt->>'manifest_sha256' IS DISTINCT FROM (
                SELECT encode(sha256(string_agg(p.data,''::bytea ORDER BY p.part)),'hex')
                FROM scholar_parts p WHERE p.scope=legacy_scope AND p.parse_id=f.parse_id AND p.page=0)
           OR (SELECT count(*) FROM (
                SELECT page FROM scholar_parts p WHERE p.scope=legacy_scope AND p.parse_id=f.parse_id
                GROUP BY page HAVING min(part)=0 AND max(part)+1=count(*)
                   AND page BETWEEN 0 AND (original.receipt->>'page_count')::int
            ) pages) IS DISTINCT FROM (original.receipt->>'page_count')::int+1 THEN
            outcome := 'invalid'; RETURN NEXT; CONTINUE;
        END IF;

        IF saved.id IS NULL THEN
            IF operation='finalize' THEN
                outcome := 'missing_copy';
            ELSE
                PERFORM pg_temp.scholar_adopt_parse(target_library,target.item_id,f.parse_id,
                    f.doi,f.attachment_key,f.version,f.source_sha256,operation='copy');
                outcome := CASE WHEN operation='copy' THEN 'copied' ELSE 'moved' END;
            END IF;
        ELSIF saved.receipt<>original.receipt OR saved.created_at<>original.created_at THEN
            outcome := 'conflict';
        ELSIF operation<>'finalize' THEN
            outcome := 'already_copied';
        -- Compare every original artifact before retiring the old scope.
        ELSIF EXISTS (
            SELECT page,part,data FROM scholar_parts p WHERE p.scope=legacy_scope AND p.parse_id=f.parse_id
            EXCEPT SELECT page,part,data FROM scholar_parts p WHERE p.scope='catalogue' AND p.parse_id=f.parse_id)
        OR EXISTS (
            SELECT unit_id,kind,evidence,document FROM scholar_units u WHERE u.scope=legacy_scope AND u.parse_id=f.parse_id
            EXCEPT SELECT unit_id,kind,evidence,document FROM scholar_units u WHERE u.scope='catalogue' AND u.parse_id=f.parse_id)
        OR EXISTS (
            SELECT profile_id,profile,ready FROM scholar_generations g WHERE g.scope=legacy_scope AND g.parse_id=f.parse_id
            EXCEPT SELECT profile_id,profile,ready FROM scholar_generations g WHERE g.scope='catalogue' AND g.parse_id=f.parse_id)
        OR EXISTS (
            SELECT profile_id,unit_id,embedding FROM scholar_vectors v WHERE v.scope=legacy_scope AND v.parse_id=f.parse_id
            EXCEPT SELECT profile_id,unit_id,embedding FROM scholar_vectors v WHERE v.scope='catalogue' AND v.parse_id=f.parse_id)
        THEN
            outcome := 'conflict';
        ELSE
            DELETE FROM scholar_parses p WHERE p.scope=legacy_scope AND p.id=f.parse_id;
            outcome := 'finalized';
        END IF;
        RETURN NEXT;
    END LOOP;
END
$$;
