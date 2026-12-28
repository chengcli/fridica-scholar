"""Owner-only transfer of one legacy manager library, using disposable PostgreSQL."""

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
            f"catalogue|{item['article_id']}|{library}",
        )
