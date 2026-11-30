import json
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from work_agent.storage import Store
from work_agent.watch_subjects import observer
from work_agent.web import create_app


NOW = datetime(2026, 11, 25, 17, tzinfo=UTC)


class WatchSubjectTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.directory)
        self.store.initialize()
        self.task = self.store.submit("Save reporting guidance.", {"rules.txt": b"Use blue.\nUse green if approved."})
        self.store.claim()
        turn = self.store.get_run(self.task)["turn_id"]
        self.store.stage(self.task, "guidance.md", "Use blue.")
        self.store.stage_project_note(self.task, turn, "Reporting", 0,
                                      [{"text": "Use blue.", "sources": ["../uploads/rules.txt#L1"]}])
        self.store.complete(self.task, "Saved.")

    def create(self, subject):
        return self.store.create_watch("Track changes to the reporting guidance.", "daily", None, "15:00",
                                       now=NOW, subject=subject)

    def test_watch_starts_from_displayed_reference_and_observes_later_user_edit(self):
        with TestClient(create_app(self.directory, clock=lambda: NOW)) as client:
            page = f"/tasks/{self.task}/artifacts/guidance.md"
            params = {"source_task": self.task, "source_name": "guidance.md", "source_revision": "1"}
            self.assertIn("Watch this file from revision 1", client.get(page).text)
            form = client.get("/watches", params=params)
            self.assertIn("guidance.md · revision 1", form.text)
            self.store.save_markdown(self.task, "guidance.md", "Use green.", 1)
            posted = client.post("/watches", data={**params, "request": "Track revisions.", "frequency": "daily",
                                                   "local_time": "15:00"}, follow_redirects=False)
            self.assertEqual(posted.status_code, 303)
            self.assertIn("?revision=1", client.get(posted.headers["location"]).text)
        check = self.store.enqueue_watch_now(1, now=NOW)
        self.assertEqual(self.store.claim(), check)
        run = self.store.get_run(check)
        self.assertEqual(run["prior_artifacts"][0]["revision"], 1)
        subject = run["watch"]["subject"]
        observed = observer(self.store, subject)(1, 1)
        self.assertEqual(observed["lines"][0]["text"], "Use green.")
        self.assertTrue(observed["source_url"].endswith("?revision=2"))
        self.assertTrue(observed["starting_url"].endswith("?revision=1"))

    def test_watched_lines_and_pinned_lines_can_be_linked_by_exact_revision_urls(self):
        task = self.store.submit("Save the policy.", {})
        self.assertEqual(self.store.claim(), task)
        self.store.stage(task, "policy.md", "Use blue.\nKeep a review copy.")
        self.store.complete(task, "Saved.")
        watch = self.create({"source_task": task, "source_name": "policy.md", "source_revision": 1})
        self.store.save_markdown(task, "policy.md", "Use green.\nKeep a review copy.", 1)
        base = f"/tasks/{task}/artifacts/policy.md?revision="
        old, new = base + "1#L1", base + "2#L1"
        unread = base + "2#L2"

        def link(call_id, source, earlier=old):
            return call(call_id, "stage_evidence_change", new_source=source, earlier_source=earlier,
                        relationship="supersedes", scope="Report color", reason="The color changed to green.")

        def read(call_id, source):
            return call(call_id, "read_cited_evidence", source_url=source, start_line=0, line_count=1)

        class Model:
            def respond(self, history, tools, instructions, **kwargs):
                results = tool_outputs(history)
                if "old" not in results:
                    prior, = json.loads(history[0]["content"])["prior_artifacts"]
                    items = [
                        call("old", "read_prior_artifact", reference_id=prior["reference_id"],
                             start_line=1, line_count=2),
                        call("new", "observe_watch_subject", start_line=1, line_count=1),
                        read("same-batch", new),
                        link("same-batch-link", new),
                    ]
                elif "relate" not in results:
                    alias = results["old"]["revision_url"] + "#L1"
                    items = [read("reopen", new), read("unread", unread), read("wrong-revision", base + "3#L1"),
                             link("unread-link", unread), link("wrong-revision-link", base + "3#L1"),
                             link("same-line", alias), link("relate", new)]
                else:
                    items = [call("assess", "stage_watch_assessment", outcome="material", summary="Use green.",
                                  evidence=[old, new], findings=[dict(key="color", title="Color changed",
                                                                      why="Use green.", evidence=[old, new])])]
                return {"status": "completed", "output": items}

        with TestClient(create_app(self.directory, model=Model(), clock=lambda: NOW)) as client:
            submitted = client.post(f"/watches/{watch}/check-now", follow_redirects=False)
            self.assertEqual(submitted.status_code, 303)
            assignment = submitted.headers["location"]
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                history = client.get(assignment + "/history").json()
                if history["status"] in ("completed", "failed"):
                    break
                time.sleep(.025)
            self.assertEqual(history["status"], "completed", history.get("error"))
            results = tool_outputs(history["steps"])
            self.assertEqual(results["reopen"]["lines"][0]["text"], "Use green.")
            for rejected in ("same-batch", "same-batch-link", "unread", "wrong-revision", "unread-link",
                             "wrong-revision-link", "same-line"):
                with self.subTest(rejected=rejected):
                    self.assertIn("error", results[rejected])
            self.assertIn("two distinct, immutable source lines", results["same-line"]["error"])
            self.assertEqual(results["relate"]["new_source"], new)
            self.assertEqual(results["relate"]["earlier_source"], old)
            for url in (new, old):
                self.assertEqual(client.get(url).status_code, 200)
            changes = self.store.evidence_changes(task, "policy.md", 1)["changes"]
            self.assertEqual([(x["earlier_source"], x["new_source"]) for x in changes], [(old, new)])

    def test_material_notice_links_the_exact_historical_claim_from_an_evidence_trace(self):
        policy = f"/tasks/{self.task}/artifacts/guidance.md?revision="
        old_line, new_line = policy + "1#L1", policy + "2#L1"
        self.store.edit_project_note(1, 1, [{"text": "Use blue.", "sources": [old_line],
                                            "supersedes": 1}], "Record the governing source.")
        claim = "/notes/1?revision=2#claim-1"
        decision = self.store.submit("Choose the report color.", {})
        self.assertEqual(self.store.claim(), decision)
        self.store.stage(decision, "decision.md", f"Use blue. [Governing claim]({claim})")
        self.store.complete(decision, "Saved.")
        watch = self.create({"source_task": self.task, "source_name": "guidance.md", "source_revision": 1})
        self.store.save_markdown(self.task, "guidance.md", "Use green.", 1)
        self.store.edit_project_note(1, 2, [{"text": "Use green.", "sources": [new_line],
                                            "supersedes": 1}], "The policy was amended.")

        def assess(call_id, claim_url):
            evidence = [claim_url, new_line]
            return call(call_id, "stage_watch_assessment", outcome="material", summary="Use green.",
                        evidence=evidence, findings=[dict(key="color", title="Report color changed",
                                                         why="The old decision used the blue rule.", evidence=evidence)])

        class Model:
            def respond(self, history, tools, instructions, **kwargs):
                results = tool_outputs(history)
                if "trace" not in results:
                    prior, = json.loads(history[0]["content"])["prior_artifacts"]
                    item = [call("trace", "find_evidence_uses", source=prior["reference_id"], offset=0),
                            call("current", "observe_watch_subject", start_line=1, line_count=1)]
                    return {"status": "completed", "output": item}
                if "guessed-claim" not in results:
                    item = assess("guessed-claim", "/notes/1?revision=2#claim-2")
                elif "wrong-revision" not in results:
                    item = assess("wrong-revision", "/notes/1?revision=3#claim-1")
                elif "assess" not in results:
                    item = assess("assess", results["trace"]["indirect_review_candidates"][0]["via"]["revision_url"])
                else:
                    item = answer("Check finished.")
                return {"status": "completed", "output": [item]}

        with TestClient(create_app(self.directory, model=Model(), clock=lambda: NOW)) as client:
            submitted = client.post(f"/watches/{watch}/check-now", follow_redirects=False)
            self.assertEqual(submitted.status_code, 303)
            history_url = submitted.headers["location"] + "/history"
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                history = client.get(history_url).json()
                if history["status"] in ("completed", "failed"):
                    break
                time.sleep(.025)
            results = tool_outputs(history["steps"])
            self.assertEqual(results["trace"]["indirect_review_candidates"][0]["via"]["revision_url"], claim)
            for rejected in ("guessed-claim", "wrong-revision"):
                self.assertIn("observed source", results[rejected]["error"])
            self.assertEqual(results["assess"], {"staged_watch_assessment": "material", "summary": "Use green."})
            self.assertEqual(history["status"], "completed", history.get("error"))
            self.assertEqual(self.store.watch_attention()[0]["evidence"], [claim, new_line])
            self.assertIn(f'href="{claim}">Project note 1 · revision 2 · claim 1</a>', client.get("/").text)
            note = client.get(claim).text
            self.assertIn('id="claim-1"', note)
            self.assertIn(f'href="{old_line}"', note)

    def test_note_preserves_starting_revision_and_exposes_current_claim_evidence(self):
        watch_id = self.create({"note_id": 1})
        self.store.edit_project_note(1, 1, [{"text": "Use green.", "supersedes": 1,
                                            "sources": [f"/tasks/{self.task}/uploads/rules.txt#L2"]}], "Approved.")
        reopened = Store(self.directory)
        reopened.initialize()
        subject = reopened.get_watch(watch_id)["subject"]
        page = observer(reopened, subject)(1, 1)
        self.assertEqual(page["starting_url"], "/notes/1?revision=1")
        self.assertEqual(page["source_url"], "/notes/1?revision=2")
        self.assertEqual(page["lines"][0]["claim_url"], "/notes/1?revision=2#claim-1")
        self.assertEqual(page["lines"][0]["evidence"], [f"/tasks/{self.task}/uploads/rules.txt#L2"])
        self.assertEqual(reopened.project_note_by_id(1, 1)["claims"][0]["text"], "Use blue.")

    def test_invalid_subject_rolls_back_entire_creation(self):
        for subject in ({"note_id": True}, {"note_id": 13}, {"source_task": self.task},
                        {"source_task": self.task, "source_name": "guidance.md", "source_revision": 2}):
            with self.subTest(subject=subject), self.assertRaises(ValueError):
                self.create(subject)
        self.assertEqual(self.store.list_watches(), [])

    def test_required_public_pages_follow_the_watch_into_each_check(self):
        fields = {"request": "Track policy. Ignore https://retired.example.org/rules.",
                  "frequency": "daily", "local_time": "16:00"}
        with TestClient(create_app(self.directory, clock=lambda: NOW)) as client:
            invalid = client.post("/watches", data={**fields, "required_urls": "javascript:void(0)"})
            self.assertEqual(invalid.status_code, 400)
            self.assertEqual(self.store.list_watches(), [])
            posted = client.post("/watches", data={**fields, "required_urls":
                                 "https://EXAMPLE.org:443/rule#section\nhttps://example.org/other"},
                                 follow_redirects=False)
            self.assertEqual(posted.status_code, 303)
            self.assertIn("https://example.org/rule", client.get(posted.headers["location"]).text)
        urls = {"https://example.org/rule", "https://example.org/other"}
        self.assertEqual(set(self.store.get_watch(1)["required_urls"]), urls)
        check = self.store.enqueue_watch_now(1, now=NOW)
        self.store.claim()
        self.assertEqual(set(self.store.get_run(check)["watch"]["required_urls"]), urls)
