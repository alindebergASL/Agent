"""Exercise the Python workbench through the assignment form, worker, and saved-file routes."""

import hashlib
import html
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from tests.quote_fixture import answer, call, tool_outputs
from work_agent.storage import Store
from work_agent.web import create_app


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "workbench"
UPLOADS = ("orders.csv", "receipts.csv", "adjustments.csv")
WORKBOOK = "reconciled.xlsx"
REQUEST = (
    "Use Python to reconcile orders, receipts, and signed adjustments in the three uploaded CSVs. "
    "Preserve order IDs as text. Save reconciled.xlsx with a Summary sheet and a Source rows sheet."
)
MARKER = "Confirm the worker is available."
SCRIPT = """\
import csv
import xlsxwriter

totals = {}
evidence = []
for filename, field in (("orders.csv", "ordered"), ("receipts.csv", "received"),
                        ("adjustments.csv", "adjustment")):
    with open("/inputs/" + filename, encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        for record in reader:
            order = record["order_id"]
            quantity = int(record[field])
            counts = totals.setdefault(order, {"ordered": 0, "received": 0, "adjustment": 0})
            counts[field] += quantity
            evidence.append((order, f"{filename}:{reader.line_num}", quantity))

with xlsxwriter.Workbook("/outputs/reconciled.xlsx", {"in_memory": True}) as book:
    summary = book.add_worksheet("Summary")
    summary.write_row(0, 0, ("Order ID", "Ordered", "Receipts", "Adjustment", "Net received", "Outstanding"))
    for row, (order, counts) in enumerate(totals.items(), 1):
        net = counts["received"] + counts["adjustment"]
        summary.write_row(row, 0, (order, counts["ordered"], counts["received"],
                                   counts["adjustment"], net, counts["ordered"] - net))
    sources = book.add_worksheet("Source rows")
    sources.write_row(0, 0, ("Order ID", "Source row", "Quantity"))
    for row, record in enumerate(evidence, 1):
        sources.write_row(row, 0, record)
print(f"Reconciled {len(totals)} orders from {len(evidence)} source rows.")
"""


class ReconcileModel:
    def respond(self, history, tools, instructions, *, max_tool_calls):
        request = json.loads(next(item["content"] for item in reversed(history) if item.get("role") == "user"))
        outputs = tool_outputs(history)
        if request["request"] == MARKER:
            items = [answer("Worker available.")]
        elif "python" in outputs:
            if "error" in outputs["python"]:
                raise AssertionError(outputs["python"]["error"])
            items = [answer("Saved the workbook.")]
        elif "declare" in outputs:
            if "run_python" not in {tool.get("name") for tool in tools}:
                raise AssertionError("The worker did not offer run_python.")
            items = [call("python", "run_python", code=SCRIPT, output_name=WORKBOOK,
                          inputs=[{"source": "upload", "name": name} for name in request["uploaded_files"]])]
        else:
            items = [call("declare", "declare_deliverables", names=[WORKBOOK])]
        return {"status": "completed", "output": items}


@unittest.skipUnless(
    os.environ.get("WORK_AGENT_WORKBENCH") == "1" or importlib.util.find_spec("wasi_python"),
    "requires the optional Python workbench runtime",
)
class WorkbenchWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"WORK_AGENT_WORKBENCH": "1"}))
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def session(self):
        return TestClient(create_app(data_dir=self.data, model=ReconcileModel()))

    def start_reconciliation(self, client):
        files = [("files", (name, (EXAMPLE / name).read_bytes(), "text/csv")) for name in UPLOADS]
        result = client.post("/tasks", data={"request": REQUEST}, files=files, follow_redirects=False)
        self.assertEqual(result.status_code, 303, result.text)
        return result.headers["location"]

    def completed(self, client, url):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            response = client.get(url + "/history")
            self.assertEqual(response.status_code, 200, response.text)
            state = response.json()
            if state["status"] not in {"queued", "running"}:
                self.assertEqual(state["status"], "completed", state)
                return state
            time.sleep(0.05)
        self.fail(f"Timed out waiting for the worker: {state}")

    def check_workbook(self, data):
        book = load_workbook(io.BytesIO(data), read_only=True)
        try:
            self.assertEqual(book.sheetnames, ["Summary", "Source rows"])
            summary = book["Summary"]
            self.assertEqual(list(summary.values), [
                ("Order ID", "Ordered", "Receipts", "Adjustment", "Net received", "Outstanding"),
                ("000731", 12, 7, 1, 8, 4), ("731", 5, 5, -2, 3, 2), ("A-19", 4, 0, 0, 0, 4),
            ])
            self.assertEqual([summary[f"A{row}"].data_type for row in (2, 3)], ["s", "s"])
            self.assertEqual(list(book["Source rows"].values), [
                ("Order ID", "Source row", "Quantity"),
                ("000731", "orders.csv:2", 12), ("731", "orders.csv:3", 5), ("A-19", "orders.csv:4", 4),
                ("731", "receipts.csv:2", 5), ("000731", "receipts.csv:3", 4), ("000731", "receipts.csv:4", 3),
                ("000731", "adjustments.csv:2", 1), ("731", "adjustments.csv:3", -2),
            ])
        finally:
            book.close()

    def test_reconcile_uploads_reopen_cells_and_download_exact_revision_after_restart(self):
        with self.session() as client:
            url = self.start_reconciliation(client)
            state = self.completed(client, url)
            receipt = tool_outputs(state["turns"][-1]["steps"])["python"]
            self.assertIn("3 orders from 8 source rows", receipt["stdout"])
            expected_hashes = {name: hashlib.sha256((EXAMPLE / name).read_bytes()).hexdigest() for name in UPLOADS}
            self.assertEqual({item["name"]: item["sha256"] for item in receipt["inputs"]}, expected_hashes)
            artifact = url + "/artifacts/" + WORKBOOK
            self.assertIn(artifact, client.get(url).text)
            download = client.get(artifact, params={"revision": 1, "download": 1})
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.headers["content-type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            raw = download.content
            self.assertEqual(receipt["sha256"], hashlib.sha256(raw).hexdigest())
            self.check_workbook(raw)

        with self.session() as client:
            reopened = client.get(artifact, params={"revision": 1})
            self.assertEqual(reopened.status_code, 200)
            preview = html.unescape(reopened.text)
            for cell in ("'Summary'!A2\ttext\t000731", "'Summary'!F2\tnumber\t4",
                         "'Source rows'!B7\ttext\treceipts.csv:4"):
                self.assertIn(cell, preview)
            self.assertEqual(client.get(artifact, params={"revision": 1, "download": 1}).content, raw)
            self.assertEqual(client.get(artifact, params={"revision": 2}).status_code, 404)
            for name in UPLOADS:
                self.assertEqual(client.get(url + "/uploads/" + name, params={"download": 1}).content,
                                 (EXAMPLE / name).read_bytes())

    def test_stop_discards_late_execution_and_validation_results(self):
        from work_agent import office_documents, workbench

        for target, name in ((workbench, "execute"), (office_documents, "extract")):
            with self.subTest(pause_in=name):
                self.stop_during(target, name)

    def stop_during(self, target, name):
        paused, release, timed_out = Event(), Event(), Event()
        original = getattr(target, name)

        def pause():
            paused.set()
            if not release.wait(10):
                timed_out.set()
                raise RuntimeError(f"Stop did not return while {name} was paused.")

        def controlled_call(*args, **kwargs):
            # Hold a completed calculation, or pause inside the generated workbook parser.
            if name == "extract" and kwargs.get("generated"):
                pause()
            result = original(*args, **kwargs)
            if name == "execute":
                pause()
            return result

        with patch.object(target, name, side_effect=controlled_call), self.session() as client:
            url = self.start_reconciliation(client)
            try:
                self.assertTrue(paused.wait(90), client.get(url + "/history").json())
                active = client.get(url + "/history").json()["turns"][-1]
                stop = client.post(url + "/stop", data={"turn_id": active["id"]}, follow_redirects=False)
                self.assertEqual(stop.status_code, 303, stop.text)
                self.assertFalse(timed_out.is_set(), f"Stop blocked on {name}.")
                self.assertEqual(client.get(url + "/history").json()["status"], "stopped")
            finally:
                release.set()

            marker = client.post("/tasks", data={"request": MARKER}, follow_redirects=False)
            self.assertEqual(marker.status_code, 303)
            self.completed(client, marker.headers["location"])
            stopped = client.get(url + "/history").json()["turns"][-1]
            self.assertEqual(stopped["status"], "stopped")
            self.assertNotIn("python", tool_outputs(stopped["steps"]))
            self.assertEqual(client.get(url + "/artifacts/" + WORKBOOK).status_code, 404)
            with Store(self.data)._connection() as connection:
                self.assertIsNone(connection.execute(
                    "SELECT 1 FROM staged_artifacts WHERE turn_id = ?", (active["id"],)
                ).fetchone())


if __name__ == "__main__":
    unittest.main()
