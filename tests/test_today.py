"""Exercise the home page through HTTP with real on-disk state and no worker."""

import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from tests.briefing_fixture import FIXED_NOW, RETIREMENT_BRIEF, TABLE_ANSWER, seed_briefing, seed_table
from tests.test_connected_workflow import Links
from work_agent.storage import Store
from work_agent.web import create_app


class TodayTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "", "WORK_AGENT_DISPLAY_NAME": ""}))
        self.now = datetime(2026, 12, 14, 17, tzinfo=UTC)
        self.client = self.enterContext(TestClient(create_app(root, clock=lambda: self.now)))
        self.store = Store(root)

    def home(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        return page.text

    def running(self, request):
        task = self.store.submit(request, {})
        self.assertEqual(self.store.claim(), task)
        return task, self.store.get_run(task)["turn_id"]

    def test_opening_home_uses_pacific_time_and_never_starts_a_review(self):
        morning = self.home()
        self.assertIn('id="today"', morning)
        self.assertIn('id="briefing"', morning)
        self.assertIn("Good morning", morning)
        self.assertNotIn("Andrew", morning)
        self.now = datetime(2026, 12, 15, 3, 15, tzinfo=UTC)
        with patch.dict(os.environ, {"WORK_AGENT_DISPLAY_NAME": "Ari & Co"}):
            evening = self.home()
        self.assertIn("Good evening", evening)
        self.assertIn("Ari &amp; Co", evening)
        self.assertIn("december 14", evening.lower())
        self.assertEqual(self.store.list_tasks(), [])

    def test_links_to_current_commitments_without_changing_them(self):
        item = self.store.save_commitment({"title": "Review plan", "due_date": "2026-12-14"})
        self.store.save_commitment({"title": "Review <draft>"}, item_id=item["id"], expected_revision=1)
        waiting = self.store.save_commitment({"title": "Supply roster", "owner": "Sam", "status": "waiting"})
        before = self.store.commitments_snapshot()
        page = self.home()
        self.assertIn("Review &lt;draft&gt;", page)
        self.assertNotIn("Review plan", page)
        self.assertIn("Supply roster", page)
        paths = {urlsplit(href).path for href in Links(page).hrefs}
        for saved in (item, waiting):
            self.assertIn(f'/commitments/{saved["id"]}', paths)
        self.assertEqual(self.store.commitments_snapshot(), before)
        self.assertEqual(self.store.list_tasks(), [])

    def test_published_file_links_pin_the_latest_edit_while_another_file_is_outstanding(self):
        task, turn = self.running("Prepare the delivery records.")
        self.store.expect_files(task, ["note.md", "rows.csv"], turn_id=turn)
        self.store.stage(task, "note.md", "Original", turn_id=turn)
        file_url = f"/tasks/{task}/artifacts/"
        self.assertNotIn(file_url, self.home())
        self.store.complete(task, "Note saved.", turn_id=turn)
        self.store.save_markdown(task, "note.md", "Manual edit", expected_revision=1)
        history = self.store.run_history(task)
        page = self.home()
        self.assertIn("Outstanding", page)
        self.assertIn("rows.csv", page)
        links = [href for href in Links(page).hrefs if file_url in href]
        self.assertFalse(any("rows.csv" in href for href in links))
        pinned = [href for href in links if "?revision=" in href]
        self.assertEqual([urlsplit(href).query for href in pinned], ["revision=2"])
        self.assertTrue(pinned[0].endswith(file_url + "note.md?revision=2"))
        self.assertIn("Manual edit", self.client.get(pinned[0]).text)
        self.assertEqual(self.store.run_history(task), history)

    def test_stopping_a_source_watch_returns_the_question_to_the_user(self):
        task, turn = self.running("Wait for the freight rate.")
        watch = self.store.wait_for_evidence(task, "How much is freight?", turn_id=turn,
                                             source_tool="mcp_vendor__rates", condition="Rate published", now=self.now)
        active = self.home()
        self.assertIn("Waiting for evidence", active)
        self.assertNotIn("Waiting for your input", active)
        self.store.stop_watch(watch, now=self.now)
        stopped = self.home()
        self.assertNotIn("Waiting for evidence", stopped)
        self.assertIn("Waiting for your input", stopped)
        self.assertIn(f"/tasks/{task}", stopped)

    def test_direct_question_needs_a_user_answer(self):
        task, turn = self.running("Prepare a forecast.")
        self.store.wait_for_input(task, "Which quarter?", turn_id=turn)
        page = self.home()
        self.assertIn("Waiting for your input", page)
        self.assertIn("Which quarter?", page)
        self.assertIn(f"/tasks/{task}", page)
        self.assertNotIn("Waiting for evidence", page)

    def test_only_active_schedule_shows_an_upcoming_run(self):
        schedule = self.store.create_schedule("Write a brief.", 1, "15:25", now=self.now)
        for n in range(5):
            self.store.save_commitment({"title": f"Due soon {n}", "due_date": "2026-12-14"})
        due = datetime(2026, 12, 15, 23, 25, tzinfo=UTC)
        page = self.home()
        self.assertIn("Weekly responsibility", page)
        self.assertIn(f'data-next-run-at="{int(due.timestamp())}"', page)
        self.store.stop_schedule(schedule, now=self.now)
        self.assertNotIn("data-next-run-at=", self.home())

    def test_completed_only_still_offers_a_first_brief(self):
        self.store.save_commitment({"title": "Already delivered", "status": "done"})
        page = self.home()
        self.assertIn("Run morning brief", page)
        self.assertNotIn("Already delivered", page)

    def test_brief_expires_on_next_pacific_day_or_changed_priorities(self):
        task = self.store.start_commitment_review("morning")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.record_commitment_review_read(task, turn, 0)
        self.store.complete(task, "Plan the conference first.", turn_id=turn)
        with self.store._connection() as db:
            db.execute("UPDATE turns SET created_at=? WHERE id=?", ("2026-12-14T16:30:00.000Z", turn))
        self.assertIn("Plan the conference first.", self.home())
        self.now = datetime(2026, 12, 15, 8, tzinfo=UTC)
        self.assertNotIn("Plan the conference first.", self.home())
        self.now = datetime(2026, 12, 15, 7, 59, tzinfo=UTC)
        self.assertIn("Plan the conference first.", self.home())
        self.assertEqual(self.client.post("/memory", data={"scope": "personal", "text": "Prioritize an earlier deadline."}).status_code, 200)
        self.assertNotIn("Plan the conference first.", self.home())
        self.assertIn("Plan the conference first.", self.client.get(f"/tasks/{task}").text)

    def test_reopen_pinned_links_from_the_saved_retirement_brief(self):
        self.now = FIXED_NOW
        task = seed_briefing(self.store)
        urls = ["/commitments/1#revision-2", "/commitments/2#revision-2", "/memory/1#revision-2",
                "/commitments/3#revision-1", "/memory/2#revision-1"]
        for page in (self.home(), self.client.get(f"/tasks/{task}").text):
            result = page.split('<div class="artifact-markdown', 1)[1].split("</div>", 1)[0]
            self.assertEqual(Links(result).hrefs, urls)
        for url in urls:
            dest = self.client.get(url)
            self.assertEqual(dest.status_code, 200)
            self.assertIn(f'id="{urlsplit(url).fragment}"', dest.text)
        self.assertEqual(self.store.run_history(task)["turns"][0]["response"], RETIREMENT_BRIEF)
        self.assertEqual(RETIREMENT_BRIEF.count("\u200b"), 5)

    def test_browser_return_version_is_opaque_read_only_and_follows_today(self):
        self.now = FIXED_NOW
        brief = seed_briefing(self.store)
        before = self.store.run_history(brief)

        def version():
            response = self.client.get("/today/version")
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(set(response.json()), {"version"})
            value = response.json()["version"]
            self.assertRegex(value, "^[a-f0-9]{64}$")
            self.assertIn(f'data-version="{value}"', self.home())
            return value

        values = [version()]
        self.assertEqual(version(), values[0])
        self.store.save_commitment({"title": "Changed agenda"}, item_id=1, expected_revision=2)
        values.append(version())
        self.store.edit_guidance(item_id=1, expected_revision=2, text="Launch the revised pilot.",
                                 horizon="short", commitment_ids=[2])
        values.append(version())
        question, turn = self.running("Forecast")
        values.append(version())
        self.store.wait_for_input(question, "When?", turn_id=turn)
        values.append(version())
        self.now = datetime(2026, 12, 16, 8, tzinfo=UTC)
        values.append(version())
        self.assertEqual(len(set(values)), len(values))
        self.assertEqual(len(self.store.list_tasks()), 3)
        self.assertEqual(self.store.run_history(brief), before)

    def test_multiple_questions_and_waiting_items_never_displace_urgent_work(self):
        self.now = FIXED_NOW
        for name in ("North", "South"):
            question, turn = self.running(name)
            self.store.wait_for_input(question, "What freight?", turn_id=turn)
        for day in (10, 11, 12):
            self.store.save_commitment(dict(title=f"Partner {day}", owner="Pat", status="waiting",
                                            due_date=f"2026-12-{day}"))
        for day in (15, 14):
            for label in ("Budget", "Pilot", "Agenda"):
                self.store.save_commitment(dict(title=f"{label} {day}", due_date=f"2026-12-{day}"))
        self.store.save_commitment(dict(title="Finished", due_date="2026-12-15", status="done"))
        before = self.store.commitments_snapshot()
        page = self.home()
        lead = page.split('id="briefing"', 1)[1].split('id="compose"', 1)[0]
        self.assertEqual(lead.count("data-reply-task="), 2)
        self.assertIn("2 questions need your input", lead)
        self.assertNotIn("Partner", lead)
        self.assertNotIn("Finished", lead)
        self.assertNotIn("data-focus-item=", lead)
        current, late = lead.split('data-deadlines="today"')[1].split('data-deadlines="overdue"')
        for section, day, label in ((current, 15, "due today"), (late, 14, "overdue")):
            self.assertIn(f"1 more {label}", section)
            self.assertEqual(section.count('class="due-link"'), 3)
            for title in ("Budget", "Pilot", "Agenda"):
                self.assertIn(f"{title} {day}", section)
        self.assertEqual(self.store.commitments_snapshot(), before)

    def test_deadline_and_its_history_remain_actionable_beside_a_saved_brief(self):
        self.now = FIXED_NOW
        task = seed_briefing(self.store)
        history = self.store.run_history(task)
        page = self.home()
        card, rest = page.split('id="briefing"', 1)[1].split('<details class="saved-brief"')
        self.assertIn(f'data-brief-id="{task}">', rest)
        self.assertIn("Prepare the forum agenda", card)
        self.assertIn("Alex", card)
        self.assertIn("Due today", card)
        self.assertIn("December 22", card)
        self.assertIn("December 15", card)
        self.assertIn("Read briefing", rest)
        self.assertIn(f'{task}">Open saved assignment', rest)
        self.assertNotIn("Last morning brief", rest)
        assignments = page.split('id="history"', 1)[1]
        self.assertIn("Morning brief 2", assignments)
        self.assertIn("Morning brief 1", assignments)
        self.assertIn("No commitment changes", assignments)
        self.assertIn("Approve the pilot plan · Marked done · Unconfirmed", assignments)
        self.assertIn("Marked done · Unconfirmed", rest)
        self.assertIn("Waiting on Morgan", rest)
        priority, deadline = card.split('data-focus-item=', 1)
        self.assertIn('class="brief-priority" data-current-brief', priority)
        self.assertEqual(Links(priority).hrefs, ["/commitments/1#revision-2"])
        urls = Links(deadline).hrefs
        self.assertEqual([urlsplit(url).query for url in urls], ["from=today", "from=today"])
        self.assertEqual(urlsplit(urls[1]).fragment, "revision-2")
        detail = self.client.get(urls[0]).text
        self.assertIn('id="revision-2"', detail)
        self.assertIn('/#briefing', detail)
        self.assertEqual(history, self.store.run_history(task))

        question, turn = self.running("Prepare a forecast.")
        self.store.wait_for_input(question, "Which quarter?", turn_id=turn)
        waiting = self.home()
        self.assertLess(waiting.index("Which quarter?"), waiting.index("Read briefing"))
        self.assertNotIn("data-focus-item=", waiting)
        self.assertIn("Reply or attach files", waiting)
        self.assertIn('Moved from <time datetime="2026-12-22">December 22', waiting)
        self.assertIn("/commitments/1?from=today", waiting)

    def test_long_source_shows_actual_quote_and_manual_change_labels_earlier_evidence(self):
        quote = "Sam will send the memo."
        original = "Unrelated discussion. " * 25 + quote
        task = self.store.submit("Track it.", {"notes.txt": original.encode()}, personal_context="maintain")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.stage_commitment(task, turn, {"title": "Send memo", "due_date": "2026-12-09"},
                                    source_file="notes.txt", source_line=1, source_excerpt=quote)
        self.store.complete(task, "Saved.", turn_id=turn)
        self.assertIn(f"<blockquote>{quote}</blockquote>", self.home())
        self.store.save_commitment({"due_date": "2026-12-11"}, item_id=1, expected_revision=1)
        page = self.home()
        self.assertIn("Earlier source", page)
        self.assertNotIn(quote, page)
        self.assertIn("notes.txt#L1", page)
        self.assertIn("December 11", page)
        self.assertIn("December 9", page)

    def test_single_composer_moves_to_top_for_reuse_and_keeps_the_pinned_file(self):
        task = seed_table(self.store)
        home = self.home()
        self.assertLess(home.index('id="briefing"'), home.index('id="compose"'))
        reuse = f"/tasks/{task}/uploads/warehouse.csv/new-assignment"
        page = self.client.get(reuse).text
        self.assertLess(page.index('id="compose"'), page.index('id="briefing"'))
        self.assertIn(f'action="http://testserver{reuse}"', page)
        self.assertIn("warehouse.csv · Original upload", page)
        for html in (home, page):
            for field in ("files", "request", "compose"):
                self.assertEqual(html.count(f'id="{field}"'), 1)
            self.assertIn('method="post" enctype="multipart/form-data"', html)
            self.assertIn('type="file" multiple', html)

    def test_six_column_answer_preserves_identifiers_and_every_source_link(self):
        task = seed_table(self.store)
        page = self.client.get(f"/tasks/{task}").text
        self.assertIn("/static/reading.js", page)
        table = page.split("<table>", 1)[1].split("</table>", 1)[0]
        self.assertEqual(table.count("</th>"), 6)
        for value in ("731", "A-19", "000731"):
            self.assertEqual(table.count(f"<code>{value}</code>"), 1)
        links = Links(table).hrefs
        self.assertEqual(len(links), 11)
        self.assertEqual(len(set(links)), 9)
        for link in set(links):
            source = self.client.get(link)
            self.assertEqual(source.status_code, 200)
            self.assertIn(f'id="{urlsplit(link).fragment}"', source.text)
            if link.endswith("/warehouse.csv#L5"):
                self.assertIn("000731,8", source.text.split('id="L5"', 1)[1].split("</li>", 1)[0])
        self.assertTrue(any(link.endswith("/warehouse.csv#L5") for link in links))
        self.assertEqual(self.store.run_history(task)["turns"][0]["response"], TABLE_ANSWER)

    def test_assignments_back_links_open_the_history_section(self):
        task = seed_table(self.store)
        history = self.home().split('id="history"', 1)[1]
        self.assertIn(f"/tasks/{task}", history)
        for path in (f"/tasks/{task}", "/commitments", "/methods", "/memory", "/notes",
                     "/repair-proposals", "/responsibility", "/watches"):
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertIn(f'href="{page.url.join("/#history")}">← Assignments</a>', page.text)

    def test_invisible_prefix_repair_is_limited_to_pinned_internal_destinations(self):
        invalid = ("/memory/3", "/commitments/1#revision-0", "/memory/1#revision-9223372036854775808",
                   "/commitments/1#revision-2?x=3", "/memory/2#revision-1/extra", "https://example.org/",
                   "//example.org/memory/1#revision-1", "/memory/1#revision-\u200b2", "../uploads/note.txt#L1")
        task, turn = self.running("Check the result.")
        answer = " ".join(f"[skip](\u200b{url})" for url in invalid)
        self.store.complete(task, answer + " `[code](\u200b/memory/1#revision-2)`", turn_id=turn)
        result = self.client.get(f"/tasks/{task}").text.split('<div class="artifact-markdown">')[1].split("</div>")[0]
        self.assertEqual(Links(result).hrefs, [])
        self.assertIn("<code>[code](\u200b/memory/1#revision-2)</code>", result)

    def test_repeated_briefs_and_intake_requests_have_distinct_history_links(self):
        for number in (1, 2):
            task = self.store.start_commitment_review("morning")
            self.store.submit("Track my promises.", {f"visit-{number}.txt": b"Agenda"})
            with self.store._connection() as db:
                db.execute("UPDATE tasks SET created_at=? WHERE id=?", ("2026-12-15T07:45:00Z", task))
        history = self.home().split('id="history"', 1)[1]
        self.assertEqual(history.count("Dec 14, 2026 · 11:45 PM PST"), 2)
        self.assertLess(history.index("Morning brief 2"), history.index("Morning brief 1"))
        self.assertLess(history.index("visit-2.txt"), history.index("visit-1.txt"))
        self.assertEqual(history.count("Track my promises."), 2)

    def test_priority_quotes_the_saved_decision_before_the_distinct_calendar_deadline(self):
        self.now = FIXED_NOW
        self.store.save_commitment({"title": "Agenda", "owner": "Alex", "due_date": "2026-12-22"})
        self.store.save_commitment({"title": "Launch review"})
        task = self.store.start_commitment_review("morning")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.record_commitment_review_read(task, turn, 2)
        answer = ("**Start with [the launch review][step].** It supports the pilot.\n\n"
                  "Then work on the agenda.\n\n[step]: /commitments/2#revision-1")
        self.store.complete(task, answer, turn_id=turn)
        with self.store._connection() as db:
            db.execute("UPDATE turns SET created_at=? WHERE id=?", (FIXED_NOW.isoformat(), turn))
        history = self.store.run_history(task)
        page = self.home()
        lead, calendar = page.split('class="priority-text">')[1].split('data-focus-item="1"', 1)
        self.assertIn("It supports the pilot.", lead)
        self.assertEqual(Links(lead).hrefs, ["/commitments/2#revision-1"])
        self.assertNotIn("Then work on the agenda", lead)
        self.assertIn("Next deadline", calendar)
        self.assertIn("December 22", calendar)
        self.assertIn("Then work on the agenda", calendar)
        self.assertEqual(history, self.store.run_history(task))
        self.store.save_commitment({"due_date": "2026-12-15"}, item_id=1, expected_revision=1)
        page = self.home()
        self.assertNotIn("brief-priority", page)
        self.assertNotIn("It supports the pilot.", page)
        self.assertIn("Last morning brief", page)

    def test_stale_brief_does_not_promote_the_most_recent_edit(self):
        self.store.save_commitment({"title": "Review Alder"})
        self.store.save_commitment({"title": "Review Birch"})
        task = self.store.start_commitment_review("morning")
        self.assertEqual(self.store.claim(), task)
        turn = self.store.get_run(task)["turn_id"]
        self.store.record_commitment_review_read(task, turn, 2)
        self.store.complete(task, "Birch first.", turn_id=turn)
        with self.store._connection() as db:
            db.execute("UPDATE turns SET created_at=? WHERE id=?", ("2026-12-14T16:30:00Z", turn))
        self.assertIn("Birch first.", self.home())
        self.store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Alder wins ties.")
        history = self.store.run_history(task)
        for _ in range(2):
            page = self.home()
            self.assertNotIn("Birch", page.split('id="briefing"', 1)[1].split("</section>", 1)[0])
            self.assertIn("Refresh briefing", page)
            self.assertIn("Last morning brief", page)
        self.assertEqual(history, self.store.run_history(task))
        self.assertEqual(len(self.store.list_tasks()), 1)
        self.assertIn("Birch first.", self.client.get(f"/tasks/{task}").text)
