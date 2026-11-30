"""A user asks an original assignment to act on one published watch finding."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_watch_subjects import NOW
from work_agent.storage import Store
from work_agent.web import create_app


class ReassessmentModel:
    """Read both the amendment and the user's latest decision before editing."""

    def __init__(self, entered=None, resume=None):
        self.entered = entered
        self.resume = resume

    def respond(self, history, tools, instructions, **kwargs):
        user = next(item for item in reversed(history) if item.get("role") == "user")
        finding = json.loads(user["content"])["watch_finding"]
        results = tool_outputs(history)
        target = finding["target"]["name"]
        amendment = next(url for url in finding["evidence"] if "policy.md?revision=2" in url)
        if "amendment" not in results:
            if self.entered is not None:
                self.entered.set()
                if not self.resume.wait(5):
                    raise RuntimeError("Reassessment was not released.")
            items = [
                call("amendment", "read_cited_evidence", source_url=amendment, start_line=0, line_count=1),
                call("latest", "read_saved_artifact", name=target, start_line=1, line_count=10),
            ]
        elif "updated" not in results:
            rule, = results["amendment"]["lines"]
            if rule["text"] != "Sealed crates are exempt from second review.":
                raise ValueError("The read did not return the governing amendment.")
            original_decision, user_edit = results["latest"]["lines"]
            if original_decision["text"] != "Sealed crate: second review required.":
                raise ValueError("The selected decision was not the sealed crate.")
            content = f"Sealed crate: second review waived. [Amendment]({amendment})\n{user_edit['text']}"
            items = [call("updated", "write_artifact", name=target, content=content),
                     call("extra", "write_artifact", name="another-decision.md", content="Unrelated draft.")]
        else:
            items = [answer("Updated the decision for the sealed crate.")]
        return {"status": "completed", "output": items}


class WatchReassessmentWorkflowTests(unittest.TestCase):
    def test_click_reassesses_current_decision_once_in_original_assignment(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = Store(root)
        store.initialize()

        def save(name, content):
            task = store.submit(f"Save {name}.", {})
            self.assertEqual(store.claim(), task)
            store.stage(task, name, content)
            store.complete(task, "Saved.")
            return task

        policy = save("policy.md", "All crates need second review.")
        store.save_markdown(policy, "policy.md", "Sealed crates are exempt from second review.", 1)
        original = "Sealed crate: second review required."
        decision = save("dispatch.md", original)
        other = save("dispatch.md", "Open crate: second review required.")
        assignment = f"/tasks/{decision}"
        artifact = assignment + "/artifacts/dispatch.md"
        target = artifact + "?revision=1"
        amendment = f"/tasks/{policy}/artifacts/policy.md?revision=2#L1"
        evidence = [target + "#L1", amendment]
        watch = store.create_watch("Watch for dispatch policy changes.", "daily", None, "14:00", now=NOW,
                                   subject={"source_task": policy, "source_name": "policy.md", "source_revision": 1})
        check = store.enqueue_watch_now(watch, now=NOW)
        self.assertEqual(store.claim(), check)
        notice = {"key": "sealed", "title": "Sealed crate waiver",
                  "why": "The saved decision relied on the old universal rule.", "evidence": evidence}
        store.stage_watch_assessment(check, store.get_run(check)["turn_id"], outcome="material",
                                     summary="Sealed crates now qualify.", evidence=evidence, findings=[notice])
        store.complete(check, "Reported.")
        finding, = store.watch_attention()
        action = f"/watches/{watch}/notices/{finding['id']}/reassess"
        edit = "\nCall the dock before dispatch."

        entered, resume = Event(), Event()

        def app():
            return create_app(root, model=ReassessmentModel(entered, resume), clock=lambda: NOW)

        with TestClient(app()) as client:
            dashboard = client.get("/").text
            self.assertIn(action, dashboard)
            self.assertIn(f'value="{target}"', dashboard)
            policy_url = amendment.partition("#")[0]
            self.assertNotIn(f'value="{policy_url}"', dashboard)
            self.assertEqual(client.post(action, data={"target_url": policy_url}).status_code, 409)
            rejected = client.post(action, headers={"Origin": "https://elsewhere.example"}, data={"target_url": target})
            self.assertEqual(rejected.status_code, 403)
            uncited = f"/tasks/{other}/artifacts/dispatch.md?revision=1"
            self.assertEqual(client.post(action, data={"target_url": uncited}).status_code, 409)
            saved = client.post(artifact, data={"content": original + edit, "expected_revision": "1"},
                                follow_redirects=False)
            self.assertEqual(saved.status_code, 303, saved.text)
            accepted = client.post(action, data={"target_url": target}, follow_redirects=False)
            self.assertEqual(accepted.status_code, 303, accepted.text)
            self.assertTrue(accepted.headers["location"].endswith(assignment))
            try:
                self.assertTrue(entered.wait(5))
                duplicate = client.post(action, data={"target_url": target}, follow_redirects=False)
                self.assertEqual(duplicate.status_code, 303)
                self.assertEqual(duplicate.headers["location"], accepted.headers["location"])
            finally:
                resume.set()
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                history = client.get(assignment + "/history").json()
                if history["status"] in {"failed", "completed"}:
                    break
                time.sleep(.025)
            self.assertEqual(history["status"], "completed", history.get("error"))
            self.assertEqual(len(history["turns"]), 2)
            steps = history["turns"][-1]["steps"]
            recorded, = [step for step in steps if step["type"] == "watch_finding"]
            self.assertEqual(recorded["notice_id"], finding["id"])
            self.assertEqual(recorded["target"]["url"], target)
            self.assertEqual(recorded["evidence"], evidence)
            self.assertIn("error", tool_outputs(steps)["extra"])
            self.assertEqual(tool_outputs(steps)["latest"]["revision"], 2)
            self.assertEqual(tool_outputs(steps)["updated"]["staged"], "dispatch.md")

        with TestClient(app()) as client:
            repeat = client.post(action, data={"target_url": target}, follow_redirects=False)
            self.assertEqual(repeat.status_code, 303, repeat.text)
            history = client.get(assignment + "/history").json()
            self.assertEqual(len(history["turns"]), 2)
            self.assertEqual(history["status"], "completed")
            self.assertEqual(history["uploads"], [])
            self.assertEqual(client.get(target + "&download=1").text, original)
            self.assertEqual(client.get(artifact + "?revision=2&download=1").text, original + edit)
            final = f"Sealed crate: second review waived. [Amendment]({amendment})" + edit
            self.assertEqual(client.get(artifact + "?revision=3&download=1").text, final)
            self.assertIn(f'href="{amendment}"', client.get(artifact).text)
            self.assertIn('id="L1"', client.get(amendment).text)
            self.assertEqual(client.get(artifact + "?revision=4").status_code, 404)
            self.assertEqual(client.get(assignment + "/artifacts/another-decision.md").status_code, 404)
            untouched = f"/tasks/{other}/artifacts/dispatch.md"
            self.assertEqual(client.get(untouched + "?download=1").text, "Open crate: second review required.")
            self.assertEqual(client.get(untouched + "?revision=2").status_code, 404)
