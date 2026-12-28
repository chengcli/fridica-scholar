"""Run from the repository root after building the Scholar debug CLI.

    cargo build --locked --all-features --bin fridica-scholar
    python3 scripts/test_backup.py

Set PGHOST, PGPORT, PGUSER and PGPASSWORD for a disposable PostgreSQL server
where the test role can create databases. No existing database is modified.
"""

import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

BACKUP = [sys.executable, "scripts/backup.py"]
PSQL = ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"]
SEED = """
INSERT INTO scholar_papers(id,title,year) VALUES (gen_random_uuid(),'Clouds',2025);
INSERT INTO scholar_paper_ids SELECT id,'doi','10.1234/clouds' FROM scholar_papers;
INSERT INTO scholar_authors(id,name,orcid)
    VALUES (gen_random_uuid(),'A. Lee','0000-0002-1825-0097');
INSERT INTO scholar_authorships
    SELECT p.id,a.id,'confirmed',2 FROM scholar_papers p CROSS JOIN scholar_authors a;
INSERT INTO scholar_observations(paper_id,source,contributors,topics,match_keys)
    SELECT id,'Import','[{"name":"A. Lee"},{"name":"A. Lee"}]','{}','{}' FROM scholar_papers;
UPDATE scholar_byline_entries SET author_id=(SELECT id FROM scholar_authors),
    revision=1,evidence='Checked the second position' WHERE position=2;
INSERT INTO scholar_institutions(id,name) VALUES (gen_random_uuid(),'Research Centre');
INSERT INTO scholar_affiliations(author_id,institution_id,start_year,evidence)
    SELECT a.id,i.id,2023,'Archived CV' FROM scholar_authors a CROSS JOIN scholar_institutions i;
INSERT INTO scholar_papers(id,title,year) VALUES (gen_random_uuid(),'Earlier work',2021);
INSERT INTO scholar_citations(citing,cited,evidence)
    SELECT a.id,b.id,'Reference 20' FROM scholar_papers a CROSS JOIN scholar_papers b
    WHERE a.title='Clouds' AND b.title='Earlier work';
INSERT INTO scholar_events(actor,action,entity_id,details)
    SELECT 'tester','link',id,'{"source":"manual"}' FROM scholar_papers;
INSERT INTO scholar_accounts SELECT gen_random_uuid() FROM generate_series(1,2);
INSERT INTO scholar_libraries(account_id) SELECT id FROM scholar_accounts;
INSERT INTO scholar_library_items(library_id,article_id,metadata,notes)
    SELECT l.id,a.id,'{"title":"Clouds"}',l.account_id::text
    FROM scholar_libraries l CROSS JOIN scholar_articles a;
INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope,revoked_at)
    SELECT library_id,article_id,gen_random_uuid(),now() FROM scholar_library_items;
"""
PERSONAL = """
SELECT l.account_id,l.id,i.id,i.notes,a.id,a.doi,g.reuse_scope,g.revoked_at IS NOT NULL
FROM scholar_libraries l JOIN scholar_library_items i ON i.library_id=l.id
JOIN scholar_articles a ON a.id=i.article_id
JOIN scholar_content_grants g ON g.article_id=a.id AND g.library_id=l.id
WHERE i.notes=l.account_id::text AND g.revoked_at IS NOT NULL ORDER BY l.id;
"""
CHECK = """
SELECT r.id, r.title, r.doi, r.authors, e.actor, e.details,
       b.id, b.position, b.author_id, a.orcid, b.revision, b.evidence
FROM scholar_records r JOIN scholar_events e ON r.id=e.entity_id
JOIN scholar_byline_entries b ON b.paper_id=r.id
JOIN scholar_entity_ids ids ON ids.id=b.id AND ids.kind='byline'
LEFT JOIN scholar_authors a ON a.id=b.author_id
WHERE r.authors @> '[{"name":"A. Lee","status":"confirmed","revision":2}]'
ORDER BY b.position;
"""


def database_command(database: str, *action: str, check=True) -> subprocess.CompletedProcess:
    user = quote(os.environ["PGUSER"], safe="")
    password = quote(os.environ["PGPASSWORD"], safe="")
    host = os.environ["PGHOST"]
    port = int(os.environ["PGPORT"])
    url = f"postgresql://{user}:{password}@{host}:{port}/{database}"
    return subprocess.run(
        ["target/debug/fridica-scholar", "db", *action],
        env=dict(os.environ, SCHOLAR_DATABASE_URL=url),
        stdout=subprocess.PIPE,
        stderr=None if check else subprocess.PIPE,
        check=check,
    )


def roundtrip(archive: Path) -> None:
    name = "scholar_test_" + secrets.token_hex(8)
    restored = name + "_restored"
    subprocess.run(["createdb", "-w", "--template=template0", name], check=True)
    created = [name]
    try:
        database_command(name, "migrate")
        subprocess.run([*PSQL, "-d", name], input=SEED, text=True, check=True)
        baseline = archive.with_suffix(".json")
        baseline.write_bytes(database_command(name, "integrity").stdout)
        expected = subprocess.check_output([*PSQL, "-d", name, "-c", CHECK])
        personal = subprocess.check_output([*PSQL, "-d", name, "-c", PERSONAL])
        assert len(personal.splitlines()) == 2
        assert b"10.1234/clouds" in expected
        first, second = expected.splitlines()
        assert first.endswith(b"|1|||0|")
        assert second.endswith(b"|0000-0002-1825-0097|1|Checked the second position")
        source = dict(os.environ, PGDATABASE=name)
        target = dict(os.environ, PGDATABASE=restored)
        subprocess.run([*BACKUP, "backup", archive], env=source, check=True)
        assert archive.stat().st_mode & 0o077 == 0
        for action in ("backup", "restore"):
            # Neither the archive nor the original database may be replaced.
            attempt = subprocess.run(
                [*BACKUP, action, archive], env=source, stderr=subprocess.PIPE, check=False
            )
            assert attempt.returncode != 0 and b"already exists" in attempt.stderr
        subprocess.run([*BACKUP, "restore", archive], env=target, check=True)
        created.append(restored)
        assert subprocess.check_output([*PSQL, "-d", restored, "-c", CHECK]) == expected
        assert subprocess.check_output([*PSQL, "-d", restored, "-c", PERSONAL]) == personal
        database_command(restored, "integrity", "--compare", str(baseline))
        database_command(restored, "migrate")
        # Changing only the direction leaves counts and foreign keys intact.
        subprocess.run([*PSQL, "-d", restored, "-c",
                        "UPDATE scholar_citations SET (citing,cited)=(cited,citing)"], check=True)
        drift = database_command(restored, "integrity", "--compare", str(baseline), check=False)
        assert drift.returncode == 1 and json.loads(drift.stdout)["changed"] == ["citations"]
        print("Scholar backup, restore, integrity comparison and overwrite protection passed.")
    finally:
        for database in created:
            subprocess.run(["dropdb", "-w", database], check=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        roundtrip(Path(tmp) / "test.dump")
