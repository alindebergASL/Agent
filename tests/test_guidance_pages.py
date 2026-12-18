import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.proposal_fixture import ProposalForms, save_proposal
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
            for scope in ({}, {"scope": "assignment"}, {"scope": "responsibility"},
                          {"scope": ["personal", "assignment"]}):
                self.assertEqual(client.post("/memory", data={"text": text, **scope}).status_code, 422)
            self.assertEqual(client.post("/memory", data={"scope": "personal", "text": "x" * 501}).status_code, 422)
            created = client.post("/memory", data={"scope": "personal", "text": text})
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
            self.assertNotIn("Saved to memory", client.get(url).text)
            save_proposal(client, url)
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
            store.complete(task, "Review retirement.", turn_id=next_turn)
            save_proposal(client, url)
            page = client.get(url).text
            self.assertIn("Memory available to Agent (1)", page)
            self.assertIn("Retired from memory", page)
            for revision in range(1, 4):
                self.assertIn(f"/memory/1#revision-{revision}", page)
            detail = client.get("/memory/1").text
            self.assertIn(retire, detail)
            self.assertIn(f"{url}#turn-{next_turn}", detail)

    def proposal(self, store, text="Default to meters.", *, item=None):
        task = store.submit("Review this change.", {})
        self.assertEqual(store.claim(), task)
        turn = store.get_run(task)["turn_id"]
        store.stage_guidance(task, turn, scope="personal", item_id=item, expected_revision=1 if item else None,
                             action="save", excerpt=text)
        store.complete(task, "Review the proposed change.", turn_id=turn)
        return f"/tasks/{task}"

    def test_creation_requires_one_current_save_bound_to_the_originating_work(self):
        store = Store(self.root)
        with TestClient(create_app(self.root)) as client:
            path = self.proposal(store)
            first = client.get(path)
            self.assertIn("Default to meters.", first.text)
            save, data = ProposalForms(first.text).single()
            self.assertNotIn(data["token"], client.get(path + "/history").text)
            other = self.proposal(store, "Show decimal values.")
            other_save, other_data = ProposalForms(client.get(other).text).single()
            self.assertEqual(client.post(save, data=data, headers={"Origin": "https://example.org"}).status_code, 403)
            for tamper in ({"text": "No units."}, {"scope": "assignment"}, {"target": "1:1"},
                           {"horizon": "long"}, {"commitment_ids": "1"}, {"action": "retire"}):
                self.assertEqual(client.post(save, data={**data, **tamper}).status_code, 422)
            for url, fields in ((save, other_data), (other_save, data),
                                (other + "/proposals/" + save.split("/proposals/")[1], data)):
                self.assertIn(client.post(url, data=fields).status_code, (404, 409))
            self.assertEqual(store.list_guidance(), [])
        with TestClient(create_app(self.root)) as restarted:
            # The same form works once after restart. Back and a second tab cannot replay it.
            result = restarted.post(save, data=data)
            self.assertEqual(result.status_code, 200)
            self.assertIn("Saved to memory", result.text)
            self.assertEqual(restarted.post(save, data=data).status_code, 409)
            saved, = store.list_guidance()
            self.assertEqual((saved["text"], saved["scope"]), ("Default to meters.", "personal"))
            self.assertTrue(path.endswith(saved["source_task_id"]))
            self.assertEqual(saved["excerpt"], "Review this change.")

    def test_editing_replaces_the_reviewed_payload_and_dismissal_revokes_it(self):
        store = Store(self.root)
        with TestClient(create_app(self.root)) as client:
            store.save_commitment({"title": "Receive approval"})
            for dismiss in (True, False):
                path = self.proposal(store)
                save, old = ProposalForms(client.get(path).text).single()
                editor = client.get(save.removesuffix("/save")).text
                self.assertIn("Default to meters.", editor)
                edit, data = ProposalForms(editor).single("edit")
                updated = "Expand if approved <only>."
                reviewed = client.post(edit, data={**data, "text": updated, "horizon": "medium",
                                                  "commitment_ids": "1"})
                self.assertEqual(reviewed.status_code, 200)
                self.assertIn("Expand if approved &lt;only&gt;.", reviewed.text)
                self.assertIn("Receive approval", reviewed.text)
                self.assertIn("medium", reviewed.text.lower())
                self.assertEqual(client.post(save, data=old).status_code, 409)
                self.assertEqual(store.list_guidance(), [])
                forms = ProposalForms(reviewed.text)
                action, updated_data = forms.single("dismiss" if dismiss else "save")
                self.assertEqual(client.post(action, data=updated_data).status_code, 200)
                self.assertEqual(client.post(save, data=updated_data).status_code, 409)
                if dismiss:
                    self.assertEqual(store.list_guidance(), [])
            saved, = store.guidance_history(1)
            self.assertEqual((saved["text"], saved["horizon"], saved["commitment_ids"]), (updated, "medium", [1]))
            self.assertTrue(path.endswith(saved["source_task_id"]))

    def test_stale_target_and_edited_links_do_not_publish_from_an_open_tab(self):
        store = Store(self.root)
        with TestClient(create_app(self.root)) as client:
            store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Use kilograms.")
            path = self.proposal(store, "Use grams.", item=1)
            page = client.get(path).text
            self.assertIn("Use kilograms.", page)
            self.assertIn("Use grams.", page)
            save, data = ProposalForms(page).single()
            other = client.post("/memory/1", data={"expected_revision": 1, "text": "Use pounds."})
            self.assertEqual(other.status_code, 200)
            self.assertEqual(client.post(save, data=data).status_code, 409)
            original, latest = store.guidance_history(1)
            self.assertEqual(latest["text"], "Use pounds.")
            store.save_commitment({"title": "Confirm delivery"})
            path = self.proposal(store, "Ship after confirmation.")
            save, data = ProposalForms(client.get(path).text).single()
            edit = save.removesuffix("/save") + "/edit"
            page = client.post(edit, data={**data, "text": "Ship after confirmation.", "horizon": "long",
                                           "commitment_ids": "1"})
            save, data = ProposalForms(page.text).single()
            store.save_commitment({"title": "Different work"}, item_id=1, expected_revision=1)
            self.assertEqual(client.post(save, data=data).status_code, 409)
            self.assertEqual(store.list_guidance(), [latest])
