-- Everything a curator needs to judge one person's facts: each source, the
-- current claims with their quotes, and which fact each claim supports.
WITH latest AS (
    SELECT DISTINCT ON (s.id) s.id AS source_id, n.id AS snapshot_id, n.retrieved_at
    FROM scholar_profile_sources s
    JOIN scholar_profile_snapshots n ON n.source_id = s.id
    WHERE s.author_id = $1
    ORDER BY s.id, n.retrieved_at DESC, n.id
), claims AS (
    SELECT c.id, c.predicate, c.value, c.quote, c.location, c.origin, c.labels,
           c.institution_id, s.id AS source_id, s.kind, s.locator, s.binding
    FROM latest l
    JOIN scholar_profile_claims c ON c.snapshot_id = l.snapshot_id
    JOIN scholar_profile_sources s ON s.id = l.source_id
), cited AS (
    SELECT c.*, u.position_id, u.id_scheme, u.id_value, u.role,
           jsonb_build_object('claim', c.id, 'role', u.role, 'predicate', c.predicate,
               'value', c.value, 'quote', c.quote, 'location', c.location,
               'origin', c.origin, 'labels', c.labels,
               'source', jsonb_build_object('id', c.source_id, 'kind', c.kind,
                                            'locator', c.locator)) AS item
    FROM claims c LEFT JOIN scholar_profile_support u ON u.claim_id = c.id
)
SELECT jsonb_build_object(
    'sources', (SELECT coalesce(jsonb_agg(jsonb_build_object('id', s.id, 'kind', s.kind,
            'locator', s.locator, 'origin', s.origin, 'access', s.access,
            'binding', s.binding, 'binding_evidence', s.binding_evidence,
            'state', s.state, 'revision', s.revision, 'checked_at', s.checked_at,
            'claims', (SELECT count(*) FROM claims c WHERE c.source_id = s.id))
            ORDER BY s.kind, s.locator), '[]')
        FROM scholar_profile_sources s WHERE s.author_id = $1),
    'positions', (SELECT coalesce(jsonb_agg(jsonb_build_object('id', p.id,
            'status', p.status, 'revision', p.revision,
            'claims', (SELECT coalesce(jsonb_agg(c.item ORDER BY c.role DESC, c.kind, c.id), '[]')
                       FROM cited c WHERE c.position_id = p.id))
            ORDER BY p.start_year NULLS LAST, p.id), '[]')
        FROM scholar_positions p WHERE p.author_id = $1),
    'identifiers', (SELECT coalesce(jsonb_agg(jsonb_build_object('scheme', i.scheme,
            'value', i.value, 'status', i.status, 'revision', i.revision,
            'claims', (SELECT coalesce(jsonb_agg(c.item ORDER BY c.kind, c.id), '[]')
                       FROM cited c WHERE c.id_scheme = i.scheme AND c.id_value = i.value))
            ORDER BY i.scheme, i.value), '[]')
        FROM scholar_person_ids i WHERE i.author_id = $1),
    -- A link is stated from either side, so its claims come from both people.
    'mentorships', (SELECT coalesce(jsonb_agg(jsonb_build_object('id', m.id,
            'mentor_id', m.mentor_id, 'mentee_id', m.mentee_id, 'kind', m.kind,
            'status', m.status, 'revision', m.revision,
            'claims', (SELECT coalesce(jsonb_agg(jsonb_build_object('claim', c.id,
                    'predicate', c.predicate, 'value', c.value, 'quote', c.quote,
                    'location', c.location, 'origin', c.origin,
                    'source', jsonb_build_object('id', s.id, 'kind', s.kind,
                        'locator', s.locator, 'author_id', s.author_id))
                    ORDER BY s.kind, c.id), '[]')
                FROM scholar_profile_support u
                JOIN scholar_profile_claims c ON c.id = u.claim_id
                JOIN scholar_profile_snapshots n ON n.id = c.snapshot_id
                JOIN scholar_profile_sources s ON s.id = n.source_id
                WHERE u.mentorship_id = m.id))
            ORDER BY m.kind, m.id), '[]')
        FROM scholar_mentorships m WHERE m.mentor_id = $1 OR m.mentee_id = $1),
    -- Statements that support no fact: an unbound source, an undated role that
    -- fits several positions, or an identifier that names someone else.
    'unused', (SELECT coalesce(jsonb_agg(c.item - 'role' || jsonb_build_object(
                'binding', c.binding) ORDER BY c.kind, c.id), '[]')
        FROM cited c WHERE c.role IS NULL AND c.predicate <> 'link'))
