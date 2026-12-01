import io
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import Workbook

from tests.test_office_documents import budget, packed
from work_agent.delivery_requests import explicit_outputs
from work_agent.office_documents import FORMATS
from work_agent.storage import InactiveTurn, MAX_ARTIFACT_BYTES, RevisionConflict, Store
from work_agent.web import create_app


class WorkbenchArtifactTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root)
        self.store.initialize()
        request = "Save budget.xlsx and note.md."
        self.task = self.store.submit(request, {})
        self.turn = self.claim()
        self.store.expect_files(self.task, explicit_outputs(request, {}), turn_id=self.turn)
        self.first = budget(8)

    def claim(self):
        self.assertEqual(self.store.claim(), self.task)
        return self.store.get_run(self.task)["turn_id"]

    def stage_book(self, raw, turn):
        self.store.stage_workbench_output(self.task, "budget.xlsx", raw, turn_id=turn)

    def test_recovery_preserves_edited_note_and_published_workbook_pins(self):
        self.store.stage(self.task, "note.md", "Initial note.")
        self.store.complete(self.task, "Saved the note.")
        recovery = self.claim()
        self.stage_book(self.first, recovery)
        self.store.save_markdown(self.task, "note.md", "Edited by user.", 1)
        self.store.initialize()
        self.assertIsNone(self.store.read_artifact(self.task, "budget.xlsx"))
        restarted = self.claim()
        self.assertEqual(self.store.get_run(self.task)["delivery_recovery"],
                         {"outstanding": ["budget.xlsx"], "saved": ["note.md"]})
        self.stage_book(self.first, restarted)
        self.store.complete(self.task, "Saved the workbook.", turn_id=restarted)
        self.assertEqual(self.store.get_task(self.task)["status"], "completed")
        self.assertEqual(self.store.read_artifact(self.task, "note.md"), b"Edited by user.")
        self.assertEqual(self.store.get_task(self.task)["deliveries"],
                         [{"name": "budget.xlsx", "saved": True}, {"name": "note.md", "saved": True}])

        self.store.follow_up(self.task, "Revise the budget.")
        next_turn = self.claim()
        self.assertEqual(self.store.read_run_artifact(self.task, next_turn, "budget.xlsx", original=True), self.first)
        projection = self.store.read_run_artifact(self.task, next_turn, "budget.xlsx")
        self.assertIn(b"'Rates'!B1\tnumber\t8", projection)
        revised = budget(12)
        self.stage_book(revised, next_turn)
        self.store.complete(self.task, "Updated.")
        self.store.initialize()
        self.assertEqual(self.store.read_run_artifact(self.task, next_turn, "budget.xlsx", original=True), self.first)

        other = self.store.submit("Look up the budget.", {}, prior_revision=(self.task, "budget.xlsx", 1))
        ref = self.store.get_task(other)["prior_artifacts"][0]["reference_id"]
        self.assertEqual(self.store.read_prior_artifact(other, ref), self.first)
        self.assertEqual(self.store.read_prior_text(other, ref), projection)
        found, = self.store.search_saved_work(other, "Demand", "artifact")
        self.assertEqual((found["source_task_id"], found["revision"]), (self.task, 2))
        self.assertIn("Demand", found["passage"]["text"])
        self.store.claim()
        path = f"/tasks/{self.task}/artifacts/budget.xlsx"
        self.store.stage(other, "analysis.md", f"[Original rate]({path}?revision=1#L4)")
        self.store.complete(other, "Cited the original rate.")
        # The dashboard, a citation from another assignment, and a file download
        # all resolve through their normal routes after opening a fresh app.
        with TestClient(create_app(self.root)) as client:
            self.assertIn(f'{path}?revision=1#L4', client.get(f"/tasks/{other}/artifacts/analysis.md").text)
            for query, raw, rate in (("", revised, 12), ("revision=1", self.first, 8)):
                preview = client.get(f"{path}?{query}")
                self.assertEqual(preview.status_code, 200)
                self.assertIn('id="L4"', preview.text)
                self.assertIn(f"!B1\tnumber\t{rate}", preview.text)
                download = client.get(f"{path}?{query}&download=1")
                self.assertEqual(download.headers["content-type"], FORMATS[".xlsx"])
                self.assertEqual(download.content, raw)

    def test_invalid_output_cannot_replace_a_staged_workbook(self):
        self.stage_book(self.first, self.turn)
        with self.assertRaises(ValueError):
            self.store.stage(self.task, "budget.xlsx", "Plain text")
        macro = io.BytesIO(self.first)
        with ZipFile(macro, "a") as archive:
            archive.writestr("xl/vbaProject.bin", b"test")
        for name, raw in (("budget.xlsx", b"plain text"), ("budget.xlsx", macro.getvalue()),
                          ("budget.xlsm", self.first), ("budget.docx", self.first),
                          ("../budget.xlsx", self.first), ("note.md", b"\xff"), ("rows.csv", b"x\x00y"),
                          ("budget.xlsx", b"x" * (MAX_ARTIFACT_BYTES + 1))):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.stage_workbench_output(self.task, name, raw, turn_id=self.turn)
        self.store.stage_workbench_output(self.task, "note.md", b"Note\r\n", turn_id=self.turn)
        self.store.complete(self.task, "Saved both.")
        self.assertEqual(self.store.read_artifact(self.task, "note.md"), b"Note\r\n")
        self.assertEqual(self.store.read_artifact(self.task, "budget.xlsx"), self.first)

    def test_workbook_can_link_to_web_sources(self):
        book = Workbook()
        cell = book.active["A1"]
        cell.value = "Supplier catalog"
        cell.hyperlink = "https://example.org/catalog"
        raw = packed(book)
        self.stage_book(raw, self.turn)
        cell.hyperlink = "file:///supplier/catalog"
        with self.assertRaisesRegex(ValueError, "non-web hyperlinks"):
            self.stage_book(packed(book), self.turn)
        self.store.stage(self.task, "note.md", "Source in the workbook.")
        self.store.complete(self.task, "Saved both.")
        self.assertEqual(self.store.read_artifact(self.task, "budget.xlsx"), raw)

    def test_conflict_and_correction_discard_both_representations(self):
        self.stage_book(self.first, self.turn)
        self.store.stage(self.task, "note.md", "One.")
        self.store.complete(self.task, "Saved.")
        self.store.follow_up(self.task, "Update both files.")
        turn = self.claim()
        self.stage_book(budget(30), turn)
        self.store.stage(self.task, "note.md", "Two.")
        self.store.save_markdown(self.task, "note.md", "Keep this edit.", 1)
        with self.assertRaises(RevisionConflict):
            self.store.complete(self.task, "Updated.", turn_id=turn)
        self.assertEqual(self.store.read_artifact(self.task, "budget.xlsx"), self.first)
        corrected = self.store.correct_turn(self.task, turn, "Leave both files as they are.")
        self.assertEqual(corrected, self.claim())
        with self.assertRaises(InactiveTurn):
            self.stage_book(budget(30), turn)
        self.store.stop_turn(self.task, corrected)
        self.store.initialize()
        self.assertEqual(self.store.artifact_revisions(self.task, "budget.xlsx"), [{"revision": 1, "author": "agent"}])
        with self.store._connection() as db:
            self.assertEqual(list(db.execute("SELECT * FROM staged_artifacts")), [])
            self.assertEqual(list(db.execute("PRAGMA foreign_key_check")), [])
