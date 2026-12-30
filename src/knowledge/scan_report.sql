-- Re-resolve identifiers at read time. Imports and corrections take effect
-- without a second provider scan or mutation of the original observations.
WITH run AS (
  SELECT * FROM scholar_discovery_runs WHERE id=$1
), coverage AS (
  SELECT count(*) AS checked,
    count(*) FILTER (WHERE outcome='complete') AS completed,
    count(*) FILTER (WHERE outcome='complete' AND records=0) AS empty,
    count(*) FILTER (WHERE outcome='partial') AS partial,
    count(*) FILTER (WHERE outcome='skipped') AS skipped
  FROM scholar_discovery_pages WHERE run_id=$1 AND operation='references'
), observations AS (
  SELECT o.* FROM scholar_reference_observations o
  JOIN scholar_discovery_pages p ON p.id=o.page_id WHERE p.run_id=$1
), candidates AS (
  SELECT o.scheme,o.identifier,count(DISTINCT o.citing) AS support,
    jsonb_agg(jsonb_build_object('citing',o.citing,'position',o.position,'page',o.page_id)
        ORDER BY o.citing) AS sources,
    (array_agg(o.record ORDER BY o.citing))[1] AS record
  FROM observations o GROUP BY o.scheme,o.identifier
), ids AS (
  SELECT DISTINCT o.scheme,o.identifier,x.k,x.v
  FROM observations o CROSS JOIN LATERAL (VALUES
      ('doi',o.record->>'doi'), ('arxiv',o.record->>'arxiv_id'),
      ('bibcode',o.record->>'bibcode'), ('openalex',o.record->>'openalex_id')
  ) x(k,v) WHERE x.v IS NOT NULL
), targets AS (
  SELECT x.scheme,x.identifier,
      (array_agg(DISTINCT i.paper_id) FILTER (WHERE i.paper_id IS NOT NULL))[1] AS target,
      count(DISTINCT i.paper_id)>1 OR count(DISTINCT (x.k,x.v))>count(DISTINCT x.k) AS conflict
  FROM ids x LEFT JOIN scholar_paper_ids i ON (i.scheme,i.value)=(x.k,x.v)
  GROUP BY x.scheme,x.identifier
), ranked AS (
  SELECT c.*,t.target,
    CASE WHEN t.conflict OR EXISTS (
       SELECT FROM ids x JOIN scholar_paper_ids i ON i.paper_id=t.target AND i.scheme=x.k
       WHERE (x.scheme,x.identifier)=(c.scheme,c.identifier) AND i.value<>x.v
    ) OR EXISTS (
       SELECT FROM observations o WHERE (o.scheme,o.identifier)=(c.scheme,c.identifier) AND o.citing=t.target
    ) THEN 'conflict'
    WHEN t.target IS NULL THEN 'missing'
    WHEN p.year IS NULL AND coalesce(r.options->>'year_from',r.options->>'year_to') IS NOT NULL THEN 'undated'
    WHEN p.year < (r.options->>'year_from')::int OR p.year > (r.options->>'year_to')::int THEN 'outside_years'
    WHEN a.author_id IS NULL THEN 'unconfirmed'
    ELSE 'confirmed' END AS resolution
  FROM candidates c JOIN targets t USING(scheme,identifier)
  CROSS JOIN run r LEFT JOIN scholar_papers p ON p.id=t.target
  LEFT JOIN scholar_authorships a ON a.paper_id=t.target AND a.author_id=r.author_id AND a.status='confirmed'
)
SELECT jsonb_build_object(
  'id',r.id,'author_id',r.author_id,'options',r.options,'state',r.state,'reason',r.reason,
  'coverage',(SELECT jsonb_build_object(
      'completed',completed,'empty',empty,'partial',partial,'skipped',skipped,
      'failed',failed,'unscanned',r.seed_count-checked-failed)
    FROM coverage CROSS JOIN LATERAL (SELECT CASE WHEN r.checkpoint->>'cursor' IS NULL AND
      (r.checkpoint->>'failures')::int>0 THEN 1 ELSE 0 END AS failed) f),
  'requests',r.requests,'retry_at',r.retry_at,'expires_at',r.expires_at,
  'step',(r.checkpoint->>'seed')::int+(r.checkpoint->>'pages')::int,
  'pages',coalesce((SELECT jsonb_agg(jsonb_build_object(
      'operation',operation,'subject',subject_id,'records',records,'outcome',outcome,
      'observed_at',observed_at,'id',id) ORDER BY observed_at,id)
    FROM scholar_discovery_pages WHERE run_id=r.id),'[]'),
  'references',coalesce((SELECT jsonb_agg(jsonb_build_object(
      'scheme',scheme,'identifier',identifier,'paper_id',CASE WHEN resolution<>'conflict' THEN target END,
      'resolution',resolution,'support',support,'record',record,'sources',(
        SELECT jsonb_agg(src || jsonb_build_object('citation_confirmed',resolution<>'conflict' AND EXISTS(
            SELECT FROM scholar_citations WHERE citing=(src->>'citing')::uuid AND cited=target)) ORDER BY src->>'citing')
        FROM jsonb_array_elements(sources) src))
      ORDER BY support DESC,scheme,identifier) FROM ranked),'[]')
) FROM run r
