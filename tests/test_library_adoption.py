"""Owner-only transfer of one legacy manager library, using disposable PostgreSQL."""

import base64
import json
import secrets
import subprocess
import uuid

from fridica_scholar import Library

if __package__:
    from .test_service import ROOT, ServiceFixture
else:
    from test_service import ROOT, ServiceFixture


def record(key, label, *, library="users/42", doi="10.1234/PLANET"):
    return {
        "title": label,
        "doi": doi,
        "authors": ["A. Lee", "A. Lee"],
        "external": {
            "manager": "zotero",
            "library": library,
            "key": key,
            "version": 3,
            "tags": [label],
            "collections": ["reading"],
        },
    }


class LibraryAdoptionTests(ServiceFixture):
    def setUp(self):
        super().setUp()
        self.accounts = [
            {"id": str(uuid.uuid4()), "token": secrets.token_hex(24)} for _ in range(2)
        ]

    def sql(self, sql, *, error=None, **variables):
        args = ["psql", "-XwqAt", "-v", "ON_ERROR_STOP=1", "-d", self.database.rsplit("/", 1)[1]]
        for name, value in variables.items():
            args.extend(["-v", f"{name}={value}"])
        result = subprocess.run(
            args, text=True, input=sql, capture_output=True, timeout=20, check=False
        )
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def adopt(self, account, *, rollback=False, caller_library=None, **options):
        options.setdefault("manager", "zotero")
        options.setdefault("external_library", "users/42")
        return self.sql(
            "BEGIN;\n"
            + ("SET LOCAL scholar.library_id = :'caller_library';\n" if caller_library else "")
            + (ROOT / "docs/p5/adopt_library.sql").read_text()
            + "\nSELECT * FROM pg_temp.scholar_adopt_library("
            ":'account_id', :'manager', :'external_library');\n"
            + ("SELECT scholar_current_library();\n" if caller_library else "")
            + ("ROLLBACK;" if rollback else "COMMIT;"),
            account_id=account,
            caller_library=caller_library or "",
            **options,
        )

    def test_verified_scope_preserves_source_names_and_leaves_other_copies_private(self):
        alice, bob = self.accounts
        with self.server(accounts=self.accounts) as url:
            team = Library(url, self.curator)
            owner = Library(url, alice["token"])
            library_id = owner.me()["library_id"]
            bob_library = Library(url, bob["token"]).me()["library_id"]
            original = record("ABC12345", "one")
            team.import_paper(record("ABC12345", "elsewhere", library="users/43"))
            team.import_paper(original)
            work = team.import_paper(record("DEF12345", "two"))
            team.import_paper(record("UNKNOWN1", "unresolved", doi=None))
            bylines = {
                row["id"]
                for row in team.bylines(work["id"])
                if json.loads(row["source"])[1] == "users/42"
            }
            self.assertEqual(len(bylines), 4)
            self.assertEqual(owner.papers(), [])

        # A rehearsal cannot consume the one-time assignment.
        expected = f"{library_id}|2|1"
        self.assertEqual(self.adopt(alice["id"], rollback=True), expected)
        self.adopt(str(uuid.uuid4()), error="Unknown target account")
        self.adopt(alice["id"], manager="ris", error="Unknown manager library")
        # A caller's existing library must neither redirect the transfer nor change.
        self.assertEqual(
            self.adopt(alice["id"], caller_library=bob_library), f"{expected}\n{bob_library}"
        )
        for account in (bob, alice):
            self.adopt(account["id"], error="already been adopted")

        with self.server(accounts=self.accounts) as url:
            owner = Library(url, alice["token"])
            other = Library(url, bob["token"])
            (saved,) = owner.papers()
            self.assertEqual(saved["doi"], "10.1234/planet")
            self.assertNotIn("elsewhere", json.dumps(saved))
            self.assertEqual(len(saved["external_items"]), 2)
            self.assertEqual(owner.papers(tag="two"), [saved])
            self.assertEqual(owner.papers(tag="elsewhere"), [])
            self.assertEqual({n["id"] for n in owner.bylines(saved["id"])}, bylines)
            self.assertEqual(owner.import_paper(original), saved)
            self.assertEqual({e["action"] for e in owner.events(saved["id"])}, {"adopted"})
            self.assertEqual(other.papers(), [])
            with self.rejected(404):
                other.paper(saved["id"])
            # Preserve the trusted team's source and its existing paper UUID.
            self.assertEqual(Library(url, self.curator).paper(work["id"]), work)

    def test_adopted_mapping_accepts_only_explicit_parse_transfer(self):
        account = self.accounts[0]
        with self.server(accounts=self.accounts) as url:
            team = Library(url, self.curator)
            work = team.import_paper(record("ABC12345", "review"))
            library = Library(url, account["token"]).me()["library_id"]
        parse_id = str(uuid.uuid4())
        self.sql(
            """INSERT INTO scholar_parses(scope,id,manager,library,parent_key,attachment_key,
                   version,paper_id,source_sha256,receipt,status)
               VALUES ('old',:'parse','zotero','users/42','ABC12345','PDF12345',
                       4,:'work',repeat('a',64),'{}','current');""",
            parse=parse_id,
            work=work["id"],
        )
        self.assertEqual(self.adopt(account["id"]), f"{library}|1|0")
        self.assertEqual(self.sql("SELECT scope FROM scholar_parses;"), "old")
        with self.server(accounts=self.accounts) as url:
            (item,) = Library(url, account["token"]).papers()
        result = self.sql(
            "BEGIN;\n"
            + (ROOT / "docs/p5/adopt_parse.sql").read_text()
            + "\nSELECT pg_temp.scholar_adopt_parse(:'library',:'item',:'parse',"
            "'10.1234/planet','PDF12345',4,repeat('a',64)); COMMIT;",
            library=library,
            item=item["id"],
            parse=parse_id,
        )
        self.assertEqual(result, parse_id)
        self.assertEqual(
            self.sql("SELECT scope,article_id,attachment_key FROM scholar_parses;"),
            f"catalogue|{item['article_id']}|{item['article_id']}",
        )

    def batch(self, account, rows, operation="copy", *, rollback=False, **options):
        return self.sql(
            "BEGIN;\n"
            + (ROOT / "docs/p5/adopt_parse.sql").read_text()
            + (ROOT / "docs/p5/adopt_batch.sql").read_text()
            + "\nSELECT outcome FROM pg_temp.scholar_adopt_batch("
            ":'account_id', 'zotero', 'users/42', :'manifest'::jsonb, :'operation');\n"
            + ("ROLLBACK;" if rollback else "COMMIT;"),
            account_id=account["id"],
            operation=operation,
            manifest=json.dumps(rows),
            **options,
        ).splitlines()

    def fixture_parse(self, key, work_id, doi):
        row = {
            "parse_id": str(uuid.uuid4()),
            "doi": doi,
            "parent_key": key,
            "attachment_key": "PDF12345",
            "version": 4,
            "source_sha256": "a" * 64,
        }
        self.sql(
            r"""
            SELECT encode(sha256(convert_to('zotero','UTF8') || decode('00','hex')
                         || convert_to('users/42','UTF8')),'hex') AS old_scope \gset
            INSERT INTO scholar_parses(scope,id,manager,library,parent_key,attachment_key,
                   version,paper_id,source_sha256,receipt,status)
               VALUES (:'old_scope',:'parse_id','zotero','users/42',:'parent_key',:'attachment_key',
                       :'version',:'work',:'source_sha256',
                       jsonb_build_object('status','complete','page_count',1,'errors','[]'::jsonb,
                              'manifest_sha256',encode(sha256('manifest'::bytea),'hex')),
                       'current');
            INSERT INTO scholar_parts VALUES (:'old_scope',:'parse_id',0,0,'manifest'),
                                             (:'old_scope',:'parse_id',1,0,'page');
            INSERT INTO scholar_units VALUES (:'old_scope',:'parse_id','a','text','{}','test');
            INSERT INTO scholar_generations(scope,parse_id,profile_id,profile,ready)
                VALUES (:'old_scope',:'parse_id','test','{}',true);
            INSERT INTO scholar_vectors VALUES (:'old_scope',:'parse_id','test','a','{1,0}');
            """,
            work=work_id,
            **row,
        )
        return row

    def sync(self, account, limit=10, *, rollback=False, **options):
        definitions = "".join(
            (ROOT / "docs/p5" / f"{name}.sql").read_text()
            for name in ("adopt_library", "adopt_parse", "adopt_batch", "sync_catalogue")
        )
        return self.sql(
            "BEGIN;\n" + definitions
            + "\nSELECT outcome FROM pg_temp.scholar_sync_catalogue("
            ":'account_id', 'zotero', 'users/42', :'limit');\n"
            + ("ROLLBACK;" if rollback else "COMMIT;"),
            account_id=account["id"],
            limit=limit,
            **options,
        ).splitlines()

    def test_sync_attaches_new_sources_and_skips_incomplete_indexes_atomically(self):
        alice, bob = self.accounts
        with self.server(accounts=self.accounts) as url:
            first = Library(url, self.curator).import_paper(record("ABC12345", "one"))
        self.adopt(alice["id"])
        with self.server(accounts=self.accounts) as url:
            second = Library(url, self.curator).import_paper(
                record("DEF12345", "two", doi="10.1234/moon")
            )
        self.fixture_parse("ABC12345", first["id"], "10.1234/planet")
        self.fixture_parse("DEF12345", second["id"], "10.1234/moon")
        self.sync(bob, error="No verified adoption")
        self.sync(alice, 0, error="Choose a copy limit")
        self.assertEqual(self.sync(alice, 1, rollback=True), ["copied"])
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_parses;"), "2")
        self.sql("UPDATE scholar_generations SET ready=false,lease=gen_random_uuid();")
        self.assertEqual(self.sync(alice), ["deferred", "deferred"])
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_sources;"), "1")
        self.sql("UPDATE scholar_generations SET ready=true,lease=NULL;")
        self.assertEqual(self.sync(alice, 1), ["copied"])
        self.assertEqual(self.sync(alice), ["copied"])
        self.assertEqual(self.sync(alice), [])
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_sources;"), "2")
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_parses;"), "4")
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_vectors;"), "4")
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_parse_receipts;"), "2")
        self.assertEqual(
            self.sql("SELECT count(*) FROM scholar_source_names n "
                     "JOIN scholar_byline_entries b ON b.id=n.id;"), "4"
        )

    def test_sync_does_not_resurrect_or_override_private_choices(self):
        alice = self.accounts[0]
        with self.server(accounts=self.accounts) as url:
            first = Library(url, self.curator).import_paper(record("ABC12345", "one"))
        self.adopt(alice["id"])
        self.fixture_parse("ABC12345", first["id"], "10.1234/planet")
        self.sql("UPDATE scholar_sources SET detached_at=now();")
        self.assertEqual(self.sync(alice), ["conflict"])
        self.sql("UPDATE scholar_sources SET detached_at=NULL; "
                 "UPDATE scholar_library_items SET removed_at=now();")
        self.assertEqual(self.sync(alice), ["invalid"])
        self.sql("UPDATE scholar_library_items SET removed_at=NULL; "
                 "INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope) "
                 "SELECT library_id,article_id,library_id FROM scholar_library_items;")
        self.assertEqual(self.sync(alice), ["conflict"])
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_parses;"), "1")

    def test_copy_catchup_and_finalize_verified_parses(self):
        alice, bob = self.accounts
        with self.server(accounts=self.accounts) as url:
            team = Library(url, self.curator)
            first = team.import_paper(record("ABC12345", "one"))
            second = team.import_paper(record("DEF12345", "two", doi="10.1234/moon"))
        row = self.fixture_parse("ABC12345", first["id"], "10.1234/planet")
        self.batch(alice, [row], error="No verified adoption")
        self.adopt(alice["id"])
        self.batch(bob, [row], error="No verified adoption")
        self.batch(alice, [row], "unknown", error="Supply a manifest")
        self.assertEqual(self.batch(alice, [row], rollback=True), ["copied"])
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_parses;"), "1")
        self.assertEqual(self.batch(alice, [row], "finalize"), ["missing_copy"])
        self.assertEqual(self.batch(alice, [row]), ["copied"])
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_vectors;"), "2")
        grant = {
            "manager": "zotero",
            "library": "users/42",
            "role": "reader",
            "token": secrets.token_hex(24),
        }
        with self.server(accounts=self.accounts, grants=[grant]) as url:
            path = f"content/articles/{row['parse_id']}/status"
            legacy = Library(url, grant["token"])._request("GET", path)
            private = Library(url, alice["token"])._request("GET", "library/" + path)
            self.assertTrue(legacy["embedding_ready"])
            self.assertTrue(private["embedding_ready"])
            self.assertEqual(private["source_sha256"], legacy["source_sha256"])
            self.assertEqual(private["attachment_key"], row["attachment_key"])
            with self.rejected(404):
                Library(url, bob["token"])._request("GET", "library/" + path)
            peer = Library(url, bob["token"])
            saved = peer.import_paper({"doi": row["doi"]})
            reused = peer._request("GET", "library/" + path)
            self.assertTrue(reused["embedding_ready"])
            self.assertEqual(reused["paper_id"], saved["id"])
            self.assertNotIn("source_sha256", reused)
            for page, expected in [("0", b"manifest"), ("1", b"page")]:
                data = peer._request("GET", "library/" + path.removesuffix("status") + page)
                self.assertEqual(base64.b64decode(data["data"]), expected)
        arriving = self.fixture_parse("DEF12345", second["id"], "10.1234/moon")
        self.assertCountEqual(self.batch(alice, [row, arriving]), ["already_copied", "copied"])
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_parse_receipts;"), "2")
        self.sql("UPDATE scholar_vectors SET embedding='{0,1}' WHERE scope='catalogue';")
        self.assertEqual(self.batch(alice, [row], "finalize"), ["conflict"])
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_vectors;"), "4")
        self.sql("UPDATE scholar_vectors SET embedding='{1,0}' WHERE scope='catalogue';")
        self.assertEqual(self.batch(alice, [row, arriving], "finalize"), ["finalized"] * 2)
        self.assertEqual(self.batch(alice, [row, arriving]), ["already_moved"] * 2)
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_parses;"), "2")
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_vectors;"), "2")

    def test_publish_existing_private_index_keeps_vectors_and_receipt(self):
        alice, bob = self.accounts
        with self.server(accounts=self.accounts) as url:
            work = Library(url, self.curator).import_paper(record("ABC12345", "one"))
            owner = Library(url, alice["token"]).me()["library_id"]
        row = self.fixture_parse("ABC12345", work["id"], "10.1234/planet")
        self.adopt(alice["id"])
        self.assertEqual(self.batch(alice, [row]), ["copied"])
        # Simulate the private scope retained when upgrading from 0010.
        self.sql(
            """UPDATE scholar_parses SET attachment_key=:'owner' WHERE scope='catalogue';
               INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope)
               SELECT library_id,article_id,library_id FROM scholar_library_items;""",
            owner=owner,
        )
        publish = (ROOT / "docs/p5/publish_indexes.sql").read_text() + (
            "\nSELECT parse_id FROM pg_temp.scholar_publish_indexes(:'owner');"
        )
        with self.server(accounts=self.accounts) as url:
            peer = Library(url, bob["token"])
            peer.import_paper({"doi": row["doi"]})
            path = f"library/content/articles/{row['parse_id']}/status"
            with self.rejected(404):
                peer._request("GET", path)
            self.assertEqual(self.sql(publish, owner=peer.me()["library_id"]), "")
            self.sql("UPDATE scholar_generations SET ready=false WHERE scope='catalogue';")
            self.assertEqual(self.sql(publish, owner=owner), "")
            self.sql("UPDATE scholar_generations SET ready=true WHERE scope='catalogue';")
            self.assertEqual(self.sql(publish, owner=owner), row["parse_id"])
            self.assertEqual(self.sql(publish, owner=owner), "")
            self.assertTrue(peer._request("GET", path)["embedding_ready"])
            self.assertNotIn("attachment_key", peer._request("GET", path))
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_parse_receipts;"), "1")
        self.assertEqual(self.sql("SELECT count(*) FROM scholar_vectors WHERE scope='catalogue';"), "1")

    def test_only_unambiguous_complete_unleased_files_are_transferred(self):
        alice = self.accounts[0]
        with self.server(accounts=self.accounts) as url:
            work = Library(url, self.curator).import_paper(record("ABC12345", "one"))
        row = self.fixture_parse("ABC12345", work["id"], "10.1234/planet")
        self.adopt(alice["id"])
        for field, value in [
            ("version", 5),
            ("manager", "other"),
            ("library", "users/43"),
            ("source_sha256", "b" * 64),
            ("doi", "10.1234/different"),
            ("parent_key", "ABC54321"),
            ("attachment_key", "PDF54321"),
            ("parse_id", str(uuid.uuid4())),
        ]:
            with self.subTest(field=field):
                self.assertEqual(self.batch(alice, [{**row, field: value}]), ["invalid"])
        self.assertEqual(self.batch(alice, [row, row]), ["ambiguous"] * 2)
        self.sql("UPDATE scholar_parses SET status='staging';")
        self.assertEqual(self.batch(alice, [row]), ["deferred"])
        self.sql("UPDATE scholar_parses SET status='current';")
        self.sql("UPDATE scholar_generations SET ready=false,lease=gen_random_uuid();")
        self.assertEqual(self.batch(alice, [row]), ["deferred"])
        self.sql("UPDATE scholar_generations SET ready=true,lease=NULL;")
        self.sql("UPDATE scholar_parts SET data='corrupt' WHERE page=0;")
        self.assertEqual(self.batch(alice, [row]), ["invalid"])
        self.sql("UPDATE scholar_parts SET data='manifest' WHERE page=0;")
        self.sql("DELETE FROM scholar_vectors;")
        self.assertEqual(self.batch(alice, [row]), ["deferred"])
        self.sql(
            "INSERT INTO scholar_vectors SELECT scope,id,'test','a','{1,0}' FROM scholar_parses;"
        )
        self.sql(
            """INSERT INTO scholar_content_grants(library_id,article_id,reuse_scope)
            SELECT library_id,article_id,gen_random_uuid() FROM scholar_library_items;"""
        )
        self.assertEqual(self.batch(alice, [row]), ["conflict"])
        self.sql("DELETE FROM scholar_content_grants;")
        self.assertEqual(self.batch(alice, [row], "move"), ["moved"])
        self.assertEqual(self.sql("SELECT scope FROM scholar_vectors;"), "catalogue")
