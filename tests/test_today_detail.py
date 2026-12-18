"""Follow a Today commitment through saved revisions, edits and its original evidence."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from work_agent.storage import Store
from work_agent.web import create_app


class TodayDetailTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": ""}))
        self.client = self.enterContext(TestClient(create_app(root)))
        self.store = Store(root)
        self.path = "/commitments/1?from=today"
        self.fields = dict(title="Prepare forum agenda", owner="Alex", status="open", due_date="2026-12-22")
        self.store.save_commitment(self.fields)

    def test_return_and_history_survive_edit_and_conflict(self):
        page = self.client.get(self.path)
        self.assertEqual(page.status_code, 200)
        self.assertIn('href="http://testserver/#briefing">← Back to Today', page.text)
        self.assertIn('<details class="edit">', page.text)
        self.assertIn('action="http://testserver/commitments/1?from=today"', page.text)
        self.assertIn('<dt>Owner</dt><dd>Alex</dd>', page.text)
        self.assertIn("December 22, 2026", page.text)
        updated = {**self.fields, "expected_revision": 1, "due_date": "2026-12-15"}
        saved = self.client.post(self.path, data=updated)
        self.assertEqual(saved.history[0].status_code, 303)
        self.assertEqual(saved.url, page.url)
        self.assertIn("Deadline moved from", saved.text)
        self.assertIn("December 15, 2026", saved.text)
        self.assertIn("December 22, 2026", saved.text)
        self.assertLess(saved.text.index('id="revision-2"'), saved.text.index('id="revision-1"'))
        invalid = self.client.post(self.path, data={**updated, "expected_revision": 2, "title": ""})
        stale = self.client.post(self.path, data={**updated, "owner": "Other <draft>"})
        self.assertEqual((invalid.status_code, stale.status_code), (422, 409))
        for response in (invalid, stale):
            self.assertIn('<details class="edit" open>', response.text)
            self.assertIn("← Back to Today", response.text)
            self.assertIn('action="http://testserver/commitments/1?from=today"', response.text)
        self.assertIn("Other &lt;draft&gt;", stale.text)
        self.assertEqual(len(self.store.commitment_history(1)), 2)
        self.assertEqual(self.store.list_tasks(), [])

    def test_only_today_uses_the_return_shortcut(self):
        page = self.client.get("/commitments/1?from=//elsewhere.example")
        self.assertIn("← My commitments", page.text)
        self.assertNotIn('<details class="edit"', page.text)
        self.assertIn('action="http://testserver/commitments/1"', page.text)
        result = self.client.post(page.url, data={**self.fields, "expected_revision": 1})
        self.assertEqual(str(result.url), "http://testserver/commitments/1")

    def test_citation_carries_link_position_through_errors_and_edits(self):
        brief = "3b" * 16
        url = f"{self.path}&brief={brief}&citation=4"
        response = self.client.get(url + "#revision-1")
        back = f'href="http://testserver/#briefing-{brief}-4"'
        self.assertIn(back, response.text)
        self.assertIn('<details class="edit">', response.text)
        self.assertIn(f'action="http://testserver{self.path}&amp;brief={brief}&amp;citation=4"', response.text)
        data = {**self.fields, "expected_revision": 1, "owner": "Morgan"}
        invalid = self.client.post(url, data={**data, "title": ""})
        self.assertEqual(invalid.status_code, 422)
        self.assertIn(back, invalid.text)
        saved = self.client.post(url, data=data)
        self.assertEqual(saved.history[0].status_code, 303)
        self.assertEqual(saved.url, response.url)
        self.assertIn(back, saved.text)
        history = saved.text.split('id="commitment-history"', 1)[1]
        self.assertIn("Owner Morgan", history)
        self.assertIn("Owner Alex", history)
        self.assertIn('<time datetime="2026-12-22">December 22, 2026</time>', history)
        for query in (f"brief={brief}&citation=0", "brief=bad&citation=1",
                      f"brief={brief}&citation=//other.example", f"brief={brief}&citation=1234567"):
            with self.subTest(query=query):
                page = self.client.get(f"{self.path}&{query}").text
                self.assertIn('href="http://testserver/#briefing">← Back to Today', page)
                self.assertIn('action="http://testserver/commitments/1?from=today"', page)

    def test_marked_done_keeps_original_promise_and_history_without_naming_an_editor(self):
        task = self.store.submit("Track this.", {"notes.txt": b"Notes\nAlex will approve the pilot."},
                                 personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Approve the pilot", "owner": "Alex"},
                                    source_file="notes.txt", source_line=2)
        self.store.complete(task, "Saved.")
        self.store.save_commitment({"status": "done"}, item_id=2, expected_revision=1)
        page = self.client.get("/commitments/2?from=today#revision-2")
        self.assertIn("Marked done", page.text)
        self.assertIn("No date set", page.text)
        self.assertIn("Manual edit", page.text)
        self.assertNotIn("· You", page.text)
        self.assertIn("Saved by Agent", page.text)
        manual, original = page.text.split('id="revision-1"')
        self.assertIn("Earlier source", manual)
        self.assertNotIn("Alex will approve the pilot.", manual)
        self.assertIn("<blockquote>Alex will approve the pilot.</blockquote>", original)
        link = f"/tasks/{task}/uploads/notes.txt#L2"
        self.assertEqual(page.text.count(link), 2)
        self.assertIn('id="L2"', self.client.get(link).text)

    def test_saved_answer_carries_only_the_local_turn_and_citation_through_an_edit(self):
        task = self.store.submit("Which agenda?", {})
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        link = "/commitments/1#revision-1"
        self.store.complete(task, f"[Agenda]({link}) and [the same agenda]({link}).", turn_id=turn)
        original = self.client.get(f"/tasks/{task}").text
        self.assertIn(f'data-assignment-id="{task}"', original)
        self.assertEqual(original.count(f'href="{link}"'), 2)

        url = f"/commitments/1?from=assignment&task={task}&turn={turn}&citation=2"
        back = f'href="http://testserver/tasks/{task}#turn-{turn}-citation-2">← Back to assignment'
        page = self.client.get(url + "#revision-1").text
        self.assertIn(back, page)
        self.assertIn('<dl class="facts">', page)
        self.assertIn('<details class="edit">', page)
        self.assertIn('id="revision-1"', page)
        self.assertIn(f'action="http://testserver{url.replace("&", "&amp;")}"', page)
        updated = {**self.fields, "expected_revision": 1, "owner": "Morgan"}
        saved = self.client.post(url, data=updated)
        self.assertEqual(saved.history[0].status_code, 303)
        self.assertIn(back, saved.text)
        self.assertIn("Owner Alex", saved.text.split('id="revision-1"')[1])
        self.assertIn("Owner Morgan", saved.text)
        stale = self.client.post(url, data=updated)
        self.assertEqual(stale.status_code, 409)
        self.assertIn('<details class="edit" open>', stale.text)
        self.assertIn(back, stale.text)

    def test_assignment_return_ignores_malformed_targets(self):
        valid = dict(task="a" * 32, turn="1", citation="2")
        for key, bad in (("task", "//outside.example"), ("task", "bad"), ("turn", "9223372036854775808"),
                         ("turn", "0"), ("citation", "1/.."), ("citation", "0002"), ("citation", "1234567")):
            with self.subTest(key=key, bad=bad):
                query = {"from": "assignment", **valid, key: bad}
                page = self.client.get("/commitments/1", params=query).text
                self.assertIn('href="http://testserver/commitments">← My commitments', page)
                self.assertNotIn("Back to assignment", page)
                self.assertIn('action="http://testserver/commitments/1"', page)

    def test_manual_and_source_linked_status_follow_the_status_revision_in_both_readers(self):
        self.store.save_commitment({"status": "done"}, item_id=1, expected_revision=1)
        message = "Morgan sent the notes."
        task = self.store.submit(message, {}, personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Send notes", "status": "done"}, source_excerpt=message)
        self.store.complete(task, "Recorded.", turn_id=turn)
        for item, revision, status in ((1, 2, "Marked done · Unconfirmed"), (2, 1, "Done · Source linked")):
            self.store.save_commitment({"owner": "Pat"}, item_id=item, expected_revision=revision)
            for origin in ("today", f"assignment&task={task}&turn={turn}&citation=1"):
                page = self.client.get(f"/commitments/{item}?from={origin}").text
                self.assertIn(f'data-state="done">{status}</span>', page)
                self.assertIn(f"{status} · Owner Pat", page)
                self.assertIn(status, page.split(f'id="revision-{revision}"')[1])
                if item == 2:
                    self.assertIn(f"<blockquote>{message}</blockquote>", page)
                    self.assertNotIn("Unconfirmed", page)
        self.store.save_commitment({"status": "open"}, item_id=1, expected_revision=3)
        current, history = self.client.get(self.path).text.split('id="commitment-history"')
        self.assertIn('data-state="open">Open</span>', current)
        self.assertNotIn("Unconfirmed", current)
        self.assertIn("Marked done · Unconfirmed", history)
