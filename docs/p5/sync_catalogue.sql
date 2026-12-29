-- Opt-in, copy-only catch-up for ONE previously assigned trusted library.
-- Load adopt_library.sql, adopt_parse.sql and adopt_batch.sql in this session.
-- No ownership assignment, replacement, detachment or deletion is permitted.
CREATE OR REPLACE FUNCTION pg_temp.scholar_sync_catalogue(
    target_account uuid, source_manager text, external_library text, copy_limit int DEFAULT 10
) RETURNS TABLE(parse_id uuid, outcome text)
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    owner_row record;
    legacy_scope text;
    candidate record;
    existing scholar_sources%ROWTYPE;
    copied int := 0;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_class WHERE oid='scholar_parses'::regclass
                   AND relowner=current_user::regrole) THEN
        RAISE EXCEPTION 'Run adoption as the schema owner';
    END IF;
    IF copy_limit IS NULL OR copy_limit NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'Choose a copy limit between 1 and 100';
    END IF;
    -- Serialize runs for this one assignment. Do not fall back to another account.
    SELECT o.library_id,o.connection_id,l.default_profile_id INTO owner_row
      FROM scholar_legacy_ownership o JOIN scholar_libraries l ON o.library_id=l.id
     WHERE l.account_id=target_account AND o.manager=source_manager AND o.library=external_library
     FOR UPDATE OF o;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'No verified adoption for this account and manager library';
    END IF;
    legacy_scope := encode(sha256(convert_to(source_manager,'UTF8') || decode('00','hex')
                           || convert_to(external_library,'UTF8')),'hex');
    FOR candidate IN
        SELECT p.id AS parse_id,p.parent_key,p.version,p.source_sha256,p.attachment_key,
               a.doi,e.snapshot,e.version AS source_version
          FROM scholar_parses p
          JOIN scholar_external_items e ON (e.manager,e.library,e.key,e.paper_id)=
               (p.manager,p.library,p.parent_key,p.paper_id)
          JOIN scholar_articles a ON a.paper_id=p.paper_id AND a.doi=e.snapshot->>'doi'
         WHERE p.scope=legacy_scope AND p.status='current'
           AND (p.manager,p.library)=(source_manager,external_library)
           AND NOT EXISTS (SELECT FROM scholar_parses q WHERE q.scope='catalogue'
                           AND q.article_id=a.id AND q.status='current'
                           AND q.attachment_key=a.id::text)
         ORDER BY p.created_at,p.id
         FOR SHARE OF e
    LOOP
        parse_id := candidate.parse_id;
        IF owner_row.default_profile_id IS NOT NULL AND NOT EXISTS (
            SELECT FROM scholar_generations g WHERE g.scope=legacy_scope
             AND g.parse_id=candidate.parse_id AND g.profile_id=owner_row.default_profile_id
             AND g.ready
        ) THEN
            outcome := 'deferred'; RETURN NEXT; CONTINUE;
        END IF;
        -- Roll back a newly attached source as well if the index cannot be copied.
        BEGIN
            SELECT s.* INTO existing FROM scholar_sources s
             WHERE s.library_id=owner_row.library_id AND s.connection_id=owner_row.connection_id
               AND s.key=candidate.parent_key FOR SHARE;
            IF FOUND THEN
                IF existing.detached_at IS NOT NULL OR existing.version<>candidate.source_version
                   OR existing.snapshot IS DISTINCT FROM candidate.snapshot THEN
                    outcome := 'conflict'; RETURN NEXT; CONTINUE;
                END IF;
            ELSIF NOT pg_temp.scholar_attach_source(owner_row.library_id,owner_row.connection_id,
                                    source_manager,external_library,candidate.parent_key) THEN
                outcome := 'invalid'; RETURN NEXT; CONTINUE;
            END IF;
            SELECT b.outcome INTO STRICT outcome FROM pg_temp.scholar_adopt_batch(
                target_account,source_manager,external_library,
                jsonb_build_array(to_jsonb(candidate)-'snapshot'-'source_version'),'copy'
            ) b;
            IF outcome <> 'copied' THEN
                RAISE EXCEPTION USING ERRCODE='ZC001', MESSAGE='Skip incomplete transfer';
            END IF;
            copied := copied+1;
        EXCEPTION WHEN SQLSTATE 'ZC001' THEN
            NULL; -- Keep the reported outcome, discard all writes for this candidate.
        END;
        RETURN NEXT;
        EXIT WHEN copied>=copy_limit;
    END LOOP;
END
$$;
