-- Paper and author events share an entity UUID. Reserve even retired IDs.
-- Fail a legacy collision rather than rewriting an existing identity.
LOCK TABLE scholar_papers, scholar_authors, scholar_observations, scholar_authorships
    IN SHARE ROW EXCLUSIVE MODE;

CREATE TABLE scholar_entity_ids (
    id uuid PRIMARY KEY CHECK (id <> '00000000-0000-0000-0000-000000000000'),
    kind text NOT NULL CHECK (kind IN ('paper','author','byline'))
);
INSERT INTO scholar_entity_ids SELECT id,'paper' FROM scholar_papers;
INSERT INTO scholar_entity_ids SELECT id,'author' FROM scholar_authors;

CREATE FUNCTION scholar_reserve_id() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.id <> OLD.id THEN
            RAISE EXCEPTION 'Scholar UUIDs cannot be changed';
        END IF;
    ELSE
        INSERT INTO scholar_entity_ids(id,kind) VALUES (NEW.id,TG_ARGV[0]);
    END IF;
    RETURN NEW;
END
$$;

-- AFTER INSERT lets ON CONFLICT DO NOTHING replay the original request.
CREATE TRIGGER scholar_paper_id AFTER INSERT OR UPDATE OF id ON scholar_papers
    FOR EACH ROW EXECUTE FUNCTION scholar_reserve_id('paper');
CREATE TRIGGER scholar_author_id AFTER INSERT OR UPDATE OF id ON scholar_authors
    FOR EACH ROW EXECUTE FUNCTION scholar_reserve_id('author');

CREATE TABLE scholar_byline_entries (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    paper_id uuid NOT NULL,
    source text NOT NULL,
    position integer NOT NULL CHECK (position > 0),
    contributor jsonb NOT NULL,
    retired_at timestamptz,
    author_id uuid,
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    evidence text,
    FOREIGN KEY (paper_id,source) REFERENCES scholar_observations ON DELETE CASCADE,
    FOREIGN KEY (paper_id,author_id) REFERENCES scholar_authorships,
    CHECK (author_id IS NULL OR (revision > 0 AND evidence IS NOT NULL AND btrim(evidence) <> ''))
);
CREATE UNIQUE INDEX scholar_active_position
    ON scholar_byline_entries(paper_id,source,position) WHERE retired_at IS NULL;
CREATE UNIQUE INDEX scholar_active_contributor
    ON scholar_byline_entries(author_id,paper_id,source)
    WHERE retired_at IS NULL AND author_id IS NOT NULL;
CREATE TRIGGER scholar_byline_id AFTER INSERT OR UPDATE OF id ON scholar_byline_entries
    FOR EACH ROW EXECUTE FUNCTION scholar_reserve_id('byline');

-- Keep distinct slots even for identical names in the same source.
INSERT INTO scholar_byline_entries(paper_id,source,position,contributor)
    SELECT o.paper_id,o.source,c.pos,c.entry FROM scholar_observations o
    CROSS JOIN LATERAL jsonb_array_elements(o.contributors) WITH ORDINALITY AS c(entry,pos);

-- Apply the same identifier check on link, profile edit and source correction.
-- A person cannot claim the plain slot when their ORCID occupies a different one.
CREATE FUNCTION scholar_byline_matches(b scholar_byline_entries, person_orcid text, person_oa text)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT ((b).contributor->>'orcid' IS NULL OR (b).contributor->>'orcid' IS NOT DISTINCT FROM person_orcid)
       AND ((b).contributor->>'openalex_id' IS NULL OR (b).contributor->>'openalex_id' IS NOT DISTINCT FROM person_oa)
       AND NOT EXISTS (
          SELECT FROM scholar_byline_entries other
           WHERE other.paper_id=(b).paper_id AND other.source=(b).source
             AND other.id<>(b).id AND other.retired_at IS NULL
             AND (other.contributor->>'orcid'=person_orcid
                  OR other.contributor->>'openalex_id'=person_oa))
$$;

CREATE FUNCTION scholar_refresh_byline() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.contributors = NEW.contributors THEN
            RETURN NEW;
        END IF;
        -- Reordering or removing two indistinguishable people can leave the
        -- same JSON at the same position. Do not carry those assignments over.
        UPDATE scholar_byline_entries b SET retired_at=now()
         WHERE paper_id=NEW.paper_id AND source=NEW.source AND retired_at IS NULL
           AND (contributor IS DISTINCT FROM (NEW.contributors -> (position-1))
                OR contributor IN (
                    SELECT value FROM jsonb_array_elements(OLD.contributors)
                        GROUP BY value HAVING count(*)>1
                    UNION ALL
                    SELECT value FROM jsonb_array_elements(NEW.contributors)
                        GROUP BY value HAVING count(*)>1));
    END IF;
    INSERT INTO scholar_byline_entries(paper_id,source,position,contributor)
        SELECT NEW.paper_id,NEW.source,c.pos,c.entry
          FROM jsonb_array_elements(NEW.contributors) WITH ORDINALITY AS c(entry,pos)
         WHERE NOT EXISTS (
            SELECT FROM scholar_byline_entries b WHERE b.paper_id=NEW.paper_id
              AND b.source=NEW.source AND b.position=c.pos AND b.retired_at IS NULL);
    UPDATE scholar_byline_entries b
       SET author_id=NULL,revision=b.revision+1,evidence='Conflicting identifiers on updated byline'
      FROM scholar_authors a
     WHERE b.paper_id=NEW.paper_id AND b.source=NEW.source AND b.retired_at IS NULL
       AND a.id=b.author_id AND NOT scholar_byline_matches(b,a.orcid,a.openalex_id);
    RETURN NEW;
END
$$;
CREATE TRIGGER scholar_sync_byline AFTER INSERT OR UPDATE OF contributors ON scholar_observations
    FOR EACH ROW EXECUTE FUNCTION scholar_refresh_byline();

-- Reconfirming a paper later must not silently reassign a source position.
CREATE FUNCTION scholar_clear_byline() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE scholar_byline_entries
       SET author_id=NULL, revision=revision+1, evidence='Authorship confirmation revoked'
     WHERE paper_id=NEW.paper_id AND author_id=NEW.author_id AND retired_at IS NULL;
    RETURN NEW;
END
$$;
CREATE TRIGGER scholar_revoke_byline AFTER UPDATE OF status ON scholar_authorships
    FOR EACH ROW WHEN (OLD.status='confirmed' AND NEW.status<>'confirmed')
    EXECUTE FUNCTION scholar_clear_byline();
