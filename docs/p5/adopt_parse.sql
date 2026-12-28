-- Load in a schema owner's session with ingestion and workers stopped.
-- Call once for each independently verified file in a transaction.
-- pg_temp keeps this operator-only helper out of the service API.
-- The batch helper uses retain_legacy during a staged cutover.
CREATE OR REPLACE FUNCTION pg_temp.scholar_adopt_parse(
    target_library uuid, target_item uuid, original_parse uuid,
    expected_doi text, expected_attachment text, expected_version bigint,
    expected_sha256 text, retain_legacy boolean DEFAULT false
) RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    old_parse scholar_parses%ROWTYPE;
    source_row scholar_sources%ROWTYPE;
    article uuid;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_class WHERE oid='scholar_parses'::regclass
                   AND relowner=current_user::regrole) THEN
        RAISE EXCEPTION 'Run adoption as the schema owner';
    END IF;
    SELECT p.* INTO STRICT old_parse
      FROM scholar_parses p JOIN scholar_external_items e
        ON (p.manager,p.library,p.parent_key,p.paper_id)=(e.manager,e.library,e.key,e.paper_id)
      JOIN scholar_paper_ids d ON d.paper_id=p.paper_id AND d.scheme='doi'
     WHERE p.id=original_parse AND p.scope<>'catalogue' AND p.status='current'
       AND d.value=expected_doi AND e.snapshot->>'doi'=expected_doi
       AND p.attachment_key=expected_attachment AND p.version=expected_version
       AND p.source_sha256=expected_sha256
     FOR UPDATE OF p,e,d;
    SELECT a.id INTO STRICT article
      FROM scholar_library_items i JOIN scholar_articles a ON a.id=i.article_id
     WHERE i.library_id=target_library AND i.id=target_item AND i.removed_at IS NULL
       AND a.doi=expected_doi AND a.paper_id=old_parse.paper_id
     FOR UPDATE OF i;
    SELECT s.* INTO STRICT source_row FROM scholar_sources s
      JOIN scholar_legacy_ownership o
        ON (o.library_id,o.connection_id,o.manager,o.library)=
           (s.library_id,s.connection_id,s.manager,s.library)
     WHERE s.library_id=target_library AND s.item_id=target_item AND s.detached_at IS NULL
       AND (s.manager,s.library,s.key)=(old_parse.manager,old_parse.library,old_parse.parent_key)
     FOR UPDATE OF s;

    IF EXISTS (SELECT FROM scholar_content_grants g WHERE g.article_id=article
               AND (g.library_id=target_library OR g.reuse_scope=target_library))
       OR EXISTS (SELECT FROM scholar_parse_slots j WHERE j.article_id=article AND j.reuse_scope IN (target_library,article))
       OR EXISTS (SELECT FROM scholar_generations g WHERE g.scope=old_parse.scope
                  AND g.parse_id=original_parse AND NOT g.ready) THEN
        RAISE EXCEPTION 'Resolve content grants, reservations and unfinished indexing before adoption';
    END IF;

    -- Copy exact stored bytes and vectors, retaining every parse and profile ID.
    -- A conflicting current destination aborts the entire operation.
    INSERT INTO scholar_parses(scope,id,manager,library,parent_key,attachment_key,
        version,article_id,source_sha256,receipt,status,created_at)
    VALUES ('catalogue',original_parse,'scholar','catalogue',article::text,article::text,
        1,article,old_parse.source_sha256,old_parse.receipt,'current',old_parse.created_at);
    INSERT INTO scholar_parts(scope,parse_id,page,part,data)
        SELECT 'catalogue',parse_id,page,part,data FROM scholar_parts
        WHERE scope=old_parse.scope AND parse_id=original_parse;
    INSERT INTO scholar_units(scope,parse_id,unit_id,kind,evidence,document)
        SELECT 'catalogue',parse_id,unit_id,kind,evidence,document FROM scholar_units
        WHERE scope=old_parse.scope AND parse_id=original_parse;
    INSERT INTO scholar_generations(scope,parse_id,profile_id,profile,ready)
        SELECT 'catalogue',parse_id,profile_id,profile,ready FROM scholar_generations
        WHERE scope=old_parse.scope AND parse_id=original_parse;
    INSERT INTO scholar_vectors(scope,parse_id,profile_id,unit_id,embedding)
        SELECT 'catalogue',parse_id,profile_id,unit_id,embedding FROM scholar_vectors
        WHERE scope=old_parse.scope AND parse_id=original_parse;
    INSERT INTO scholar_parse_receipts(parse_id,library_id,source_id,
        source_revision,attachment_key,version,source_sha256)
    VALUES (original_parse,target_library,source_row.id,source_row.revision,
        old_parse.attachment_key,old_parse.version,old_parse.source_sha256);
    IF NOT retain_legacy THEN
        DELETE FROM scholar_parses WHERE scope=old_parse.scope AND id=original_parse;
    END IF;
    RETURN original_parse;
END
$$;
