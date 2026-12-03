"""Same-day transfer of a successful script to a fresh assignment with renamed inputs."""

import csv
from hashlib import sha256
from html.parser import HTMLParser
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_saved_methods import complete, current_input
from tests.test_workbench_workflow import EXAMPLE, ReconcileModel, REQUEST, SCRIPT, UPLOADS, WORKBOOK
from work_agent.web import create_app
from work_agent.workbench import execute


SOURCE_CHECK = """\
import csv
with open('/inputs/orders.csv') as source:
    assert sum(int(row['ordered']) for row in csv.DictReader(source)) == 21
"""

ANSWER_REQUEST = "Here are the missing quantities."
SHORTAGES = "order_shortages.xlsx"
ALIAS = "order-shortfalls.xlsx"
CORRECTED = "warehouse-corrected.csv"
FRESH_REQUEST = "Which orders are still short? Save the workbook."
METHOD = {
    "title": "Find short orders from receipt and adjustment records",
    "scope": "Find short orders and report outstanding units from orders, receipts and signed adjustments.",
    "procedure": "Preserve order IDs as text, sum split receipts and adjustments, and cite the contributing rows.",
    "evidence": "Checked the three source orders and the signed adjustments against the published workbook.",
}
FRESH = EXAMPLE / "next-delivery"
FRESH_FILES = ("warehouse.csv", "corrections.csv", "purchasing.csv")
EXPECTED_SUMMARY = {
    "731": (9, 10, -3, 7, 2),
    "A-19": (5, 5, 0, 5, 0),
    "000731": (20, 11, 2, 13, 7),
}


class ScriptChoices(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "input" and values.get("name") == "python_step_id" and values.get("value"):
            self.ids.append(values["value"])


class TransferModel(ReconcileModel):
    """A scripted chooser; file inspection, method lookup and execution use the actual tools."""

    def respond(self, history, tools, instructions, *, max_tool_calls):
        task = current_input(history)
        if task["request"] not in {FRESH_REQUEST, ANSWER_REQUEST}:
            outputs = tool_outputs(history)
            if "declare" in outputs and "source-check" not in outputs:
                # A one-off check of the first delivery must stay outside the published program.
                return complete(call("source-check", "run_python", code=SOURCE_CHECK, output_name="",
                                     inputs=[{"source": "upload", "name": "orders.csv"}]))
            return super().respond(history, tools, instructions, max_tool_calls=max_tool_calls)
        receipts = tool_outputs(history)
        if "read-method" not in receipts:
            method, = (m for m in task["saved_methods"] if m["title"] == METHOD["title"])
            return complete(call("read-method", "read_method", method_id=method["id"]),
                            *[call("header-" + name, "read_file", file_id=name, start_line=1, line_count=1)
                              for name in task["uploaded_files"]])
        recovery = task.get("delivery_recovery")
        if "declare" not in receipts and not recovery:
            # Reproduce the second filename suggested on the real EC2 answer turn.
            name = ALIAS if task["request"] == ANSWER_REQUEST else SHORTAGES
            return complete(call("declare", "declare_deliverables", names=[name]))
        if "run-method" in receipts:
            receipt = receipts["run-method"]
            if receipt.get("error"):
                return complete(call("ask", "request_user_input", question="Please provide the received quantities."))
            return complete(answer("Saved the short-order workbook."))

        method = receipts["read-method"]
        headers = {
            name: set(next(csv.reader([receipts["header-" + name]["lines"][0]["text"]])))
            for name in task["uploaded_files"]
        }
        names = {}
        unmatched = []
        for slot in method["python"]["inputs"]:
            fit = [name for name, actual in headers.items() if set(slot["columns"]) <= actual]
            if len(fit) == 1:
                names[slot["name"]] = fit[0]
            else:
                unmatched.append(slot["name"])
        # One defective replacement can still be identified by elimination. The
        # app must independently catch its missing column before running the method.
        remaining = set(headers) - set(names.values())
        if unmatched:
            missing_slot, = unmatched
            replacement, = remaining
            names[missing_slot] = replacement
        bindings = [{"slot": slot, "source": "upload", "name": name} for slot, name in names.items()]
        output = SHORTAGES
        if recovery:
            output, = recovery["outstanding"]
        elif task.get("answer_deliveries"):
            output, = task["answer_deliveries"]["outstanding"]
        return complete(call("run-method", "run_saved_python", method_id=method["id"],
                             revision=method["revision"], inputs=bindings, output_name=output))


@unittest.skipUnless(os.environ.get("WORK_AGENT_WORKBENCH") == "1" or importlib.util.find_spec("wasi_python"),
                     "requires the optional Python workbench runtime")
class PythonMethodWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"WORK_AGENT_WORKBENCH": "1"}))
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def session(self):
        return TestClient(create_app(data_dir=self.data, model=TransferModel()))

    def submit(self, client, request, uploads):
        response = client.post("/tasks", data={"request": request},
                               files=[("files", (name, raw, "text/csv")) for name, raw in uploads.items()],
                               follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        return response.headers["location"]

    def wait_for(self, client, url, status):
        deadline = time.monotonic() + 120
        while True:
            history = client.get(url + "/history").json()
            if history["status"] not in {"queued", "running"}:
                self.assertEqual(history["status"], status, history)
                return history
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for {status}: {history}")
            time.sleep(0.05)

    def download(self, client, task, name=WORKBOOK):
        response = client.get(task + "/artifacts/" + name, params={"revision": 1, "download": 1})
        self.assertEqual(response.status_code, 200, response.text[:120])
        return response.content

    def verify_reconciliation(self, raw, uploads, warehouse):
        book = load_workbook(io.BytesIO(raw), read_only=True)
        try:
            rows = list(book["Summary"].rows)[1:]
            self.assertEqual(len(rows), len(EXPECTED_SUMMARY))
            self.assertEqual({r[0].value: tuple(c.value for c in r[1:]) for r in rows}, EXPECTED_SUMMARY)
            self.assertTrue(all(r[0].data_type == "s" for r in rows))
            evidence = []
            for name, header in (("purchasing.csv", "ordered"), (warehouse, "received"),
                                 ("corrections.csv", "adjustment")):
                for number, row in enumerate(csv.DictReader(io.StringIO(uploads[name].decode())), 2):
                    evidence.append((row["order_id"], f"{name}:{number}", int(row[header])))
            self.assertCountEqual(list(book["Source rows"].values)[1:], evidence)
        finally:
            book.close()

    def test_embedded_source_total_rejects_otherwise_valid_new_delivery(self):
        # Negative control for the EC2 failure. Even after writing an XLSX, a
        # stale assertion must fail the guest call rather than publish its bytes.
        code = SCRIPT + SOURCE_CHECK
        inputs = {name: (EXAMPLE / name).read_bytes() for name in UPLOADS}
        self.assertTrue(execute(code, inputs, WORKBOOK).output)
        inputs["orders.csv"] = (FRESH / "purchasing.csv").read_bytes()
        with self.assertRaisesRegex(ValueError, "AssertionError"):
            execute(code, inputs, WORKBOOK)

    def test_transfer_to_renamed_files_and_refuse_incompatible_schema(self):
        with self.session() as client:
            source = self.submit(client, REQUEST, {name: (EXAMPLE / name).read_bytes() for name in UPLOADS})
            history = self.wait_for(client, source, "completed")
            source_check = tool_outputs(history["turns"][-1]["steps"])["source-check"]
            self.assertTrue(source_check["ok"], source_check)
            self.assertNotIn("staged", source_check)
            original = self.download(client, source)
            form = client.get(source + "/save-method")
            candidates = ScriptChoices()
            candidates.feed(form.text)
            self.assertEqual(len(candidates.ids), 1, form.text)
            saved = client.post(source + "/save-method", data={**METHOD, "python_step_id": candidates.ids[0]},
                                follow_redirects=False)
            self.assertEqual(saved.status_code, 303, saved.text)
            method_url = saved.headers["location"]
            method_id = int(method_url.rsplit("/", 1)[-1])

        with self.session() as client:
            detail = client.get(method_url)
            self.assertEqual(detail.status_code, 200)
            self.assertIn("Python method · Revision 1", detail.text)
            self.assertIn(f'{source}/artifacts/{WORKBOOK}?revision=1"', detail.text)
            uploads = {name: (FRESH / name).read_bytes() for name in FRESH_FILES}
            fresh = self.submit(client, FRESH_REQUEST, uploads)
            history = self.wait_for(client, fresh, "completed")
            receipts = tool_outputs(history["turns"][-1]["steps"])
            used = receipts["run-method"]
            identity = used["method"]
            self.assertEqual((identity["id"], identity["revision"]), (method_id, 1))
            self.assertEqual(identity["sha256"], sha256(SCRIPT.encode()).hexdigest())
            self.assertRegex(used["bound_sha256"], r"^[0-9a-f]{64}$")
            self.assertNotEqual(used["bound_sha256"], identity["sha256"])
            self.assertEqual(identity["source_task_id"], source.rsplit("/", 1)[-1])
            self.assertEqual(identity["step_id"], int(candidates.ids[0]))
            self.assertEqual({i["name"]: i["sha256"] for i in used["inputs"]},
                             {name: sha256(data).hexdigest() for name, data in uploads.items()})
            raw = self.download(client, fresh, SHORTAGES)
            self.assertEqual(sha256(raw).hexdigest(), used["sha256"])
            self.verify_reconciliation(raw, uploads, "warehouse.csv")

            # No correct receipt quantities are available in this assignment.
            bad = self.submit(client, FRESH_REQUEST, {**uploads, "warehouse.csv": b"order_id\n731\n"})
            blocked = self.wait_for(client, bad, "waiting")
            rejected = tool_outputs(blocked["turns"][-1]["steps"])["run-method"]
            self.assertFalse(rejected["ok"])
            self.assertIn("received", rejected["error"])
            self.assertNotIn("staged", rejected)
            self.assertEqual(blocked["deliveries"], [{"name": SHORTAGES, "saved": False}])
            self.assertEqual(client.get(bad + "/artifacts/" + SHORTAGES).status_code, 404)

            response = client.post(bad + "/answer", follow_redirects=False,
                                   data={"request": ANSWER_REQUEST, "turn_id": blocked["turns"][-1]["id"]},
                                   files={"files": (CORRECTED, uploads["warehouse.csv"], "text/csv")})
            self.assertEqual(response.status_code, 303, response.text)
            self.assertEqual(response.headers["location"], bad)
            completed = self.wait_for(client, bad, "completed")
            self.assertEqual([turn["kind"] for turn in completed["turns"]], ["initial", "answer"])
            self.assertEqual(completed["deliveries"], [{"name": SHORTAGES, "saved": True}])
            answer_receipts = tool_outputs(completed["turns"][-1]["steps"])
            self.assertIn("error", answer_receipts["declare"])
            replay = answer_receipts["run-method"]
            self.assertEqual((replay["method"]["id"], replay["method"]["revision"]), (method_id, 1))
            self.assertEqual(replay["staged"], SHORTAGES)
            corrected = self.download(client, bad, SHORTAGES)
            self.assertEqual(sha256(corrected).hexdigest(), replay["sha256"])
            self.verify_reconciliation(corrected, {**uploads, CORRECTED: uploads["warehouse.csv"]}, CORRECTED)
            self.assertEqual(client.get(bad + "/artifacts/" + SHORTAGES, params={"revision": 2}).status_code, 404)
            self.assertEqual(client.get(bad + "/artifacts/" + ALIAS).status_code, 404)
            corrected_page = client.get(bad + "/uploads/" + CORRECTED + "#L5")
            self.assertIn('id="L5"', corrected_page.text)
            self.assertIn("000731,8", corrected_page.text)
            for name, expected in (("warehouse.csv", b"order_id\n731\n"), (CORRECTED, uploads["warehouse.csv"])):
                evidence = client.get(bad + "/uploads/" + name, params={"download": 1})
                self.assertEqual(evidence.content, expected)
            self.assertEqual(self.download(client, source), original)
            self.assertEqual(self.download(client, fresh, SHORTAGES), raw)
