"""Exercise the installed MCP server, Zotero plugin and real Scholar API together."""

import asyncio
import secrets
import shutil
import unittest
import uuid

from fridica_scholar import Library

if __package__:
    from .test_agent import session
    from .test_service import ServiceFixture
else:
    from test_agent import session
    from test_service import ServiceFixture


class AgentServiceTests(ServiceFixture):
    async def tool(self, client, name, **arguments):
        reply = await client.call_tool("scholar_" + name, arguments)
        self.assertFalse(reply.isError, reply.content)
        return reply.structuredContent

    def test_personal_agent_cannot_cross_library_boundaries(self):
        accounts = [
            {
                "id": str(uuid.uuid4()),
                "token": secrets.token_hex(24),
                "agent_token": secrets.token_hex(24),
            }
            for _ in range(2)
        ]
        with self.server(accounts=accounts) as url:
            asyncio.run(self.private_session(url, accounts))

    async def private_session(self, url, accounts):
        me, other = [Library(url, a["token"]) for a in accounts]
        mine = me.import_paper({"title": "Private clouds", "doi": "10.1000/clouds"})
        theirs = other.import_paper({"title": "Other copy", "doi": "10.1000/clouds"})
        async with session(
            url, accounts[0]["agent_token"], "--private", "--semantic"
        ) as client:
            tools = await client.list_tools()
            self.assertTrue(all(t.annotations.readOnlyHint for t in tools.tools))
            rows = await self.tool(client, "search")
            self.assertEqual(rows["papers"], [mine])
            hit = await self.tool(client, "semantic_search", query="10.1000/clouds")
            self.assertEqual([r["paper_id"] for r in hit["results"]], [mine["id"]])
            reply = await client.call_tool("scholar_paper", {"paper_id": theirs["id"]})
            self.assertTrue(reply.isError)
            self.assertNotIn("Other copy", str(reply.content))

    @unittest.skipUnless(shutil.which("node"), "requires Node with fetch")
    def test_shared_identity_proposal_and_review_across_restart(self):
        asyncio.run(self.review())

    async def review(self):
        evidence = "A. Lee appears in the Zotero byline for DOI 10.1000/jupiter."
        with self.server() as url:
            curator = Library(url, self.curator)
            author = curator.create_author("Ada Lee", aliases=["A. Lee"])
            profile = {"author_id": author["id"]}
            (synced,) = self.sync_zotero(url)
            paper = synced["id"]
            proposal = dict(profile, paper_id=paper, evidence=evidence)
            agent = Library(url, self.agent)
            self.assertEqual(agent.paper(paper), synced)
            async with session(url, self.agent, "--allow-suggestions") as client:
                profiles = await self.tool(client, "authors", text="a. lee")
                self.assertEqual(profiles["authors"], [author])
                # UUID reads are immediate. Title indexing happens in the service worker.
                for _ in range(50):
                    if not agent.health()["pending_jobs"]:
                        break
                    await asyncio.sleep(0.1)
                else:
                    self.fail("Scholar did not finish indexing the synced item")
                rows = await self.tool(client, "search", text="Jupiter", library="users/42")
                self.assertEqual(rows["papers"], [synced])
                proposed = await self.tool(client, "propose_authorship", **proposal)
                self.assertEqual(proposed["link"]["status"], "suggested")
                retry = await self.tool(client, "propose_authorship", **proposal)
                self.assertEqual(retry, proposed)
                pending = await self.tool(client, "suggestions", **profile)
                self.assertEqual(pending["suggestions"], curator.suggestions(author["id"]))
                (suggestion,) = pending["suggestions"]
                self.assertEqual(suggestion["evidence"], evidence)
                timeline = await self.tool(client, "trajectory", **profile)
                self.assertEqual(timeline["papers"], [])
                invalid = await client.call_tool(
                    "scholar_propose_authorship", {**proposal, "status": "confirmed"}
                )
                self.assertTrue(invalid.isError)
                with self.rejected(403):
                    agent.set_authorship(
                        paper, author["id"], "confirmed", expected_revision=suggestion["revision"]
                    )
                self.assertEqual(curator.papers(author_ids=[author["id"]]), [])
                curator.set_authorship(
                    paper,
                    author["id"],
                    "confirmed",
                    expected_revision=suggestion["revision"],
                    evidence="Curator checked the publication.",
                )

        with self.server() as url:
            curator = Library(url, self.curator)
            async with session(url, self.agent, "--allow-suggestions") as client:
                conflict = await client.call_tool("scholar_propose_authorship", proposal)
                self.assertTrue(conflict.isError)
                self.assertIn("conflict", conflict.content[0].text)
                record = await self.tool(client, "paper", paper_id=paper)
                self.assertEqual(record, curator.paper(paper))
                self.assertEqual(record["authors"][0]["status"], "confirmed")
                timeline = await self.tool(client, "trajectory", **profile)
                self.assertEqual([item["id"] for item in timeline["papers"]], [paper])
                rows = await self.tool(client, "search", author_ids=[author["id"]])
                self.assertEqual(rows["papers"], [record])
                history = await self.tool(client, "history", paper_id=paper)
                self.assertEqual(history["events"], curator.events(paper))
                reviews = [e for e in history["events"] if e["action"] == "authorship.changed"]
                self.assertEqual([e["actor"] for e in reviews], ["agent", "curator"])
                self.assertEqual(reviews[0]["details"]["evidence"], evidence)
                self.assertEqual(
                    reviews[1]["details"]["evidence"], "Curator checked the publication."
                )

    def test_article_reader_scope(self):
        asyncio.run(self.article_search())

    async def article_search(self):
        reader = secrets.token_hex(24)
        grant = {"role": "reader", "manager": "zotero", "library": "groups/42", "token": reader}
        with self.server([grant]) as url:
            curator = Library(url, self.curator)
            for group in ["groups/42", "groups/43"]:
                item = {"manager": "zotero", "library": group, "key": "TEST1234", "version": 1}
                curator.import_paper({"title": f"Jupiter {group}", "external": item})
            (visible,) = curator.papers(library="groups/42")
            async with session(
                url, self.agent, "--semantic", SCHOLAR_CONTENT_TOKEN=reader
            ) as client:
                result = await self.tool(client, "semantic_search", query="Jupiter")
                self.assertEqual(result["fallback"], "encoder_unavailable")
                self.assertEqual([r["paper_id"] for r in result["results"]], [visible["id"]])
                denied = await client.call_tool(
                    "scholar_semantic_search",
                    {"query": "Jupiter", "filters": {"library": "groups/43"}},
                )
                self.assertTrue(denied.isError)
                self.assertIn("403", denied.content[0].text)
