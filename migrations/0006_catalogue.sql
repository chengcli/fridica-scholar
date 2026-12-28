-- A work may have several DOI-bearing editions. Reserve an empty article on
-- first encounter. Only a catalogue decision can publish bibliographic facts.
LOCK TABLE scholar_paper_ids, scholar_events IN SHARE ROW EXCLUSIVE MODE;
ALTER TABLE scholar_entity_ids DROP CONSTRAINT scholar_entity_ids_kind_check,
    ADD CHECK (kind IN ('paper','author','byline','article','journal'));

CREATE TABLE scholar_journals (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    issn_l text NOT NULL UNIQUE,
    title text NOT NULL CHECK (btrim(title) <> ''),
    publisher text
);
CREATE TRIGGER scholar_journal_id AFTER INSERT OR UPDATE OF id ON scholar_journals
    FOR EACH ROW EXECUTE FUNCTION scholar_reserve_id('journal');

-- ISSN-L itself can be a print or online ISSN. Use the same unique namespace.
CREATE TABLE scholar_journal_issns (
    issn text PRIMARY KEY CHECK (issn ~ '^[0-9]{4}-[0-9]{3}[0-9X]$'),
    journal_id uuid NOT NULL REFERENCES scholar_journals,
    UNIQUE (journal_id,issn)
);
ALTER TABLE scholar_journals ADD FOREIGN KEY (id,issn_l)
    REFERENCES scholar_journal_issns(journal_id,issn) DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE scholar_articles (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    doi text NOT NULL UNIQUE CHECK (doi ~ '^10[.][0-9]{4,9}/[^[:space:][:cntrl:]]+$'
        AND doi !~ '[A-Z]' AND octet_length(doi) <= 2048),
    paper_id uuid REFERENCES scholar_papers,
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    title text CHECK (btrim(title) <> ''),
    year integer CHECK (year BETWEEN 1 AND 9999),
    journal_id uuid REFERENCES scholar_journals,
    -- The title and publisher printed at publication may change over time.
    journal_title text,
    publisher text,
    preprint_id uuid REFERENCES scholar_articles CHECK (preprint_id <> id),
    CHECK ((revision = 0) = (title IS NULL))
);
CREATE INDEX scholar_articles_by_work ON scholar_articles(paper_id);
CREATE INDEX scholar_articles_by_journal ON scholar_articles(journal_id);
CREATE INDEX scholar_publications_by_preprint ON scholar_articles(preprint_id);
CREATE TRIGGER scholar_article_id AFTER INSERT OR UPDATE OF id ON scholar_articles
    FOR EACH ROW EXECUTE FUNCTION scholar_reserve_id('article');

CREATE TABLE scholar_article_authors (
    article_id uuid NOT NULL REFERENCES scholar_articles,
    author_id uuid NOT NULL REFERENCES scholar_authors,
    verified_orcid text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal > 0),
    PRIMARY KEY (article_id,author_id),
    UNIQUE (article_id,ordinal)
);
CREATE TABLE scholar_article_citations (
    citing uuid NOT NULL REFERENCES scholar_articles,
    cited uuid NOT NULL REFERENCES scholar_articles,
    CHECK (citing <> cited),
    PRIMARY KEY (citing,cited)
);

-- Never guess a DOI from a bare arXiv ID. Recover a superseded preprint only
-- when the work and an explicit normalized DOI in its history agree.
INSERT INTO scholar_articles(paper_id,doi)
    SELECT paper_id,value FROM scholar_paper_ids WHERE scheme='doi'
    UNION
    SELECT e.entity_id,e.details->>'doi' FROM scholar_events e
        JOIN scholar_paper_ids i ON i.paper_id=e.entity_id AND i.scheme='arxiv'
        WHERE e.action IN ('paper.created','paper.updated')
          AND e.details->>'doi'='10.48550/arxiv.' || i.value;

CREATE FUNCTION scholar_bind_edition(work uuid, edition text) RETURNS boolean LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO scholar_articles AS a(paper_id,doi) VALUES (work,edition)
        ON CONFLICT (doi) DO UPDATE SET paper_id=excluded.paper_id
        WHERE a.paper_id IS NULL;
    RETURN FOUND OR EXISTS(SELECT FROM scholar_articles WHERE paper_id=work AND doi=edition);
END
$$;
CREATE FUNCTION scholar_record_edition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT scholar_bind_edition(NEW.paper_id, NEW.value) THEN
        RAISE EXCEPTION 'DOI already belongs to a different work';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER scholar_work_edition AFTER INSERT OR UPDATE OF value ON scholar_paper_ids
    FOR EACH ROW WHEN (NEW.scheme='doi') EXECUTE FUNCTION scholar_record_edition();

-- No source keys, uploader details, private fields, audit evidence or
-- unverified imported bibliographic facts cross this boundary.
CREATE VIEW scholar_catalogue WITH (security_invoker=true) AS
SELECT a.id, a.doi, a.title, a.year, a.revision, a.journal_id,
    CASE WHEN j.id IS NOT NULL THEN jsonb_build_object(
        'id',j.id,'title',a.journal_title,'publisher',a.publisher,
        'issn_l',j.issn_l,'issns',ARRAY(
            SELECT issn FROM scholar_journal_issns WHERE journal_id=j.id ORDER BY issn))
    END AS journal,
    COALESCE((SELECT jsonb_agg(jsonb_build_object('id',p.id,'name',p.name,'orcid',p.orcid)
                ORDER BY l.ordinal)
        FROM scholar_article_authors l JOIN scholar_authors p
          ON p.id=l.author_id AND p.orcid=l.verified_orcid
        WHERE l.article_id=a.id),'[]') AS authors,
    pre.doi AS preprint_doi,
    ARRAY(SELECT d.doi FROM scholar_article_citations c
          JOIN scholar_articles d ON d.id=c.cited WHERE c.citing=a.id ORDER BY d.doi) AS citation_dois
FROM scholar_articles a
LEFT JOIN scholar_journals j ON j.id=a.journal_id
LEFT JOIN scholar_articles pre ON pre.id=a.preprint_id
WHERE a.revision > 0;
