-- Schema owner only. Run in a transaction with uploads and workers stopped.
-- Supply the library whose previously private search indexes may be shared.
-- No source, lease, profile, artifact, parse UUID or vector is copied.
CREATE OR REPLACE FUNCTION pg_temp.scholar_publish_indexes(owner_library uuid)
RETURNS TABLE(article_id uuid, parse_id uuid)
LANGUAGE plpgsql SECURITY INVOKER
SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_class WHERE oid='scholar_parses'::regclass
                    AND relowner=current_user::regrole) THEN
        RAISE EXCEPTION 'Run index publication as the schema owner';
    END IF;
    LOCK TABLE scholar_library_items, scholar_content_grants, scholar_parse_slots,
        scholar_parses, scholar_generations IN SHARE ROW EXCLUSIVE MODE;
    RETURN QUERY
    WITH published AS (
        UPDATE scholar_parses p SET attachment_key=p.article_id::text
        FROM scholar_content_grants g, scholar_library_items i, scholar_parse_receipts r
        WHERE p.scope='catalogue' AND p.status='current' AND p.attachment_key=owner_library::text
          AND (i.library_id,i.article_id)=(owner_library,p.article_id) AND i.removed_at IS NULL
          AND (g.library_id,g.article_id,g.reuse_scope)=(owner_library,p.article_id,owner_library)
          AND g.can_upload AND g.revoked_at IS NULL AND g.expires_at IS NULL
          AND r.parse_id=p.id AND r.library_id=owner_library AND r.lease IS NULL
          AND r.source_sha256=p.source_sha256
          AND EXISTS (SELECT FROM scholar_generations v WHERE v.scope=p.scope
                      AND v.parse_id=p.id AND v.ready)
          AND NOT EXISTS (SELECT FROM scholar_generations v WHERE v.scope=p.scope
                          AND v.parse_id=p.id AND (NOT v.ready OR v.lease IS NOT NULL))
          AND NOT EXISTS (SELECT FROM scholar_content_grants h WHERE h.article_id=p.article_id
                          AND h.reuse_scope=owner_library AND h.library_id<>owner_library)
          AND NOT EXISTS (SELECT FROM scholar_parse_slots j WHERE j.article_id=p.article_id
                          AND j.reuse_scope IN (owner_library,p.article_id))
          AND NOT EXISTS (SELECT FROM scholar_parses q WHERE q.scope='catalogue'
                          AND q.article_id=p.article_id AND (q.attachment_key=p.article_id::text
                          OR (q.attachment_key=owner_library::text AND q.status='staging')))
        RETURNING p.article_id,p.id
    )
    DELETE FROM scholar_content_grants g USING published p
    WHERE g.library_id=owner_library AND g.article_id=p.article_id
    RETURNING p.article_id,p.id;
END
$$;
