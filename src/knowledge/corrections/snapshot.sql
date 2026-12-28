-- Curator workspace only. Include unassigned and competing positions on
-- reviewed papers so a changed source cannot silently invalidate a preview.
WITH decisions AS MATERIALIZED (
    SELECT * FROM scholar_authorships WHERE author_id=ANY($1)
), works AS (
    SELECT DISTINCT paper_id FROM decisions
)
SELECT jsonb_build_object(
    'profiles', ARRAY(SELECT to_jsonb(a) - 'created_at' FROM scholar_authors a
                      WHERE id=ANY($1) ORDER BY id),
    'decisions', ARRAY(SELECT to_jsonb(d) FROM decisions d ORDER BY paper_id,author_id),
    'positions', ARRAY(SELECT to_jsonb(b) - 'retired_at' FROM scholar_byline_entries b
                       JOIN works w USING (paper_id) WHERE retired_at IS NULL
                       ORDER BY paper_id,source COLLATE "C",position),
    'papers', ARRAY(SELECT jsonb_build_object('id',p.id,'title',p.title,'year',p.year,
                         'identifiers',(SELECT jsonb_object_agg(scheme,value)
                                        FROM scholar_paper_ids WHERE paper_id=p.id))
                    FROM scholar_papers p JOIN works ON p.id=works.paper_id ORDER BY p.id),
    'affiliations', ARRAY(SELECT to_jsonb(f) FROM scholar_affiliation_records f
                          WHERE author_id=ANY($1) ORDER BY author_id,institution_id,start_year),
    'editions', ARRAY(SELECT to_jsonb(v) || jsonb_build_object('doi',a.doi,'revision',a.revision,
                           'paper_id',a.paper_id)
                      FROM scholar_article_authors v JOIN scholar_articles a ON a.id=v.article_id
                      WHERE author_id=ANY($1) ORDER BY article_id,ordinal),
    'hints', ARRAY(SELECT to_jsonb(h) FROM scholar_discovery_hints h
                   WHERE author_id=ANY($1) ORDER BY author_id)
)
