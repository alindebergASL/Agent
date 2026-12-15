"""Open calculation evidence from the assignment, including a pinned CSV revision."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import quote, urlsplit

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call
from work_agent.storage import Store
from work_agent.web import create_app


class CSVReceiptTests(unittest.TestCase):
    def completed(self, client, url):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            page = client.get(url)
            if 'data-task-status="completed"' in page.text:
                return page.text
            self.assertRegex(page.text, 'data-task-status="(queued|running)"')
            time.sleep(.025)
        self.fail("Assignment did not complete.")

    def test_saved_receipts_require_a_matching_tool_and_an_immutable_workspace_row(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = Store(data)
        store.initialize()
        source = store.submit("Archive", {"receipts.csv": b"000731,8"})
        store.claim()
        store.complete(source, "Archived.")
        task = store.submit("Check", {}, prior_revision=(source, "receipts.csv", None))
        store.claim()
        pin, = store.get_task(task)["prior_artifacts"]
        target = f"../prior-artifacts/{pin['reference_id']}#L1"
        for label, url in (("accepted", target), ("wrong_tool", target), ("legacy", target),
                           ("unsafe", "https://outside.invalid/x.csv#L1"), ("unpinned", "../artifacts/a.csv#L1")):
            tool = "calculate" if label == "wrong_tool" else "calculate_with_evidence"
            store.record_step(task, {"type": "response", "response": {"output": [call(label, tool)]}})
            field = {"name": "n", "source_value": "8", "source_url": url, "interpretation": label}
            if label != "legacy":
                field["csv_column"] = 2
            store.record_step(task, {"type": "function_call_output", "call_id": label, "output": json.dumps(
                {"expression": "n", "result": "8", "inputs": [field]})})
        store.complete(task, "Checked.")
        with TestClient(create_app(data, Mock())) as client:
            page = client.get(f"/tasks/{task}").text
            self.assertIn("CSV calculations (1)", page)
            self.assertIn("accepted", page)
            self.assertIn(f'href="/tasks/{source}/uploads/receipts.csv#L1"', page)
            self.assertNotIn("outside.invalid", page)

    def test_only_successful_csv_calculations_appear_on_the_originating_turn(self):
        name = "dock & <west> #1.csv"
        upload = f"uploads/{quote(name, safe='')}#L2"
        saved = "artifacts/orders.csv?revision=1#L2"
        received = {"name": "received", "value": "8", "csv_column": 2, "source_url": "../" + upload,
                    "interpretation": "Received <script>alert(1)</script>"}
        ordered = {"name": "ordered", "value": "15", "csv_column": 2, "source_url": "../" + saved,
                   "interpretation": "Ordered quantity"}
        batches = [
            [call("save", "write_artifact", name="orders.csv", content="order,ordered\n000731,15")],
            [answer("Saved orders.")],
            [call("upload", "read_file", file_id=name, start_line=1, line_count=2),
             call("revision", "read_saved_artifact", name="orders.csv", start_line=1, line_count=2)],
            [call("bad", "calculate_with_evidence", expression="received", conditions=[],
                  inputs=[{**received, "source_url": "https://outside.invalid/x.csv#L2"}]),
             call("good", "calculate_with_evidence", expression="ordered - received", conditions=[],
                  inputs=[ordered, received])],
            [answer("Checked.")],
        ]
        model = Mock()
        model.respond.side_effect = [{"status": "completed", "output": batch} for batch in batches]
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with TestClient(create_app(data, model)) as client:
            response = client.post("/tasks", data={"request": "Save orders.csv."}, follow_redirects=False,
                                   files={"files": (name, b"order,<received>\n000731,8", "text/csv")})
            url = urlsplit(response.headers["location"]).path
            self.assertNotIn("CSV calculations", self.completed(client, url))
            reply = client.post(url + "/follow-up", data={"request": "How many remain?"}, follow_redirects=False)
            self.assertEqual(reply.status_code, 303)
            initial, follow_up = self.completed(client, url).split('data-turn-kind="follow-up"')
            self.assertNotIn("CSV calculations", initial)
            self.assertIn("CSV calculations (1)", follow_up)
            self.assertIn("ordered - received = <strong>7</strong>", follow_up)
            self.assertIn("received = 8", follow_up)
            self.assertIn("column 2", follow_up)
            self.assertIn("<bdi>ordered</bdi>", follow_up)
            self.assertIn("<bdi>&lt;received&gt;</bdi>", follow_up)
            self.assertIn("<mark>15</mark>", follow_up)
            self.assertIn("<mark>8</mark>", follow_up)
            self.assertNotIn("<mark>000731</mark>", follow_up)
            self.assertIn("Received &lt;script&gt;", follow_up)
            self.assertNotIn("<script>alert(1)", follow_up)
            self.assertNotIn("outside.invalid", follow_up)
            self.assertIn("dock &amp; &lt;west&gt; #1.csv", follow_up)
            for source, row in ((upload, "000731,8"), (saved, "000731,15")):
                target = f"{url}/{source}"
                self.assertIn(f'href="{target}"', follow_up)
                page = client.get(target)
                self.assertIn('id="L2"', page.text)
                self.assertIn(f"<code>{row}</code>", page.text)
