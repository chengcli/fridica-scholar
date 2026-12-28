-- The article UUID is the catalogue's default processing scope. A library
-- UUID pins a private copy. Explicit groups retain their existing scopes.
-- Do not silently publish private content from a pre-upgrade installation.
ALTER TABLE scholar_content_grants
    DROP CONSTRAINT scholar_content_grants_check,
    ADD CONSTRAINT reserved_article_scope CHECK (reuse_scope <> article_id);

INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope)
SELECT l.id,p.article_id,l.id
FROM scholar_parses p JOIN scholar_libraries l ON p.attachment_key=l.id::text
WHERE p.scope='catalogue'
UNION
SELECT l.id,j.article_id,l.id
FROM scholar_parse_slots j JOIN scholar_libraries l ON j.reuse_scope=l.id
ON CONFLICT (library_id,article_id) DO NOTHING;

-- A revoked or expired override must not implicitly rejoin the shared index.
CREATE OR REPLACE VIEW scholar_library_scopes WITH (security_invoker=true) AS
    SELECT i.library_id, i.id AS item_id, i.article_id,l.default_profile_id,
           CASE WHEN g.library_id IS NULL THEN i.article_id
                WHEN g.revoked_at IS NULL AND (g.expires_at IS NULL OR g.expires_at > statement_timestamp())
                  THEN g.reuse_scope
                ELSE i.library_id END AS reuse_scope,
           CASE WHEN g.revoked_at IS NULL AND (g.expires_at IS NULL OR g.expires_at > statement_timestamp())
                THEN coalesce(g.can_upload,true) ELSE true END AS can_upload
      FROM scholar_library_items i JOIN scholar_libraries l ON l.id=i.library_id
      LEFT JOIN scholar_content_grants g ON (g.library_id,g.article_id)=(i.library_id,i.article_id)
     WHERE i.removed_at IS NULL AND i.article_id IS NOT NULL AND
         (i.library_id = scholar_current_library()
          OR current_setting('scholar.content_worker',true)='on');

-- Automatic reuse grants search evidence, not the original manifest, file
-- digest or rendered pages. Explicit groups keep their existing permissions.
-- Callers also check membership and publication via scholar_library_parses.
CREATE FUNCTION scholar_can_read_pages(target_parse uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    SELECT EXISTS (
        SELECT FROM scholar_parses p
        WHERE p.scope='catalogue' AND p.id=target_parse AND (
            p.attachment_key <> p.article_id::text OR EXISTS (
                SELECT FROM scholar_parse_receipts r
                 WHERE r.parse_id=p.id AND r.library_id=scholar_current_library()
            )
        )
    )
$$;

CREATE POLICY protect_catalogue_pages ON scholar_parts AS RESTRICTIVE FOR SELECT USING (
    scope <> 'catalogue' OR current_setting('scholar.content_worker',true)='on'
    OR scholar_can_read_pages(parse_id)
);
