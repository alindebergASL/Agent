from pathlib import Path
import tempfile
import unittest

from work_agent.commitments import BRIEF_CHANGE_LIMIT, BRIEF_DONE_LIMIT, BRIEF_OPEN_LIMIT
from work_agent.storage import Store


class MorningBriefStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()

    def review(self, kind, cursor, *, complete=True):
        task = self.store.start_commitment_review(kind)
        self.assertEqual(self.store.claim(), task)
        run = self.store.get_run(task)
        self.assertTrue(run["commitment_review"])
        self.assertEqual(run["morning_brief"], kind == "morning")
        self.store.record_commitment_review_read(task, run["turn_id"], cursor)
        if complete:
            self.store.complete(task, "Reviewed.", turn_id=run["turn_id"])
        else:
            self.store.stop_turn(task, run["turn_id"])
        return task

    def test_first_brief_includes_local_yesterday_and_retains_older_open_work(self):
        old, yesterday, recent = [self.store.save_commitment({"title": title})
                                  for title in ("Existing work", "At midnight", "Later change")]
        # Spring forward occurred on March 8. Midnight was still PST even
        # though the brief itself runs in PDT on March 9.
        with self.store._connection() as db:
            db.executemany("UPDATE commitment_revisions SET updated_at=? WHERE id=?", [
                ("2026-03-08T07:59:59.999Z", old["id"]),
                ("2026-03-08T08:00:00.000Z", yesterday["id"]),
                ("2026-03-09T10:00:00.000Z", recent["id"]),
            ])
        first = self.store.morning_brief_snapshot("2026-03-09")
        self.assertEqual(first["window"], dict(since_date="2026-03-08", timezone="America/Los_Angeles",
                                               previous_brief_task_id=None, previous_attention_task_id=None))
        self.assertEqual([row["id"] for row in first["changes"]], [yesterday["id"], recent["id"]])
        self.assertEqual({row["id"] for row in first["items"]}, {old["id"], yesterday["id"], recent["id"]})

        self.review("morning", first["cursor"], complete=False)
        self.assertEqual(self.store.morning_brief_snapshot("2026-03-09"), first)
        attention = self.review("attention", recent["sequence"])
        self.store.initialize()
        after_attention = self.store.morning_brief_snapshot("2026-03-09")
        self.assertEqual(after_attention["items"], first["items"])
        self.assertEqual(after_attention["changes"], [])
        self.assertIsNone(after_attention["window"]["since_date"])
        self.assertEqual(after_attention["window"]["previous_attention_task_id"], attention)
        morning = self.review("morning", first["cursor"])
        repeat = self.store.morning_brief_snapshot("2026-03-09")
        self.assertEqual(repeat["changes"], [])
        self.assertEqual(repeat["window"]["previous_brief_task_id"], morning)

        # An edit after a completed snapshot stays visible even if ten days pass.
        changed = self.store.save_commitment({"status": "done"}, item_id=old["id"], expected_revision=1)
        with self.store._connection() as db:
            db.execute("UPDATE commitment_revisions SET updated_at=? WHERE sequence=?",
                       ("2026-03-09T11:00:00.000Z", changed["sequence"]))
        later = self.store.morning_brief_snapshot("2026-03-19")
        change, = later["changes"]
        self.assertEqual((change["id"], change["status"], change["previous"]["status"]), (old["id"], "done", "open"))
        self.assertIsNone(later["window"]["since_date"])
        self.assertEqual(later["latest_review_task_id"], attention)
        self.review("morning", later["cursor"])
        self.assertEqual(self.store.commitments_snapshot()["reviewed_cursor"], changed["sequence"])

    def test_switching_review_types_preserves_unread_backlog_and_inflight_edits(self):
        for index in range(24):
            self.store.save_commitment({"title": f"Update {index}"})
        first = self.store.commitment_review_snapshot(20)
        self.assertEqual(first["remaining_changes"], 4)
        attention = self.review("attention", first["cursor"])
        with self.store._connection() as db:
            db.execute("UPDATE commitment_revisions SET updated_at='2024-01-01T12:00:00.000Z'")
        pending = self.store.morning_brief_snapshot("2026-12-16")
        self.assertEqual([row["sequence"] for row in pending["changes"]], [21, 22, 23, 24])
        self.assertEqual(pending["window"]["previous_attention_task_id"], attention)
        self.review("morning", pending["cursor"], complete=False)
        self.assertEqual(self.store.commitment_review_snapshot(20)["changes"], pending["changes"])
        late = self.store.save_commitment({"title": "Added while the brief was being written"})
        morning = self.review("morning", pending["cursor"])
        # A previously issued lower snapshot completing late cannot roll back coverage.
        self.review("attention", first["cursor"])
        again = self.store.commitment_review_snapshot(20)
        self.assertEqual(again["window"]["previous_brief_task_id"], morning)
        self.assertEqual([row["sequence"] for row in again["changes"]], [late["sequence"]])

    def test_failed_review_does_not_hide_edits_from_either_view(self):
        first = self.store.save_commitment({"title": "Write the agenda"})
        self.review("morning", first["sequence"])
        change = self.store.save_commitment({"due_date": "2026-12-22"}, item_id=1, expected_revision=1)
        task = self.store.start_commitment_review("attention")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.record_commitment_review_read(task, turn, change["sequence"])
        self.store.fail(task, "Model failed", turn_id=turn)
        self.store.initialize()
        for page in (self.store.morning_brief_snapshot("2026-12-18"), self.store.commitment_review_snapshot(20)):
            self.assertEqual([r["sequence"] for r in page["changes"]], [change["sequence"]])
            self.assertIsNone(page["latest_review_task_id"])

    def test_older_revisions_stay_outside_empty_first_window(self):
        old = self.store.save_commitment({"title": "An existing obligation"})
        with self.store._connection() as db:
            db.execute("UPDATE commitment_revisions SET updated_at='2015-01-01T12:00:00.000Z'")
        first = self.store.morning_brief_snapshot("2026-04-01")
        self.assertEqual(first["changes"], [])
        self.assertEqual(first["cursor"], old["sequence"])
        self.review("morning", first["cursor"])
        self.assertEqual(self.store.morning_brief_snapshot("2026-04-01")["changes"], [])

    def test_large_lists_count_omissions_and_preserve_contiguous_unseen_changes(self):
        for i in range(BRIEF_OPEN_LIMIT):
            self.store.save_commitment({"title": f"Undated {i}"})
        first_action = self.store.save_commitment({"title": "Ship today", "due_date": "2026-05-08"})
        first_done = self.store.save_commitment({"title": "A previous delivery", "status": "done"})
        for i in range(BRIEF_DONE_LIMIT):
            self.store.save_commitment({"title": f"Newer delivery {i}", "status": "done"})
        first = self.store.morning_brief_snapshot("2020-01-01")
        self.assertEqual((first["other_open_items"], first["other_done_items"]), (1, 1))
        self.assertEqual(first["items"][0]["id"], first_action["id"])
        self.assertNotIn(first_done["id"], {row["id"] for row in first["items"]})
        self.assertEqual(len(first["changes"]), BRIEF_CHANGE_LIMIT)
        self.assertEqual(first["cursor"], first["changes"][-1]["sequence"])
        self.assertEqual(first["remaining_changes"], BRIEF_OPEN_LIMIT + BRIEF_DONE_LIMIT + 2 - BRIEF_CHANGE_LIMIT)
        added = self.store.save_commitment({"title": "Arrived during the brief"})
        self.review("morning", first["cursor"])
        later = self.store.morning_brief_snapshot("2030-01-01")
        self.assertEqual([row["sequence"] for row in later["changes"]],
                         list(range(first["cursor"] + 1, added["sequence"] + 1)))
        self.assertEqual(later["remaining_changes"], 0)

    def test_existing_review_rows_migrate_as_attention_reviews(self):
        old = self.store.save_commitment({"title": "Pre-upgrade commitment"})
        attention = self.review("attention", old["sequence"])
        with self.store._connection() as db:
            db.execute("ALTER TABLE commitment_reviews DROP COLUMN kind")
        self.store.initialize()
        current = self.store.commitments_snapshot()
        self.assertEqual(current["latest_review_task_id"], attention)
        self.assertEqual(current["reviewed_cursor"], old["sequence"])
        self.assertIsNone(current["latest_morning_brief_task_id"])
        morning = self.store.morning_brief_snapshot("2020-01-01")
        self.assertIsNone(morning["window"]["previous_brief_task_id"])
        self.assertEqual(morning["window"]["previous_attention_task_id"], attention)
        self.assertEqual(morning["changes"], [])
        self.assertEqual([row["id"] for row in morning["items"]], [old["id"]])

    def test_source_heading_is_a_bounded_excerpt_for_contextual_project_names(self):
        header = "Harbor office modernization — " + "Scope " * 80
        file = "notes.txt"
        task = self.store.submit("Track the decision", {file: (header + "\nApprove the move").encode()},
                                 personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Approve the move"}, source_file=file, source_line=2)
        self.store.complete(task, "Captured.", turn_id=turn)
        rows = self.store.morning_brief_snapshot("2020-01-01")["items"]
        self.store.add_commitment_review_context(rows)
        self.assertNotIn("source_first_line", rows[0])
        self.store.add_commitment_review_context(rows, morning_brief=True)
        self.assertEqual(rows[0]["source_first_line"], header[:240])
        self.assertEqual(rows[0]["source_context"], "Approve the move")

    def test_only_the_formal_action_starts_a_morning_brief(self):
        for typed in ("What changed since yesterday?", "What has changed since yesterday?", "WHAT changed since yesterday"):
            task = self.store.submit(typed, {})
            self.assertEqual(self.store.claim(), task)
            run = self.store.get_run(task)
            self.assertEqual(run["request"], typed)
            self.assertFalse(run["morning_brief"])
            self.assertFalse(run["commitment_review"])
            self.store.complete(task, "Ordinary answer.")
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM commitment_reviews").fetchone()[0], 0)

        task = self.store.start_commitment_review("morning")
        self.assertEqual(self.store.claim(), task)
        run = self.store.get_run(task)
        self.assertTrue(run["morning_brief"])
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.store.stage_commitment(task, run["turn_id"], {"title": "Unexpected write"})
        self.store.complete(task, "Checked.")

        # Files and pinned artifacts also leave the review window alone.
        upload_task = self.store.submit("What changed since yesterday?", {"notes.txt": b"A source"})
        self.assertEqual(self.store.claim(), upload_task)
        self.assertFalse(self.store.get_run(upload_task)["commitment_review"])
        self.store.stage(upload_task, "draft.md", "A draft")
        self.store.complete(upload_task, "Saved.")
        pinned = self.store.submit(typed, {}, prior_revision=(upload_task, "draft.md", 1))
        self.assertEqual(self.store.claim(), pinned)
        self.assertFalse(self.store.get_run(pinned)["commitment_review"])
        self.store.complete(pinned, "Compared.")
        longer = self.store.submit("What changed since yesterday in the procurement notes?", {})
        self.assertEqual(self.store.claim(), longer)
        self.assertFalse(self.store.get_run(longer)["commitment_review"])

    def test_manual_completion_retains_promise_without_turning_it_into_confirmation(self):
        promise = "Lee will deliver a proposal."
        task = self.store.submit(promise, {}, personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Deliver proposal", "owner": "Lee"},
                                    source_excerpt=promise)
        self.store.complete(task, "Captured.", turn_id=turn)
        self.store.save_commitment({"status": "done"}, item_id=1, expected_revision=1)
        self.store.save_commitment({"title": "Deliver revised proposal"}, item_id=1, expected_revision=2)
        self.store.save_commitment({"status": "open"}, item_id=1, expected_revision=3)
        history = self.store.commitments_snapshot()["changes"]
        self.store.add_commitment_review_context(history, morning_brief=True)
        created, completed, renamed, reopened = history
        self.assertNotIn("completion_basis", created)
        self.assertNotIn("completion_basis", reopened)
        for row in (completed, renamed):
            self.assertEqual(row["source_context"], promise)
            self.assertEqual(row["completion_basis"], {"kind": "manual_status_only", "revision": 2})
        self.assertNotIn("status", renamed["field_changes"])

    def test_separate_confirmation_keeps_the_prior_dependency_evidence_and_revision_link(self):
        heading = "Transit dispatch"
        promise = "Lee will approve the route."
        dependency = "Until approval, the drivers cannot receive the route."
        task = self.store.submit("Track the approval", {"plan.txt": f"{heading}\n{promise} {dependency}".encode()},
                                 personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Approve route", "status": "waiting"},
                                    source_file="plan.txt", source_line=2, source_excerpt=promise)
        self.store.complete(task, "Captured.", turn_id=turn)
        saved = self.store.save_commitment({"owner": "Lee"}, item_id=1, expected_revision=1)
        self.review("morning", saved["sequence"])

        confirmation = "Lee approved the route."
        task = self.store.submit(confirmation, {}, personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"status": "done"}, item_id=1, expected_revision=2,
                                    source_excerpt=confirmation)
        self.store.complete(task, "Saved.", turn_id=turn)
        self.store.initialize()

        page = self.store.morning_brief_snapshot("2026-12-10")
        done, = page["items"]
        change, = page["changes"]
        self.store.add_commitment_review_context([done, change], morning_brief=True)
        self.assertEqual(done["source_context"], confirmation)
        self.assertEqual(done["completion_basis"], {"kind": "source_update", "revision": 3})
        self.assertEqual(change["field_changes"], {
            "status": {"from": "waiting", "to": "done", "editor_role": "agent"}})
        prior = done["prior_open_evidence"]
        self.assertEqual((prior["revision"], prior["item_url"]), (2, "/commitments/1#revision-2"))
        self.assertEqual(prior["source_context"], f"{promise} {dependency}")
        self.assertEqual((prior["source_first_line"], prior["source_file"], prior["source_line"]),
                         (heading, "plan.txt", 2))
        self.assertIs(change["prior_open_evidence"], prior)
        self.assertNotIn("prior_open_evidence", prior)
