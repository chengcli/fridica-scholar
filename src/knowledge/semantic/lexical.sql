-- The stored GIN index uses the simple dictionary. Expand only the query,
-- keeping evidence eligibility and all statistics inside the selected library.
query_words AS MATERIALIZED (
    SELECT word, (ts_lexize('pg_catalog.english_stem', word))[1] AS stem
    FROM unnest(tsvector_to_array(to_tsvector('simple', $16))) AS w(word)
), query_shape AS (
    -- Preserve strict matching for identifiers, short phrases and very long
    -- inputs. Bound the number of independent index searches per request.
    SELECT count(*) BETWEEN 3 AND 24 AND count(stem)>0
           AND $11='bibcode' AND $16 ~ '[[:space:]]' AS expand
    FROM query_words
), lexical_terms AS MATERIALIZED (
    SELECT plainto_tsquery('simple', $16) AS q FROM query_shape WHERE NOT expand
    UNION
    SELECT CASE
        -- Only alphabetic stems that are actual prefixes can match inflected
        -- forms in the unstemmed index. Keep numbers and symbols literal.
        WHEN stem ~ '^[a-z]{4,}$' AND starts_with(word, stem)
            THEN to_tsquery('simple', stem || ':*')
        ELSE plainto_tsquery('simple', word)
    END FROM query_words, query_shape WHERE expand AND stem IS NOT NULL
), occurrences AS MATERIALIZED (
    -- Multiple manager entries can point at the same paper. Each term
    -- contributes only once, even if more than one source passed the filter.
    SELECT e.paper_id, NULL::uuid AS parse_id, NULL::text AS unit_id, t.q,
           max(ts_rank_cd(e.document,t.q,32)) AS strength
    FROM lexical_terms t JOIN eligible e ON e.document @@ t.q
    GROUP BY e.paper_id,t.q
    UNION ALL
    SELECT s.paper_id, s.parse_id, u.unit_id, t.q, ts_rank_cd(u.document,t.q,32)
    FROM lexical_terms t JOIN scholar_units u ON u.document @@ t.q
    JOIN sources s ON s.parse_id=u.parse_id
    WHERE u.scope=$3 AND u.kind <> 'article' AND ($13 OR u.kind <> 'style')
), weights AS (
    -- A long paper contributes at most once to each document frequency.
    SELECT q, 1.0 + ln((1.0 + (SELECT count(DISTINCT paper_id) FROM eligible))
                        / (1.0 + count(DISTINCT paper_id))) AS idf
    FROM occurrences GROUP BY q
), lexical AS (
    -- Require local corroboration within one metadata record or evidence
    -- region. A single common term cannot join unrelated parts of a paper.
    SELECT paper_id, parse_id, unit_id,
           sum(idf * (1.0 + strength)) * (1.0 + 0.25 * count(*))
             * CASE WHEN parse_id IS NULL THEN 1.5 ELSE 1.0 END AS relevance
    FROM occurrences JOIN weights USING(q)
    GROUP BY paper_id, parse_id, unit_id
    HAVING count(*) >= least(2, (SELECT count(*) FROM lexical_terms))
)
