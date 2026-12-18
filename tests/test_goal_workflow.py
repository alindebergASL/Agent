"""Exercise goal capture, correction and read-only review through the real app."""

import os
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from tests.proposal_fixture import save_proposal
from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from work_agent.scheduling import PACIFIC, utc_now
from work_agent.storage import Store
from work_agent.web import create_app


REQUEST = "Remember that my short-term goal is to launch the pilot."


class GoalModel:
    def respond(self, history, tools, instructions, *, max_tool_calls):
        self.current = current_input(history)
        self.instructions = instructions
        self.available = {t.get("name") for t in tools}
        outputs = tool_outputs(history)
        if self.current["request"] == REQUEST:
            if "save" not in outputs:
                return complete(call("save", "propose_guidance", scope="personal", action="save",
                                     excerpt=REQUEST, horizon="short", item_id=None, expected_revision=None))
            return complete(answer("Ready for review."))
        if self.available != {"read_commitments"}:
            return complete(answer("Ready."))
        if "read" not in outputs:
            return complete(call("read", "read_commitments", offset=0))
        goals = outputs["read"].get("goals", [])
        response = []
        for goal in goals:
            response.append(f"[Goal {goal['id']}]({goal['goal_url']})")
            for link in goal["links"]:
                response.append(f"[{link['title']}]({link['item_url']})")
            if goal["coverage"] == "unlinked":
                response.append("Consider linking a first step.")
        return complete(answer(" ".join(response) or "Nothing to review."))


class GoalJourneyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root)
        self.model = GoalModel()

    def app(self, *, clock=utc_now):
        return TestClient(create_app(self.root, self.model, clock=clock))

    def run_task(self, client, endpoint, **fields):
        response = client.post(endpoint, data=fields, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        path = urlsplit(response.headers["location"]).path
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            result = client.get(path + "/history").json()
            if result["status"] not in ("queued", "running"):
                self.assertEqual(result["status"], "completed", result.get("error"))
                return path, tool_outputs(result["turns"][-1]["steps"])
            time.sleep(.025)
        self.fail(f"Timed out at {path}")

    def test_goal_only_brief_and_personal_capture_survive_restart(self):
        with self.app() as client:
            path, outputs = self.run_task(client, "/tasks", request=REQUEST)
            self.assertEqual(outputs["save"]["unsaved_proposal"]["horizon"], "short")
            self.assertEqual(self.store.list_guidance(), [])
            save_proposal(client, path)
            self.assertIn(path + "#turn-", client.get("/memory/1").text)
        with self.app() as client:
            home = client.get("/").text
            self.assertIn("No linked step", home)
            self.assertIn("Run morning brief", home)
            goal_cards = home.split('id="goals"', 1)[1].split("</section>", 1)[0]
            self.assertIn(">Launch the pilot</a>", goal_cards)
            self.assertNotIn(REQUEST, goal_cards)
            self.assertIn(REQUEST, client.get("/memory/1").text)
            self.assertIn(REQUEST, client.get(path).text)
            self.assertIn("/commitments#add-commitment", goal_cards)
            self.assertIn('id="add-commitment"', client.get("/commitments").text)
            _, outputs = self.run_task(client, "/commitments/morning-brief")
            self.assertEqual(outputs["read"]["goals"][0]["coverage"], "unlinked")
            self.assertIn("Consider linking a first step.", client.get("/").text)
            self.assertEqual(self.store.commitments_snapshot()["items"], [])
            self.assertEqual(client.post("/memory/1", data=dict(
                text=REQUEST, expected_revision=1, horizon="medium")).status_code, 200)
            self.assertNotIn("Consider linking a first step.", client.get("/").text)
            self.assertIn("Medium term", client.get("/").text)
            # A changed horizon can contradict the original wording. Leave that visible.
            edited = client.get("/").text.split('id="goals"', 1)[1].split("</section>", 1)[0]
            self.assertIn(f">{REQUEST}</a>", edited)
            self.assertEqual(len(self.store.guidance_history(1)), 2)

    def test_card_label_keeps_conditions_and_never_changes_model_guidance(self):
        with self.app() as client:
            for text, label in (
                ("My long-term goal is to grow <R&D> in SF.", "Grow &lt;R&amp;D&gt; in SF"),
                ("My long-term goal is to test. Wait for approval.", "My long-term goal is to test. Wait for approval."),
                ("Remember my long-term goal is to teach if funded.", "Teach if funded"),
            ):
                self.assertEqual(client.post("/memory", data=dict(scope="personal", text=text, horizon="long")).status_code, 200)
                self.assertIn(f">{label}</a>", client.get("/").text)
                self.run_task(client, "/tasks", request="What should I focus on?", personal_context="planning")
                self.assertEqual(self.model.current["guidance"]["items"][-1]["text"], text)
            self.assertEqual(self.store.commitments_snapshot()["items"], [])

    def test_review_keeps_named_owner_separate_from_reader_and_editor(self):
        with patch.dict(os.environ, {"WORK_AGENT_DISPLAY_NAME": "Taylor"}), self.app() as client:
            self.assertIn("Taylor", client.get("/").text)
            client.post("/commitments", data=dict(title="Prepare forum agenda", status="open", owner="Alex"))
            client.post("/memory", data=dict(scope="personal", text="Run the forum", horizon="short", commitment_ids=["1"]))
            for endpoint in ("/commitments/morning-brief", "/commitments/review"):
                with self.subTest(endpoint=endpoint):
                    _, outputs = self.run_task(client, endpoint)
                    item, = outputs["read"]["items"]
                    self.assertEqual((item["owner"], item["author"], item["status"]), ("Alex", "user", "open"))
                    self.assertNotIn("Taylor", str(self.model.current))
                    self.assertNotIn("Taylor", str(outputs["read"]))
                    self.assertIn("named owner", self.model.instructions)
                    self.assertIn("reader", self.model.instructions)
                    if endpoint == "/commitments/review":
                        self.assertIn("who owns it", self.model.current["request"])

    def test_reviews_share_changes_without_losing_current_priorities_after_restart(self):
        brief = "/commitments/morning-brief"
        attention = "/commitments/review"
        now = utc_now()
        today = now.astimezone(PACIFIC).date()
        later = (today + timedelta(days=7)).isoformat()
        with self.app(clock=lambda: now) as client:
            agenda = dict(title="Prepare forum agenda", status="open", owner="Alex", due_date=later)
            for item in (agenda, dict(title="Approve pilot plan", status="open", owner="Alex", due_date=later),
                         dict(title="Send feedback", status="waiting", owner="Morgan")):
                self.assertEqual(client.post("/commitments", data=item).status_code, 200)
            self.assertEqual(client.post("/memory", data=dict(scope="personal",
                text="Launch the pilot", horizon="short", commitment_ids=["2"])).status_code, 200)
            first, outputs = self.run_task(client, brief)
            self.assertEqual(len(outputs["read"]["changes"]), 3)
            self.assertIn("attention first", self.model.current["request"])
            self.assertIn("first sentence", self.model.instructions)
            self.assertEqual(client.post("/commitments/1", data={
                **agenda, "expected_revision": 1, "due_date": today.isoformat()}).status_code, 200)
            review, outputs = self.run_task(client, attention)
            page = outputs["read"]
            self.assertEqual([(r["id"], r["revision"]) for r in page["changes"]], [(1, 2)])
            self.assertTrue(first.endswith(page["window"]["previous_brief_task_id"]))
            self.assertEqual(client.post("/commitments/2/complete", data={"expected_revision": 1}).status_code, 200)

        with self.app(clock=lambda: now) as client:
            listing = client.get("/commitments").text
            self.assertIn(f'{first}">Last morning brief</a>', listing)
            self.assertIn(f'{review}">Last review</a>', listing)
            self.assertIn("last attention review", listing)
            for request in ("What changed since yesterday?", "What has changed since yesterday?"):
                _, outputs = self.run_task(client, "/tasks", request=request)
                self.assertEqual(self.model.current["request"], request)
                self.assertNotIn("read_commitments", self.model.available)
                self.assertFalse(self.model.current.get("guidance", {}).get("items"))
                self.assertNotIn("read", outputs)
            second, outputs = self.run_task(client, brief)
            page = outputs["read"]
            self.assertTrue(review.endswith(page["window"]["previous_attention_task_id"]))
            self.assertIsNone(page["window"]["previous_brief_task_id"])
            status, = page["changes"]
            self.assertEqual((status["id"], status["completion_basis"]["kind"]), (2, "manual_status_only"))
            items = {row["id"]: row for row in page["items"]}
            self.assertEqual(items[1]["due_date"], page["today"])
            self.assertEqual((items[3]["owner"], items[3]["status"]), ("Morgan", "waiting"))
            self.assertEqual(page["goals"][0]["coverage"], "all_done")
            self.assertIn("attention first", self.model.current["request"])
            self.assertIn("first sentence", self.model.instructions)
            self.assertIn("even if unchanged", self.model.instructions)
            self.assertEqual(page["goals"][0]["links"][0]["completion_basis"], status["completion_basis"])
            self.assertIn("last morning brief", client.get("/commitments").text)
            _, outputs = self.run_task(client, attention)
            self.assertEqual(outputs["read"]["changes"], [])
            self.assertNotIn(2, [row["id"] for row in outputs["read"]["items"]])
            link, = outputs["read"]["goals"][0]["links"]
            self.assertIn("completion_basis on done links", self.model.instructions)
            self.assertEqual(link["completion_basis"], {"kind": "manual_status_only", "revision": 2})
            self.assertEqual(link["item_url"], "/commitments/2#revision-2")
            self.assertTrue(second.endswith(outputs["read"]["window"]["previous_brief_task_id"]))
            home = client.get("/").text
            self.assertIn(f'{second}">Open saved assignment', home)
            lead, changes = home.split('<div class="brief-changes"', 1)
            self.assertIn("Prepare forum agenda", lead)
            visible = changes.split("Read briefing", 1)[0]
            self.assertIn("Approve pilot plan", visible)
            self.assertIn("Marked done · Unconfirmed", visible)
            self.assertIn("/commitments/2?from=today#revision-2", visible)
            self.assertNotIn("Send feedback", visible)

    def test_links_follow_current_revisions_but_history_stays_pinned(self):
        with self.app() as client:
            for title, status in (("Approve the trial", "open"), ("Partner report", "waiting")):
                self.assertEqual(client.post("/commitments", data=dict(
                    title=title, status=status, owner="Morgan" if status == "waiting" else "Alex")).status_code, 200)
            for text, horizon, ids in (("Launch pilot", "short", [1]), ("Expand pilots", "medium", [2]),
                                       ("Build a community", "long", [])):
                added = client.post("/memory", data=dict(scope="personal", text=text, horizon=horizon, commitment_ids=ids))
                self.assertEqual(added.status_code, 200)
            client.post("/memory", data={"scope": "personal", "text": "Use short paragraphs."})
            home = client.get("/").text
            self.assertIn("Waiting on Morgan", home)
            self.assertNotIn("Use short paragraphs.", home)
            self.assertIn("No linked step", home)
            before = self.store.commitments_snapshot()["items"]
            self.run_task(client, "/tasks", request="What should I focus on?", personal_context="planning")
            personal = self.model.current["guidance"]["items"]
            self.assertEqual([item.get("horizon") for item in personal], ["short", "medium", "long", None])
            self.assertNotIn("commitment_ids", str(personal))
            self.assertNotIn("Partner report", str(self.model.current))
            self.assertNotIn("goals", self.store.commitments_snapshot())
            for endpoint in ("/commitments/review", "/commitments/morning-brief"):
                path, outputs = self.run_task(client, endpoint)
                self.assertEqual(self.model.available, {"read_commitments"})
                goals = outputs["read"]["goals"]
                self.assertEqual([g["coverage"] for g in goals], ["open", "waiting", "unlinked"])
                self.assertEqual(goals[0]["links"][0]["title"], "Approve the trial")
                page = client.get(path).text
                for url in (goals[0]["goal_url"], goals[0]["links"][0]["item_url"]):
                    self.assertIn(f'href="{url}"', page)
                    self.assertIn('id="revision-1"', client.get(url).text)
            self.assertEqual(self.store.commitments_snapshot()["items"], before)
            self.assertEqual(client.post("/commitments/1/complete", data={"expected_revision": 1}).status_code, 200)
        with self.app() as client:
            home = client.get("/").text
            short_term = home.split('id="goals"', 1)[1].split("</article>", 1)[0]
            self.assertIn("Short term · Active goal", short_term)
            self.assertIn(">Launch pilot</a>", short_term)
            self.assertNotIn("<details", short_term)
            step = short_term.split('class="goal-link"', 1)[1].split("</a>", 1)[0]
            self.assertIn("Approve the trial", step)
            self.assertIn("Marked done · Unconfirmed", step)
            self.assertNotIn("All linked steps done", home)
            self.assertIn("/commitments/1?from=today#revision-2", step)
            self.assertNotIn("View status change", short_term)
            self.assertIn("/memory/1#linked-steps", home)
            self.assertIn("/memory/3#linked-steps", home)
            self.assertNotIn("/memory/2#linked-steps", home)
            editor = client.get("/memory/1").text
            self.assertIn('id="linked-steps" open', editor)
            self.assertIn("/#goals", editor)
            self.assertIn("/commitments/1#revision-1", editor)
            _, outputs = self.run_task(client, "/commitments/morning-brief")
            first = outputs["read"]["goals"][0]
            self.assertEqual(first["coverage"], "all_done")
            change, = outputs["read"]["changes"]
            self.assertEqual((change["owner"], change["author"]), ("Alex", "user"))
            self.assertEqual(change["field_changes"], {
                "status": {"from": "open", "to": "done", "editor_role": "user"}})
            done = next(row for row in outputs["read"]["items"] if row["id"] == 1)
            for row in (change, done):
                self.assertEqual(row["completion_basis"], {"kind": "manual_status_only", "revision": 2})
                self.assertEqual(row["source_context"], "")
            self.assertIn("manual_status_only", self.model.instructions)
            self.assertEqual(first["links"][0]["item_url"], "/commitments/1#revision-2")
            self.assertEqual(len(self.store.guidance_history(1)), 1)
            self.assertEqual(client.post("/memory/1/retire", data={"expected_revision": 1}).status_code, 200)
            self.assertNotIn("Launch pilot", client.get("/").text)
            _, outputs = self.run_task(client, "/commitments/review")
            self.assertEqual([g["id"] for g in outputs["read"]["goals"]], [2, 3])
            self.assertEqual(len(self.store.commitment_history(1)), 2)

    def test_goal_cards_distinguish_manual_and_sourced_steps_after_owner_edits(self):
        self.store.initialize()
        self.store.save_commitment({"title": "Approve the pilot", "status": "done"})
        confirmation = "Morgan sent the notes."
        task = self.store.submit(confirmation, {}, personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Send the notes", "status": "done"},
                                    source_excerpt=confirmation)
        self.store.complete(task, "Recorded.", turn_id=turn)
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Start the pilot",
                                 horizon="short", commitment_ids=[1, 2])
        for item_id in (1, 2):
            self.store.save_commitment({"owner": "Alex"}, item_id=item_id, expected_revision=1)
        with self.app() as client:
            home = client.get("/").text
            self.assertIn("2 marked done · 1 unconfirmed", home)
            self.assertIn('/commitments/1?from=today#revision-2', home)
            self.assertIn('/commitments/2?from=today#revision-2', home)
            manual, sourced = home.split('class="goal-link"')[1:]
            self.assertIn("Approve the pilot", manual)
            self.assertIn("Marked done · Unconfirmed", manual)
            self.assertIn("Send the notes", sourced)
            self.assertIn("Done · Source linked", sourced)
            for i, step in enumerate((manual, sourced), 1):
                self.assertIn(f'class="goal-status-link" href="http://testserver/commitments/{i}?from=today#revision-1"', step)
                original = client.get(f"/commitments/{i}?from=today").text.split('id="revision-1"', 1)[1]
                self.assertIn("Manual edit" if i == 1 else confirmation, original)
            self.store.save_commitment({"status": "open"}, item_id=1, expected_revision=2)
            updated = client.get("/").text
            self.assertIn("1 open", updated)
            self.assertNotIn("unconfirmed", updated.lower())
            self.assertNotIn("/commitments/1?from=today#revision-1", updated)
            self.assertIn("Done · Source linked", updated)
            self.assertIn("/commitments/1#revision-1", client.get("/memory/1").text)

    def test_mixed_goal_keeps_unconfirmed_step_visible_even_when_linked_last(self):
        self.store.initialize()
        self.store.save_commitment({"title": "Ask for feedback", "status": "waiting", "owner": "Morgan"})
        self.store.save_commitment({"title": "Write checklist", "status": "open"})
        self.store.save_commitment({"title": "Approve <plan>", "status": "open"})
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Launch the pilot",
                                 horizon="short", commitment_ids=[1, 2, 3])
        with self.app() as client:
            self.assertEqual(client.post("/commitments/3/complete", data={"expected_revision": 1}).status_code, 200)
            goal = client.get("/").text.split('id="goals"', 1)[1].split("</article>", 1)[0]
            visible, more = goal.split("<details>", 1)
            self.assertIn("1 open · 1 waiting · 1 marked done · 1 unconfirmed", " ".join(visible.split()))
            self.assertIn("Approve &lt;plan&gt;", visible)
            self.assertIn("Marked done · Unconfirmed", visible)
            self.assertIn("/commitments/3?from=today#revision-2", visible)
            self.assertIn("Write checklist", visible)
            self.assertIn("1 more step</summary>", more)
            self.assertIn("Waiting on Morgan", more)
            self.assertNotIn("Link a commitment", goal)

    def test_invalid_or_stale_link_edits_never_replace_a_saved_goal(self):
        with self.app() as client:
            client.post("/commitments", data=dict(title="Confirm scope", status="open"))
            draft = dict(text="Run a pilot", horizon="short", commitment_ids=["1"])
            for bad in (dict(horizon="later"), dict(horizon=""), dict(commitment_ids=["1", "1"]),
                        dict(commitment_ids=["-1"]), dict(commitment_ids=["999"]), dict(commitment_ids=["1.0"])):
                self.assertEqual(client.post("/memory", data={"scope": "personal", **draft, **bad}).status_code, 422)
            self.assertEqual(self.store.list_guidance(), [])
            self.assertIn('value="1" checked', client.post("/memory", data={"scope": "personal", **draft}).text)
            self.assertEqual(client.post("/memory/1", data={**draft, "expected_revision": 1,
                                                           "horizon": "long"}).status_code, 200)
            stale = client.post("/memory/1", data={**draft, "expected_revision": 1, "text": "<unsaved>"})
            self.assertEqual(stale.status_code, 409)
            self.assertIn("&lt;unsaved&gt;", stale.text)
            self.assertIn('value="long" selected', stale.text)
            self.assertIn("Short-term goal", stale.text)
            self.assertEqual(len(self.store.guidance_history(1)), 2)
            client.post("/memory/1", data={"text": draft["text"], "expected_revision": 2, "horizon": ""})
            self.assertNotIn('id="goals"', client.get("/").text)
            self.assertIn("Run a pilot", client.get("/memory").text)
            self.assertIn("/commitments/1#revision-1", client.get("/memory/1").text)
