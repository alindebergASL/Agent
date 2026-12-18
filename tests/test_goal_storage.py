import tempfile
import unittest
from pathlib import Path

from work_agent import commitments, guidance, guidance_tool
from work_agent.commitment_tools import CommitmentTools
from work_agent.storage import InactiveTurn, RevisionConflict, Store


class GoalStorageTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()

    def edit(self, text, revision=None, **fields):
        return self.store.edit_guidance(item_id=1 if revision else None, expected_revision=revision,
                                        scope=None if revision else "personal", text=text, **fields)

    def active(self):
        with self.store._connection() as db:
            return guidance.active_goals(db)

    def start(self, text, selection="default"):
        task = self.store.submit(text, {}, personal_context=selection)
        self.assertEqual(self.store.claim(), task)
        run = self.store.get_run(task)
        self.task, self.turn = task, run["turn_id"]
        return run["guidance"]

    def stage(self, excerpt, revision=None, *, action="save", scope="personal", horizon=None):
        return self.store.stage_guidance(self.task, self.turn, scope=scope, action=action, excerpt=excerpt,
                                         item_id=1 if revision else None, expected_revision=revision, horizon=horizon)

    def save(self):
        self.store.complete(self.task, "Ready for review.")
        draft, = self.store.get_task(self.task)["guidance_proposals"]
        self.store.resolve_guidance_proposal(self.task, draft["id"], draft["token"], "save")

    def test_goal_edits_pin_history_and_planning_follows_current_links(self):
        first = self.store.save_commitment({"title": "Approve pilot", "owner": "Andrew"})
        self.store.save_commitment({"title": "Deliver notes", "status": "waiting"})
        text = "Launch pilot."
        self.edit(text, horizon="medium", commitment_ids=[2, 1])
        original, = self.active()
        self.assertEqual(original["commitment_ids"], [1, 2])
        self.assertEqual(original["links"][0], {k: first[k] for k in
                         ("id", "revision", "title", "status", "owner", "due_date")})
        self.assertEqual(self.store.guidance_history(1), [original])
        snapshot = self.start("Prepare something unrelated.")
        self.assertEqual(snapshot["items"], [])
        self.store.complete(self.task, "Done.", guidance_snapshot=snapshot)
        snapshot = self.start("Use my pilot goal.", "goal:1:1")
        self.assertEqual(snapshot["items"], self.store.list_guidance())
        self.assertEqual(snapshot["items"][0], {k: v for k, v in original.items() if k != "links"})
        self.store.save_commitment({"title": "Notes delivered", "status": "done", "due_date": "2026-12-11"},
                                   item_id=2, expected_revision=1)
        self.store.complete(self.task, "Done.", guidance_snapshot=snapshot)
        self.store.initialize()
        self.assertEqual(self.store.guidance_history(1), [original])
        current, = self.active()
        self.assertEqual(current["links"][1], dict(id=2, revision=2, title="Notes delivered", status="done",
                                                    due_date="2026-12-11", owner=""))
        for ids in ([1, 2], [2, 1]):
            with self.assertRaises(ValueError):
                self.edit(text, 1, commitment_ids=ids)
        self.edit(text, 1, horizon="short")
        self.assertEqual(self.store.guidance_history(1)[1]["links"], current["links"])
        self.edit(text, 2, commitment_ids=[1])
        self.assertEqual(self.active()[0]["commitment_ids"], [1])
        self.edit(text, 3, horizon="")
        self.assertEqual(self.active(), [])
        self.assertFalse({"horizon", "links", "commitment_ids"} & self.store.list_guidance()[0].keys())
        self.assertEqual(self.store.guidance_history(1)[0], original)

    def test_bad_metadata_rolls_back_entire_save_and_duplicates_still_conflict(self):
        for i in range(9):
            self.store.save_commitment({"title": f"Step {i}"})
        for ids in ([1, 1], [1, 88], [True], [1.0], [0], [-1], [2**63], ["1"], "1", list(range(1, 10))):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.edit("Goal.", horizon="long", commitment_ids=ids)
        with self.assertRaises(ValueError):
            self.edit("Goal.", commitment_ids=[1])
        with self.assertRaises(ValueError):
            self.edit("Goal.", horizon="soon")
        self.assertEqual(self.store.list_guidance(), [])
        self.edit("Goal.", horizon="long", commitment_ids=list(range(1, 9)))
        self.edit("Another.")
        with self.assertRaises(ValueError):
            self.edit("Goal.", 1, horizon="long")
        with self.assertRaises(ValueError):
            self.edit("Another.", 1, commitment_ids=[])
        self.assertEqual(len(self.active()[0]["links"]), 8)
        self.edit("Goal.", 1, commitment_ids=[])
        self.assertEqual(self.active()[0]["links"], [])
        with self.store._connection() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_goals_resolve_links_outside_the_capped_morning_list(self):
        for i in range(commitments.BRIEF_OPEN_LIMIT):
            self.store.save_commitment({"title": f"Earlier work {i}", "due_date": "2026-12-15"})
        later = self.store.save_commitment({"title": "Schedule pilot"})
        self.edit("Launch pilot.", horizon="long", commitment_ids=[later["id"]])
        self.edit("Retain early customers.", horizon="medium")
        planned, unplanned = self.active()
        self.assertEqual([link["title"] for link in planned["links"]], ["Schedule pilot"])
        self.assertEqual(unplanned["links"], [])
        task = self.store.start_commitment_review(kind="morning")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        reader = CommitmentTools(self.store, task, turn, "2026-12-14", morning_brief=True)
        pages = [reader.page(0, [])]
        self.assertEqual(pages[0]["goals"][0]["coverage"], "open")
        self.assertEqual(pages[0]["goals"][0]["links"][0]["id"], later["id"])
        while "next_offset" in pages[-1]:
            pages.append(reader.page(pages[-1]["next_offset"], pages))
            self.assertNotIn("goals", pages[-1])
        self.assertNotIn(later["id"], [row["id"] for page in pages for row in page["items"]])

    def test_done_goal_links_keep_the_status_revision_outside_the_review_lists(self):
        self.store.save_commitment({"title": "Approve pilot"})
        self.store.save_commitment({"title": "Deliver notes", "status": "waiting"})
        self.edit("Launch pilot.", horizon="short", commitment_ids=[1, 2])
        self.store.save_commitment({"status": "done"}, item_id=1, expected_revision=1)
        confirmation = "Riley delivered the notes."
        self.start(confirmation, "maintain")
        self.store.stage_commitment(self.task, self.turn, {"status": "done"}, item_id=2,
                                    expected_revision=1, source_excerpt=confirmation)
        self.store.complete(self.task, "Recorded.", turn_id=self.turn)
        for item_id in (1, 2):
            self.store.save_commitment({"owner": "Riley"}, item_id=item_id, expected_revision=2)
        for i in range(commitments.BRIEF_DONE_LIMIT):
            latest = self.store.save_commitment({"title": f"Finished {i}", "status": "done"})
        task = self.store.start_commitment_review("morning")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.record_commitment_review_read(task, turn, latest["sequence"])
        self.store.complete(task, "Reviewed.", turn_id=turn)
        self.store.initialize()
        for page in (self.store.morning_brief_snapshot("2026-12-15"), self.store.commitment_review_snapshot(20)):
            self.assertEqual(page["changes"], [])
            self.assertFalse({1, 2} & {r["id"] for r in page["items"]})
            manual, sourced = page["goals"][0]["links"]
            self.assertEqual((manual["revision"], sourced["revision"]), (3, 3))
            self.assertEqual(manual["completion_basis"], {"kind": "manual_status_only", "revision": 2})
            self.assertEqual(sourced["completion_basis"], {"kind": "source_update", "revision": 2})
        self.store.save_commitment({"status": "open"}, item_id=1, expected_revision=3)
        reopened = self.store.commitment_review_snapshot(20)["goals"][0]["links"][0]
        self.assertNotIn("completion_basis", reopened)
        self.assertEqual(self.store.guidance_history(1)[0]["links"][0]["revision"], 1)

    def test_links_do_not_extend_a_time_limited_priority(self):
        text = "For this week, prioritize the pilot."
        self.edit(text, horizon="short")
        with self.store._connection() as db:
            db.execute("UPDATE guidance_revisions SET updated_at=86400 WHERE id=1")
        self.store.save_commitment({"title": "Approve pilot"})
        self.edit(text, 1, commitment_ids=[1])
        item, = guidance_tool.context(self.start("What are my goals?", "planning"))["items"]
        self.assertEqual(item["saved_on"], "1970-01-01")
        self.assertEqual(item["revision"], 2)
        self.store.complete(self.task, "Checked.")
        self.edit("For this week, prioritize the workshop.", 2)
        item, = guidance_tool.context(self.start("Review my goals.", "planning"))["items"]
        self.assertNotEqual(item["saved_on"], "1970-01-01")

    def test_only_personal_saves_can_stage_horizons_and_links_survive_edits(self):
        text = "My short-term goal is to launch the pilot."
        self.start(text)
        for horizon in ("", "unknown", True):
            with self.assertRaises(ValueError):
                self.stage(text, horizon=horizon)
        with self.assertRaises(ValueError):
            self.stage(text, scope="assignment", horizon="short")
        self.assertEqual(self.stage(text, horizon="short")["horizon"], "short")
        self.assertEqual(self.active(), [])
        self.save()
        goal, = self.active()
        self.assertEqual((goal["source_turn_id"], goal["horizon"], goal["links"]), (self.turn, "short", []))
        self.store.save_commitment({"title": "Approve pilot"})
        self.edit(text, 1, commitment_ids=[1])
        edited = "Change my pilot goal to launch two pilots."
        self.start(edited, "goal:1:2")
        self.stage(edited, 2)
        self.save()
        self.assertEqual(self.active()[0]["commitment_ids"], [1])
        self.assertEqual(self.active()[0]["horizon"], "short")
        retirement = "Retire the pilot goal."
        self.start(retirement, "goal:1:3")
        with self.assertRaises(ValueError):
            self.stage(retirement, 3, action="retire", horizon="short")
        self.stage(retirement, 3, action="retire")
        self.save()
        self.assertEqual(self.active(), [])
        self.assertEqual(self.store.guidance_history(1)[-1]["commitment_ids"], [1])

    def test_legacy_upgrade_keeps_shape_and_metadata_only_edits_invalidate_stale_turns(self):
        text = "My short-term goal is to ship a pilot."
        self.edit(text)
        baseline = self.store.list_guidance()
        self.start("Prefer brief answers.")
        self.stage("Prefer brief answers.")
        with self.store._connection() as db:
            db.execute("DROP TABLE goal_links")
            db.execute("DROP TABLE goal_revisions")
            # Pre-goal databases can contain a pending legacy write without a horizon.
            db.execute("CREATE TABLE IF NOT EXISTS staged_guidance(turn_id INTEGER NOT NULL,excerpt TEXT)")
            db.execute("INSERT INTO staged_guidance(turn_id,excerpt) VALUES(?,?)", (self.turn, "Prefer brevity."))
        self.store.initialize()
        self.assertEqual(self.store.guidance_history(1), baseline)
        self.assertEqual(self.store.list_guidance(), baseline)
        self.assertEqual(self.store.get_task(self.task)["guidance_proposals"], [])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM staged_guidance").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guidance_proposals").fetchone()[0], 0)
        with self.assertRaises(InactiveTurn):
            self.store.complete(self.task, "Stale.", turn_id=self.turn)
        snapshot = self.start("Change preference #1 to " + text)
        self.stage(text, 1, horizon="short")
        self.edit(text, 1, horizon="long")
        with self.assertRaises(RevisionConflict):
            self.store.complete(self.task, "Review the change.", guidance_snapshot=snapshot)
        self.assertEqual(self.active()[0]["horizon"], "long")
        self.store.stop_turn(self.task, self.turn)
        self.start(text)
        with self.assertRaises(ValueError):
            self.stage(text, 2, horizon="medium")
        self.store.stop_turn(self.task, self.turn)
        self.start("Update goal #1. Ship a pilot.", "goal:1:2")
        self.stage("Ship a pilot.", 2, horizon="medium")
        self.store.complete(self.task, "Ready for review.")
        self.assertEqual(self.active()[0]["horizon"], "long")
        updated = "My medium-term goal is to ship a pilot."
        self.start("Update goal #1 to " + updated, "goal:1:2")
        self.stage(updated, 2, horizon="medium")
        self.save()
        self.assertEqual(self.active()[0]["horizon"], "medium")
