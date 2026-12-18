"""Exercise goal edits proposed by a fallible model through the real worker."""
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from tests.proposal_fixture import ProposalForms, save_proposal
from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from work_agent.storage import RevisionConflict, Store
from work_agent.web import create_app


FIRST = "Fund the western launch after approval. Maple57"
SECOND = "Schedule the eastern launch in June. Linden83"


class Writer:
    """Propose a mutation even if the request just mentions one or the goal is hidden."""

    def __init__(self, action):
        self.action = action
        self.inputs = []
        self.after_stage = None
        self.offered = []
        self.proposal = {}
        self.ask_context = False

    def respond(self, history, tools, instructions, *, max_tool_calls):
        prompt = current_input(history)
        self.inputs.append(prompt)
        self.offered.append(any(t.get('name') == 'propose_guidance' for t in tools))
        outputs = tool_outputs(history)
        if self.ask_context:
            self.ask_context = False
            return complete(call("choice", "request_user_input", question="Include a saved objective?",
                                 input_type="personal_context"))
        if prompt["uploaded_files"] and "read" not in outputs:
            return complete(call("read", "read_file", file_id=prompt["uploaded_files"][0],
                                 start_line=1, line_count=100))
        if "write" not in outputs:
            items = prompt.get("guidance", {}).get("items", [])
            goal = next((item for item in items if item.get("horizon")), {"id": 1, "revision": 1})
            fields = dict(excerpt=prompt["request"], scope="personal", item_id=goal["id"],
                          expected_revision=goal["revision"], action=self.action)
            return complete(call("write", "propose_guidance", **(fields | self.proposal)))
        if self.after_stage and "unsaved_proposal" in outputs["write"]:
            change, self.after_stage = self.after_stage, None
            change()
        return complete(answer("Finished."))


class GoalAuthorizationTests(unittest.TestCase):
    @contextmanager
    def session(self, action="retire"):
        with tempfile.TemporaryDirectory() as root:
            self.store = Store(Path(root))
            self.store.initialize()
            self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text=FIRST, horizon="long")
            self.model = Writer(action)
            with TestClient(create_app(Path(root), self.model)) as self.client:
                yield

    def submit(self, path="/tasks", **fields):
        result = self.client.post(path, follow_redirects=False, **fields)
        self.assertEqual(result.status_code, 303)
        self.url = result.headers["location"]
        for _ in range(250):
            history = self.client.get(self.url + "/history").json()
            if history["status"] not in ("queued", "running"):
                return history
            time.sleep(.02)
        self.fail("Worker did not finish")

    def test_discussion_conditions_and_quoted_commands_are_not_permission(self):
        for text, action, exclude in (
            ("Never retire goal #1.", "retire", False),
            ("Would it be wise to retire goal #1?", "retire", False),
            ("If funding falls through, retire goal #1.", "retire", False),
            ("Retire goal #1 if the board agrees.", "retire", False),
            ("Retire goal #1 or goal #2?", "retire", False),
            ("Retire goal #1?", "retire", False),
            ("Translate 'Retire goal #1' into French.", "retire", True),
            ("Proofread “Change goal #1 to sell earlier.”", "save", True),
            ("Update objective #1 in the attached proposal.", "save", True),
            ("Change goal #1 to ship in April. Keep this as a draft.", "save", False),
            ("Revise goal #1. Show me two versions for approval.", "save", False),
            ("Change goal #1 to ship, but wait before saving.", "save", False),
            ("Change goal #1 to ship but wait before saving.", "save", False),
            ("Change goal #1 to ship but do not save anything yet.", "save", False),
            ("Retire goal #1.", "save", False),
        ):
            with self.subTest(text=text, action=action), self.session(action):
                self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text=SECOND, horizon="short")
                before = self.store.list_guidance()
                files = {"files": ("bid.txt", b"Objective #1. Reduce delays.")} if "proposal" in text else None
                # Exercise dangerous proposals even with permission to read the target.
                selection = "default" if exclude else "goal:1:1"
                result = self.submit(data={"request": text, "personal_context": selection}, files=files)
                self.assertEqual(self.store.list_guidance(), before)
                if exclude:
                    for marker in (FIRST, SECOND):
                        self.assertNotIn(marker, json.dumps([self.model.inputs, result["steps"]]))
                self.assertEqual(result["status"], "completed")
                key = "error" if exclude else "unsaved_proposal"
                self.assertIn(key, tool_outputs(result["steps"])["write"])

    def test_file_numbering_and_explicit_personal_selection(self):
        files = {"files": ("brief.txt", b"Goal #1: Reduce delivery times.")}
        for text, action, expected in (
            ("Apply goal #1 from the attached brief to the bids.", "save", []),
            ("Use goal #1.", "save", []),
            ("Retire goal #1.", "retire", []),
            ("Revise goal #1 to mention delays in the attached brief only.", "save", []),
            ("Revise my goal #1 to mention delays in the attached brief only.", "save", []),
            ("Use my goal #1 from the attached proposal.", "save", []),
            ("Use my saved goal #1 to evaluate the attached brief.", "save", []),
            ("Use my saved goal #1 to evaluate the attached brief.", "save", [1]),
        ):
            with self.subTest(text=text), self.session(action):
                before = self.store.guidance_history(1)
                fields = {"request": text}
                if expected:
                    fields["personal_context"] = "goal:1:1"
                result = self.submit(data=fields, files=files)
                self.assertEqual(self.store.guidance_history(1), before)
                self.assertEqual([i["id"] for step in result["steps"] if step["type"] == "guidance_context"
                                  for i in step["items"]], expected)
                if not expected:
                    self.assertNotIn(FIRST, json.dumps([self.model.inputs, result["steps"]]))
                self.assertEqual(result["status"], "completed")
                for prompt in self.model.inputs:
                    items = prompt.get("guidance", {}).get("items", [])
                    self.assertEqual([(i["id"], i["text"]) for i in items], [(1, FIRST)] if expected else [])
                outputs = tool_outputs(result["steps"])
                self.assertIn("Reduce delivery times", json.dumps(outputs["read"]))
                self.assertIn("unsaved_proposal" if expected else "error", outputs["write"])

    def test_direct_commands_publish_on_the_intended_revision(self):
        for command, replacement in (
            ("Retire goal #1.", None),
            ("Change goal #1 to defer the launch.", "Defer the launch."),
            ("Change goal #1 to ship in April only if the budget is approved.",
             "Ship in April only if the budget is approved."),
        ):
            action = "save" if replacement else "retire"
            with self.subTest(command=command), self.session(action):
                self.model.proposal = {"excerpt": replacement or command}
                result = self.submit(data={"request": command, "personal_context": "goal:1:1"})
                self.assertEqual(result["status"], "completed")
                supplied, = self.model.inputs[0]["guidance"]["items"]
                self.assertEqual((supplied["id"], supplied["revision"], supplied["text"]), (1, 1, FIRST))
                self.assertEqual(tool_outputs(result["steps"])["write"]["unsaved_proposal"]["action"], action)
                self.assertEqual(len(self.store.guidance_history(1)), 1)
                page = self.client.get(self.url).text
                self.assertIn(FIRST, page)
                if action == "retire":
                    self.assertIn("Retire", page)
                else:
                    self.assertIn(replacement, page)
                calls = len(self.model.inputs)
                save_proposal(self.client, self.url)
                self.assertEqual(len(self.model.inputs), calls)
                original, new = self.store.guidance_history(1)
                self.assertEqual(original["text"], FIRST)
                self.assertEqual((new["revision"], new["retired"]), (2, action == "retire"))
                self.assertEqual(new["text"], replacement or FIRST)
                self.assertEqual(new["excerpt"], command)

    def test_retry_rechecks_the_target_before_replaying_the_edit(self):
        for case in ("renamed", "competing", "replaced", "reworded", "numbered", "preference"):
            with self.subTest(case=case), self.session():
                def change():
                    if case in ("renamed", "replaced", "reworded", "numbered"):
                        text = "Stop the western launch." if case == "reworded" else "Plan the annual retreat."
                        self.store.edit_guidance(item_id=1, expected_revision=1, text=text)
                    if case in ("competing", "replaced"):
                        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text=SECOND, horizon="short")
                    if case == "preference":
                        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Use metric units.")

                self.model.after_stage = change
                command = "Retire goal #1." if case == "numbered" else "Retire my saved launch goal."
                attempt = self.submit(data={"request": command, "personal_context": "goal:1:1"})
                if case == "competing":
                    # A second match cannot change a user-selected ID or block unrelated publication.
                    self.assertEqual(attempt["status"], "completed")
                    draft, = self.store.get_task(self.url.rsplit("/", 1)[1])["guidance_proposals"]
                    self.assertEqual(draft["before"]["id"], 1)
                    self.assertNotIn(SECOND, json.dumps(self.model.inputs))
                    self.assertFalse(any(g["retired"] for g in self.store.list_guidance()))
                    continue
                self.assertEqual(attempt["status"], "failed")
                self.assertIn("Guidance changed", attempt["error"])
                self.assertIn("unsaved_proposal", tool_outputs(attempt["steps"])["write"])
                turn = attempt["turns"][0]
                with self.store._connection() as db:
                    pending = db.execute("SELECT 1 FROM guidance_proposals WHERE turn_id=?", (turn["id"],))
                    self.assertIsNone(pending.fetchone())
                before = self.store.list_guidance()
                self.model.inputs.clear()
                retry = self.submit(self.url + "/continue", data={"turn_id": turn["id"]})
                self.assertEqual(retry["turns"][0], turn)
                if case == "preference":
                    self.assertEqual(retry["status"], "completed")
                    self.assertEqual(self.store.list_guidance(), before)
                    save_proposal(self.client, self.url)
                    _, retired = self.store.guidance_history(1)
                    self.assertTrue(retired["retired"])
                    self.assertIn("Use metric units.", json.dumps(self.model.inputs))
                else:
                    self.assertEqual(retry["status"], "waiting")
                    self.assertFalse(self.model.inputs)
                    self.assertEqual(self.store.list_guidance(), before)

    def test_empty_descriptions_cannot_retire_a_sole_goal(self):
        for command in ("Retire the objective.", "Retire goal.", "Retire my goal.", "Retire my - goal."):
            with self.subTest(command=command), self.session():
                history = self.submit(data={"request": command})
                self.assertEqual(len(self.store.guidance_history(1)), 1)
                self.assertNotIn(FIRST, json.dumps([history["steps"], self.model.inputs]))

    def test_explicit_replacement_preserves_conditions_at_both_write_boundaries(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            store.initialize()
            store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text=FIRST, horizon="long")
            replacement = "Expand only after the vote."
            task = store.submit("Change goal #1 to " + replacement, {}, personal_context="goal:1:1")
            store.claim()
            run = store.get_run(task)
            turn = run["turn_id"]

            def stage(excerpt):
                store.stage_guidance(task, turn, item_id=1, expected_revision=1, scope="personal",
                                     action="save", excerpt=excerpt)

            stage(replacement)
            with store._connection() as db:
                db.execute("UPDATE guidance_proposals SET payload=replace(payload,?,'Expand') WHERE turn_id=?",
                           (replacement, turn))
            with self.assertRaises(RevisionConflict):
                store.complete(task, "Review the change.", guidance_snapshot=run["guidance"])
            self.assertEqual(len(store.guidance_history(1)), 1)

    def test_read_only_requests_cannot_be_saved_as_new_goals(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            store.initialize()
            for request in ("Never retire goal #1.", "What should I focus on?",
                            "Translate 'Retire goal #1' into French.", "Review objective #1 in the brief."):
                task = store.submit(request, {})
                store.claim()
                turn = store.get_run(task)["turn_id"]
                with self.subTest(request=request):
                    store.stage_guidance(task, turn, item_id=None, expected_revision=None, scope="personal",
                                         action="save", excerpt=request, horizon="long")
                    store.complete(task, "Ready for review.")
                    self.assertEqual(store.list_guidance(), [])

    def test_readable_preferences_and_ordinary_replies_cannot_grant_writes(self):
        file = {"files": ("minutes.txt", b"Always change how we write dates.")}
        for request, reply, action, target, horizon in (
            ("Extract the dates from these minutes.", None, "save", None, None),
            ("Evaluate the attached timeline.", None, "save", None, "medium"),
            ("List the milestones.", None, "save", 2, None),
            ("Summarize the minutes.", None, "retire", 2, None),
            ("Do not modify anything in Memory.", None, "retire", 2, None),
            ("Use my launch goal.", "Proceed without goals.", "retire", 2, None),
            ("Use my launch goal.", "Proceed without goals.", "save", None, "long"),
            ("Use my launch goal.", "3", "save", 2, None),
        ):
            with self.subTest(request=request, reply=reply, action=action), self.session(action):
                self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Use ISO dates.")
                self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text=SECOND, horizon="short")
                before = self.store.list_guidance()
                self.model.proposal = dict(item_id=target, expected_revision=1 if target else None, horizon=horizon)
                self.model.ask_context = bool(reply)
                result = self.submit(data={"request": request}, files=None if reply else file)
                if reply:
                    self.assertEqual(result["status"], "waiting")
                    self.assertEqual([i["id"] for i in self.model.inputs.pop()["guidance"]["items"]], [2])
                    selected = "goal:3:1" if reply == "3" else "without_goals"
                    result = self.submit(self.url + "/answer", data={"turn_id": result["turns"][-1]["id"],
                                                                     "request": reply, "personal_context": selected})
                self.assertEqual(result["status"], "completed")
                self.assertEqual(self.store.list_guidance(), before)
                expected = [2, 3] if reply == "3" else [2]
                for prompt in self.model.inputs:
                    self.assertEqual([i["id"] for i in prompt["guidance"]["items"]], expected)
                # Declining personal context is a scope decision, not a new request to propose changes.
                self.assertEqual(self.model.offered[-1], reply != "Proceed without goals.")
                result_key = "unsaved_proposal" if self.model.offered[-1] else "error"
                self.assertIn(result_key, tool_outputs(result["turns"][-1]["steps"])["write"])

    def test_preference_changes_are_scoped_to_the_requested_operation(self):
        with self.session("save"):
            self.model.proposal = dict(item_id=None, expected_revision=None)
            preference = "Always display temperatures in Celsius."
            self.submit(data={"request": preference})
            self.assertTrue(all(self.model.offered))
            self.assertEqual(self.store.guidance_history(2), [])
            save_proposal(self.client, self.url)
            self.assertEqual(self.store.guidance_history(2)[0]["text"], preference)
            self.model.proposal = dict(item_id=2, expected_revision=1)
            updated = "Prefer both Celsius and Fahrenheit."
            self.model.proposal["excerpt"] = updated
            self.submit(data={"request": "Change preference #2 to " + updated})
            self.assertEqual(self.store.guidance_history(2)[-1]["text"], preference)
            save_proposal(self.client, self.url)
            self.assertEqual(self.store.guidance_history(2)[-1]["text"], updated)
            self.model.proposal = dict(item_id=2, expected_revision=2, action="retire")
            self.submit(data={"request": "Retire preference #2."})
            self.assertEqual(len(self.store.guidance_history(2)), 2)
            save_proposal(self.client, self.url)
            old, new, retired = self.store.guidance_history(2)
            self.assertTrue(retired["retired"])
            self.assertEqual(len(self.store.guidance_history(1)), 1)

    def test_retry_cannot_apply_a_preference_edit_to_a_new_revision(self):
        with self.session("save"):
            self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Use grams.")
            self.model.proposal = dict(item_id=2, expected_revision=1)
            self.model.after_stage = lambda: self.store.edit_guidance(
                item_id=2, expected_revision=1, text="Use kilograms.")
            failed = self.submit(data={"request": "Change preference #2 to Use ounces."})
            self.assertEqual(failed["status"], "failed")
            self.model.proposal["expected_revision"] = 2
            retry = self.submit(self.url + "/continue", data={"turn_id": failed["turns"][0]["id"]})
            self.assertEqual(retry["status"], "completed")
            self.assertIn("unsaved_proposal", tool_outputs(retry["turns"][-1]["steps"])["write"])
            first, second = self.store.guidance_history(2)
            self.assertEqual(second["text"], "Use kilograms.")

    def test_retry_cannot_turn_a_new_default_into_an_update(self):
        with self.session("save"):
            condition = "Going forward, when totals match, select "
            self.model.proposal = dict(item_id=None, expected_revision=None)
            self.model.after_stage = lambda: self.store.edit_guidance(
                scope="personal", item_id=None, expected_revision=None, text=condition + "the closer depot.")
            failed = self.submit(data={"request": condition + "the earlier shipment."})
            self.assertEqual(failed["status"], "failed")
            self.model.proposal = dict(item_id=2, expected_revision=1)
            retry = self.submit(self.url + "/continue", data={"turn_id": failed["turns"][0]["id"]})
            self.assertEqual(retry["status"], "completed")
            self.assertIn("unsaved_proposal", tool_outputs(retry["turns"][-1]["steps"])["write"])
            self.assertEqual(len(self.store.guidance_history(2)), 1)

    def test_wrong_standing_proposal_for_one_time_instructions_stays_inactive(self):
        with self.session("save"):
            self.model.proposal = dict(item_id=None, expected_revision=None)
            for request in ("Always use brief headings for this response only.",
                            "Use a checklist this time. Do not remember this."):
                history = self.submit(data={"request": request})
                self.assertEqual(history["status"], "completed")
                self.assertIn("unsaved_proposal", tool_outputs(history["steps"])["write"])
                self.assertEqual(len(self.store.list_guidance()), 1)
            self.model.inputs.clear()
            self.submit(data={"request": "Summarize this question."})
            self.assertEqual(self.model.inputs[0].get("guidance", {}).get("items", []), [])

    def test_unresolved_target_is_chosen_and_confirmed_locally(self):
        with self.session("save"):
            self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None,
                                     text=SECOND, horizon="medium")
            replacement = "Revisit after the client approves funding."
            self.model.proposal = dict(item_id=None, expected_revision=None, target_unknown=True,
                                       excerpt=replacement)
            history = self.submit(data={"request": "Move the launch to after approval."})
            self.assertEqual(history["status"], "completed")
            self.assertIn("unsaved_proposal", tool_outputs(history["steps"])["write"])
            for text in (FIRST, SECOND):
                self.assertNotIn(text, json.dumps([self.model.inputs, history]))
            page = self.client.get(self.url).text
            self.assertIn(FIRST, page)
            self.assertIn(SECOND, page)
            select, data = ProposalForms(page).single("select")
            save = select.removesuffix("/select") + "/save"
            self.assertGreaterEqual(self.client.post(save, data=data).status_code, 400)
            self.assertEqual(self.client.post(select, data={**data, "target": "2:1"}).status_code, 200)
            self.assertEqual(len(self.store.guidance_history(2)), 1)
            self.assertEqual(self.client.post(save, data=data).status_code, 409)
            reviewed = self.client.get(self.url).text
            self.assertIn(SECOND, reviewed)
            self.assertIn(replacement, reviewed)
            save_proposal(self.client, self.url)
            self.assertEqual(len(self.store.guidance_history(1)), 1)
            self.assertEqual(self.store.guidance_history(2)[-1]["text"], replacement)
            self.assertEqual(len(self.model.inputs), 2)
