-- Use the same membership, scope and revision checks for full documents
-- as for search. A ready older profile may still reference its own pages.
-- The uploader must also read its staged parts to validate an upload.
-- The leased worker exception remains in the policy from migration 0011.
CREATE OR REPLACE FUNCTION scholar_can_read_pages(target_parse uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    SELECT EXISTS (
        SELECT FROM scholar_library_parses p
        WHERE p.library_id=scholar_current_library() AND p.parse_id=target_parse
    ) OR EXISTS (
        SELECT FROM scholar_parse_receipts r JOIN scholar_parse_slots j USING(parse_id)
        WHERE r.parse_id=target_parse AND r.library_id=scholar_current_library()
          AND r.lease IS NOT NULL AND j.expires_at>statement_timestamp()
    )
$$;
