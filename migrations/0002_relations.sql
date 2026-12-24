ALTER TABLE scholar_affiliations
    ADD COLUMN department text,
    ADD COLUMN research_group text;

-- Exact names are a fallback only when neither institution has a ROR ID.
CREATE UNIQUE INDEX scholar_institution_without_ror
    ON scholar_institutions (name) WHERE ror IS NULL;

CREATE VIEW scholar_affiliation_records AS
SELECT a.*, i.name AS institution, i.ror
FROM scholar_affiliations a JOIN scholar_institutions i ON i.id=a.institution_id;
