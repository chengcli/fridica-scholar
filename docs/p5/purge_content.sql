-- Operator only, after the retention period, with API and workers stopped.
-- Delete one edition's derived content in one explicitly named reuse scope.
-- Active grants, private memberships and unexpired attempts prevent purging.
CREATE OR REPLACE FUNCTION pg_temp.scholar_purge_content(
    target_article uuid, target_scope uuid
) RETURNS bigint LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    affected bigint;
BEGIN
    IF NOT EXISTS (SELECT FROM pg_class WHERE oid='scholar_parses'::regclass
                   AND relowner=current_user::regrole) THEN
        RAISE EXCEPTION 'Run content purge as the schema owner';
    END IF;
    LOCK TABLE scholar_library_items, scholar_content_grants, scholar_parse_slots,
        scholar_parses, scholar_generations IN SHARE ROW EXCLUSIVE MODE;
    IF EXISTS (SELECT FROM scholar_library_items WHERE (library_id=target_scope OR target_scope=target_article)
               AND article_id=target_article AND removed_at IS NULL)
       OR EXISTS (SELECT FROM scholar_content_grants WHERE reuse_scope=target_scope
                  AND article_id=target_article AND revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at>now()))
       OR EXISTS (SELECT FROM scholar_parse_slots WHERE article_id=target_article
                  AND reuse_scope=target_scope AND expires_at>now())
       OR EXISTS (SELECT FROM scholar_generations g JOIN scholar_parses p
                  ON g.scope=p.scope AND g.parse_id=p.id
                  WHERE p.scope='catalogue' AND p.article_id=target_article
                  AND p.attachment_key=target_scope::text AND g.expires_at>now()) THEN
        RAISE EXCEPTION 'Content is still authorized or leased';
    END IF;
    DELETE FROM scholar_parse_slots WHERE article_id=target_article AND reuse_scope=target_scope;
    DELETE FROM scholar_parse_receipts r USING scholar_parses p
        WHERE p.scope='catalogue' AND p.id=r.parse_id AND p.article_id=target_article
        AND p.attachment_key=target_scope::text;
    DELETE FROM scholar_parses WHERE scope='catalogue' AND article_id=target_article
        AND attachment_key=target_scope::text;
    GET DIAGNOSTICS affected=ROW_COUNT;
    RETURN affected;
END
$$;
