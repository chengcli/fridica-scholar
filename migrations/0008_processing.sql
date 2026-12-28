-- Catalogue assets outlive the original reference-manager attachment.
ALTER TABLE scholar_parses
    DROP CONSTRAINT scholar_parses_manager_library_parent_key_fkey,
    ALTER COLUMN paper_id DROP NOT NULL,
    ADD COLUMN article_id uuid REFERENCES scholar_articles,
    ADD CHECK (CASE WHEN scope='catalogue' THEN
        article_id IS NOT NULL AND paper_id IS NULL AND parent_key=article_id::text
        AND manager='scholar' AND library='catalogue'
        ELSE paper_id IS NOT NULL AND article_id IS NULL END);
CREATE INDEX scholar_article_parses ON scholar_parses(article_id,attachment_key,status)
    WHERE scope='catalogue';

-- Account-wide target for clients such as the Zotero availability preview.
ALTER TABLE scholar_libraries ADD COLUMN default_profile_id text
    CHECK (default_profile_id ~ '^[0-9a-f]{64}$');

-- Only the database owner manages sharing. A grant explicitly names both
-- the article and its authorized group. An ungranted article stays private.
CREATE TABLE scholar_content_grants (
    library_id uuid NOT NULL REFERENCES scholar_libraries,
    article_id uuid NOT NULL REFERENCES scholar_articles,
    reuse_scope uuid NOT NULL CHECK (reuse_scope <> library_id),
    can_upload boolean NOT NULL DEFAULT true,
    expires_at timestamptz,
    revoked_at timestamptz,
    PRIMARY KEY(library_id,article_id)
);
ALTER TABLE scholar_content_grants ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_grants ON scholar_content_grants FOR SELECT USING (
    library_id = scholar_current_library()
    OR current_setting('scholar.content_worker', true)='on'
);

-- The worker checks that an eligible consumer remains at claim time and
-- before serving any part, accepting vectors or publishing a generation.
CREATE POLICY processing_consumers ON scholar_library_items FOR SELECT USING (
    current_setting('scholar.content_worker', true)='on'
);
CREATE VIEW scholar_library_scopes WITH (security_invoker=true) AS
    SELECT i.library_id, i.id AS item_id, i.article_id,l.default_profile_id,
           coalesce(g.reuse_scope,i.library_id) AS reuse_scope,
           coalesce(g.can_upload,true) AS can_upload
      FROM scholar_library_items i JOIN scholar_libraries l ON l.id=i.library_id
      LEFT JOIN scholar_content_grants g ON (g.library_id,g.article_id)=(i.library_id,i.article_id)
         AND g.revoked_at IS NULL AND (g.expires_at IS NULL OR g.expires_at > statement_timestamp())
     WHERE i.removed_at IS NULL AND i.article_id IS NOT NULL AND
         (i.library_id = scholar_current_library()
          OR current_setting('scholar.content_worker',true)='on');

-- The shared slot contains no manager keys or private file details. Each
-- accepted parse retains a private receipt for its own submitting source.
CREATE TABLE scholar_parse_slots (
    article_id uuid NOT NULL REFERENCES scholar_articles,
    reuse_scope uuid NOT NULL,
    parse_id uuid NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY(article_id,reuse_scope)
);
CREATE TABLE scholar_parse_receipts (
    parse_id uuid PRIMARY KEY,
    lease uuid UNIQUE,
    -- Only temporary receipts follow a slot through timeout/reassignment.
    active_slot uuid GENERATED ALWAYS AS
        (CASE WHEN lease IS NOT NULL THEN parse_id END) STORED
        REFERENCES scholar_parse_slots(parse_id) ON DELETE CASCADE,
    library_id uuid NOT NULL REFERENCES scholar_libraries,
    source_id uuid NOT NULL,
    FOREIGN KEY (library_id,source_id) REFERENCES scholar_sources(library_id,id),
    source_revision bigint NOT NULL,
    attachment_key text NOT NULL,
    version bigint NOT NULL CHECK (version >= 0),
    source_sha256 text NOT NULL,
    profile_id text
);
ALTER TABLE scholar_parse_receipts ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_receipts ON scholar_parse_receipts USING (
    library_id = scholar_current_library()
);
ALTER TABLE scholar_parse_slots ENABLE ROW LEVEL SECURITY;
CREATE POLICY visible_slots ON scholar_parse_slots USING (
    EXISTS (SELECT FROM scholar_library_scopes i WHERE
      (i.article_id,i.reuse_scope)=(scholar_parse_slots.article_id,scholar_parse_slots.reuse_scope))
) WITH CHECK (
    EXISTS (SELECT FROM scholar_library_scopes i WHERE i.can_upload AND
      (i.article_id,i.reuse_scope)=(scholar_parse_slots.article_id,scholar_parse_slots.reuse_scope))
);

-- Retain the scope check from 0004. Additionally require an active
-- membership for every catalogue parse and each of its derived rows.
CREATE POLICY catalogue_scope ON scholar_parses AS RESTRICTIVE USING (
    scope <> 'catalogue' OR EXISTS (
        SELECT FROM scholar_library_scopes i
         WHERE i.article_id=scholar_parses.article_id AND i.reuse_scope::text=scholar_parses.attachment_key
    )
);
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['scholar_parts','scholar_units','scholar_generations','scholar_vectors'] LOOP
        EXECUTE format('CREATE POLICY catalogue_scope ON %I AS RESTRICTIVE USING (
            scope <> ''catalogue'' OR EXISTS (SELECT FROM scholar_parses p
               WHERE p.scope=''catalogue'' AND p.id=%I.parse_id))',t,t);
    END LOOP;
END $$;

-- A NULL profile is the current lexical parse. Vector readers keep the
-- previous ready generation until a replacement for their exact profile
-- commits. Versions increase under the exclusive per-article slot.
CREATE VIEW scholar_library_parses WITH (security_invoker=true) AS
    SELECT i.library_id,i.item_id,i.article_id,p.id AS parse_id,NULL::text AS profile_id
      FROM scholar_library_scopes i JOIN scholar_parses p
        ON p.article_id=i.article_id AND p.attachment_key=i.reuse_scope::text
     WHERE p.scope='catalogue' AND p.status='current'
    UNION ALL
    (SELECT DISTINCT ON (i.library_id,i.item_id,g.profile_id)
           i.library_id,i.item_id,i.article_id,p.id AS parse_id,g.profile_id
      FROM scholar_library_scopes i JOIN scholar_parses p
        ON p.article_id=i.article_id AND p.attachment_key=i.reuse_scope::text
      JOIN scholar_generations g ON (g.scope,g.parse_id)=(p.scope,p.id)
     WHERE p.scope='catalogue' AND p.status IN ('current','retired') AND g.ready
     ORDER BY i.library_id,i.item_id,g.profile_id,p.version DESC);
