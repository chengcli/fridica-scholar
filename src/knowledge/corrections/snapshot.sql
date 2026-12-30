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
    -- Read the curator's own rows. The affiliation view also lists accepted positions.
    'affiliations', ARRAY(SELECT to_jsonb(f) FROM (
                              SELECT a.*, i.name AS institution, i.ror FROM scholar_affiliations a
                              JOIN scholar_institutions i ON i.id=a.institution_id) f
                          WHERE author_id=ANY($1) ORDER BY author_id,institution_id,start_year),
    'career', ARRAY(SELECT jsonb_build_object('key',p.id,'author_id',p.author_id,
                        'revision',p.revision,'unique',jsonb_build_array(p.institution_id,p.kind,
                            lower(coalesce(p.title,'')),coalesce(p.start_year,0)))
                    FROM scholar_positions p WHERE author_id=ANY($1) ORDER BY p.id),
    'identifiers', ARRAY(SELECT jsonb_build_object('key',jsonb_build_array(scheme,value),
                             'author_id',author_id,'revision',revision,'unique',NULL)
                         FROM scholar_person_ids WHERE author_id=ANY($1) ORDER BY scheme,value),
    'sources', ARRAY(SELECT jsonb_build_object('key',id,'author_id',author_id,
                         'revision',revision,'unique',jsonb_build_array(locator))
                     FROM scholar_profile_sources WHERE author_id=ANY($1) ORDER BY id),
    'gaps', ARRAY(SELECT jsonb_build_object('key',id,'author_id',author_id,
                      'revision',0,'unique',jsonb_build_array(paper_id))
                  FROM scholar_corpus_gaps WHERE author_id=ANY($1) ORDER BY id),
    'lineage', ARRAY(SELECT jsonb_build_object('key',id,'mentor_id',mentor_id,
                         'mentee_id',mentee_id,'kind',kind,'rejected',status='rejected',
                         'position_id',position_id,'revision',revision)
                     FROM scholar_mentorships
                     WHERE mentor_id=ANY($1) OR mentee_id=ANY($1) ORDER BY id),
    'editions', ARRAY(SELECT to_jsonb(v) || jsonb_build_object('doi',a.doi,'revision',a.revision,
                           'paper_id',a.paper_id)
                      FROM scholar_article_authors v JOIN scholar_articles a ON a.id=v.article_id
                      WHERE author_id=ANY($1) ORDER BY article_id,ordinal),
    'hints', ARRAY(SELECT to_jsonb(h) FROM scholar_discovery_hints h
                   WHERE author_id=ANY($1) ORDER BY author_id)
)
