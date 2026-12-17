import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from work_agent.storage import Store
from work_agent.web import create_app


class GuidancePageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": ""}))

    def test_personal_editor_conflicts_and_retirement_survive_restart(self):
        with TestClient(create_app(self.root)) as client:
            self.assertIn('/memory">Memory</a>', client.get("/").text)
            self.assertIn("Save personal guidance", client.get("/memory").text)
            text = "For technical checks, prefer <1 day."
            blocked = client.post("/memory", data={"text": text}, headers={"Origin": "https://example.org"})
            self.assertEqual(blocked.status_code, 403)
            self.assertEqual(client.post("/memory", data={"text": "x" * 501}).status_code, 422)
            created = client.post("/memory", data={"text": text})
            self.assertEqual(created.url.path, "/memory/1")
            self.assertIn("prefer &lt;1 day.", created.text)
            self.assertIn("Personal", created.text)
            url = created.url.path
            listing = client.get("/memory").text
            self.assertIn("Personal #1", listing)
            self.assertIn("Use my saved goal #3", listing)
            data = {"text": "Keep each check under one day.", "expected_revision": "1"}
            self.assertEqual(client.post(url, data={"text": "No revision"}).status_code, 422)
            self.assertEqual(client.post(url, data=data).status_code, 200)
            stale = client.post(url, data={**data, "text": "Unpublished <script>draft</script>"})
            self.assertEqual(stale.status_code, 409)
            self.assertIn("Unpublished &lt;script&gt;draft&lt;/script&gt;", stale.text)
            self.assertIn(data["text"], stale.text)
            self.assertEqual(client.post(url + "/retire", data={"expected_revision": 1}).status_code, 409)
            retired = client.post(url + "/retire", data={"expected_revision": 2})
            self.assertIn("Revision 3 · Retired", retired.text)
            self.assertNotIn("Save changes", retired.text)
            self.assertEqual(client.post(url, data={**data, "expected_revision": 3}).status_code, 409)
            self.assertEqual(client.get("/memory/999").status_code, 404)
        with TestClient(create_app(self.root)) as restarted:
            listing = restarted.get("/memory").text
            self.assertIn("<h2>Retired</h2>", listing)
            self.assertNotIn("<h2>Personal</h2>", listing)
            history = restarted.get(url).text
            self.assertNotIn("Unpublished", history)
            self.assertRegex(history, r"\d+:\d\d [AP]M P[SD]T")
            for revision in range(1, 4):
                self.assertIn(f'id="revision-{revision}"', history)

    def test_assignment_receipts_link_to_source_turn_and_exact_revisions(self):
        with TestClient(create_app(self.root)) as client:
            store = Store(self.root)
            text = "Just for this edition, lead with risks."
            task = store.submit(text, {})
            store.claim()
            turn = store.get_run(task)["turn_id"]
            store.stage_guidance(task, turn, scope="assignment", item_id=None, expected_revision=None,
                                 action="save", excerpt=text)
            url = f"/tasks/{task}"
            self.assertNotIn("Saved to memory", client.get(url).text)
            store.complete(task, "Done.", turn_id=turn)
            first = client.get(url).text
            self.assertIn("Saved to memory", first)
            self.assertIn("/memory/1#revision-1", first)
            self.assertIn("This assignment only", first)
            source = f"{url}#turn-{turn}"
            self.assertIn(source, client.get("/memory").text)
            correction = {"expected_revision": 1, "text": "Lead with the budget for this edition only."}
            detail = client.post("/memory/1", data=correction).text
            self.assertIn("This assignment only", detail)
            self.assertIn(source, detail)
            retire = "Drop that exception."
            next_turn = store.follow_up(task, retire)
            store.claim()
            store.record_step(task, {"type": "guidance_context", "items": store.get_run(task)["guidance"]["items"]},
                              turn_id=next_turn)
            store.stage_guidance(task, next_turn, scope="assignment", item_id=1, expected_revision=2,
                                 action="retire", excerpt=retire)
            store.complete(task, "Retired.", turn_id=next_turn)
            page = client.get(url).text
            self.assertIn("Memory available to Agent (1)", page)
            self.assertIn("Retired from memory", page)
            for revision in range(1, 4):
                self.assertIn(f"/memory/1#revision-{revision}", page)
            detail = client.get("/memory/1").text
            self.assertIn(retire, detail)
            self.assertIn(f"{url}#turn-{next_turn}", detail)
