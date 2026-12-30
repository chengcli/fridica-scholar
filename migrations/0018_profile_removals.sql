-- A removed profile. What was collected about the person's career is deleted
-- and this row stops a later run, source or decision from building it again.
-- Confirmed authorships are records of the papers and stay.
CREATE TABLE scholar_profile_removals (
    author_id uuid PRIMARY KEY REFERENCES scholar_authors,
    evidence text NOT NULL CHECK (btrim(evidence) <> ''),
    actor text NOT NULL CHECK (btrim(actor) <> ''),
    removed_at timestamptz NOT NULL DEFAULT now()
);
