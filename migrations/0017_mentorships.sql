-- Who trained whom. A mentorship links two profiles. Sources state it from
-- either side as a claim that names the other person. A name alone never
-- creates a row. Only a curator decision sets accepted or rejected.
LOCK TABLE scholar_entity_ids, scholar_profile_claims, scholar_profile_support
    IN SHARE ROW EXCLUSIVE MODE;
ALTER TABLE scholar_entity_ids DROP CONSTRAINT scholar_entity_ids_kind_check,
    ADD CHECK (kind IN ('paper','author','byline','article','journal','institution',
        'position','mentorship'));

-- 'mentor' names a person who trained the source's person. 'trainee' names a
-- person the source's person trained.
ALTER TABLE scholar_profile_claims DROP CONSTRAINT scholar_profile_claims_predicate_check,
    ADD CHECK (predicate IN ('position','presence','identifier','link','mentor','trainee'));
CREATE INDEX scholar_profile_claims_lineage ON scholar_profile_claims(snapshot_id)
    WHERE predicate IN ('mentor','trainee');

CREATE TABLE scholar_mentorships (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    mentor_id uuid NOT NULL REFERENCES scholar_authors,
    mentee_id uuid NOT NULL REFERENCES scholar_authors,
    kind text NOT NULL CHECK (kind IN ('doctoral_advisor','doctoral_coadvisor',
        'masters_advisor','undergraduate_advisor','postdoctoral_mentor')),
    -- The mentee's training position, when a curator named it. Otherwise the
    -- reader uses the mentee's only position of the matching kind.
    position_id uuid REFERENCES scholar_positions ON DELETE SET NULL,
    status text NOT NULL CHECK (status IN
        ('reported','corroborated','conflicting','accepted','rejected')),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    evidence text,
    decided_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (mentor_id <> mentee_id),
    CHECK (status NOT IN ('accepted','rejected')
        OR (coalesce(btrim(evidence),'') <> '' AND decided_at IS NOT NULL)),
    -- A rejected row keeps its key, so the same claim cannot return as new.
    UNIQUE (mentee_id, mentor_id, kind)
);
CREATE INDEX scholar_mentorships_by_mentor ON scholar_mentorships(mentor_id);
CREATE TRIGGER scholar_mentorship_id AFTER INSERT OR UPDATE OF id ON scholar_mentorships
    FOR EACH ROW EXECUTE FUNCTION scholar_reserve_id('mentorship');

-- A claim supports a position, an identifier or a mentorship.
ALTER TABLE scholar_profile_support
    ADD COLUMN mentorship_id uuid REFERENCES scholar_mentorships ON DELETE CASCADE,
    DROP CONSTRAINT scholar_profile_support_check,
    ADD CONSTRAINT scholar_profile_support_check CHECK (
        (position_id IS NOT NULL)::int + (id_scheme IS NOT NULL)::int
            + (mentorship_id IS NOT NULL)::int = 1);
CREATE UNIQUE INDEX scholar_profile_support_mentorship
    ON scholar_profile_support(claim_id, mentorship_id) WHERE mentorship_id IS NOT NULL;
CREATE INDEX scholar_profile_support_by_mentorship ON scholar_profile_support(mentorship_id);
