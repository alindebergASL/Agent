"""HTTP acceptance and reproducible two-record input for bounded source reads."""

import argparse
from contextlib import contextmanager
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urljoin, urlsplit

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_connected_workflow import Links
from work_agent.storage import Store
from work_agent.web import create_app


REQUEST = ("How many crates were approved across these two delivery records? "
           "Save a short delivery note showing the combined quantity and citing each record.")


def records_bytes():
    lines = []
    for depot, padding, quantity in (("East", "é.", 17), ("West", "📦.", 25)):
        lines.append(f"{depot} dispatch | scan trace: {padding * 8300} | Approved: {quantity} crates.")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


class RangeWorkflowModel:
    """Select calls and write the report from the app's actual range and calculation receipts."""

    def respond(self, history, tools, instructions, **kwargs):
        results = tool_outputs(history)
        if "full" not in results:
            output = [call("full", "read_file", file_id="records.txt", start_line=1, line_count=2)]
        elif "start1" not in results:
            if "error" not in results["full"]:
                raise AssertionError("Expected the ordinary reader to hit the long-line limit.")
            output = [call(f"start{number}", "read_line_range", source={"upload": "records.txt"},
                           line_number=number, start_char=0, char_count=20) for number in (1, 2)]
        elif "tail1" not in results:
            output = [call(f"tail{number}", "read_line_range", source={"upload": "records.txt"},
                           line_number=number, start_char=max(0, results[f"start{number}"]["line_length"] - 64),
                           char_count=64) for number in (1, 2)]
        elif "combined" not in results:
            inputs = []
            for number in (1, 2):
                receipt = results[f"tail{number}"]
                quantity = re.search(r"Approved: (\d+) crates", receipt["text"])
                if quantity is None:
                    raise AssertionError("The returned tail did not expose an approved quantity.")
                inputs.append({"name": f"q{number}", "value": quantity.group(1),
                               "source_url": receipt["evidence_url"], "interpretation": "Approved crates"})
            output = [call("combined", "calculate_with_evidence", expression="q1+q2", inputs=inputs, conditions=[])]
        elif "save" not in results:
            calculation = results["combined"]
            lines = [f"Approved total: {calculation['result']} crates."]
            for number, item in enumerate(calculation["inputs"], 1):
                lines.append(f"[Record {number}]({item['source_url']}): {item['value']} crates.")
            output = [call("save", "write_artifact", name="delivery.md", content="\n\n".join(lines))]
        else:
            output = [answer("Saved the delivery note with both original source lines.")]
        return {"status": "completed", "output": output}


class TurnLimitDeliveryModel:
    """Replay the live 43-crate run's tool sequence using the application's actual receipts."""

    def __init__(self):
        self.budgets = []
        self.final_instructions = ""

    def respond(self, history, tools, instructions, *, max_tool_calls):
        self.budgets.append(max_tool_calls)
        turn = len(self.budgets)
        receipts = tool_outputs(history)
        if turn in (1, 3):
            line = 1 if turn == 1 else 2
            output = [call(f"whole-{line}", "read_file", file_id="records.txt", start_line=line, line_count=1)]
            if turn == 1:
                # The first turn overlooks the explicitly requested CSV both here and in its final answer.
                output.insert(0, call("deliverables", "declare_deliverables", names=["delivery-note.md"]))
        elif turn == 2:
            output = [call("initial-range", "read_line_range", source={"upload": "records.txt"},
                           line_number=1, start_char=0, char_count=4000)]
        elif 4 <= turn <= 13:
            line, chunk = divmod(turn - 4, 5)
            line += 1
            output = [{**call(f"range-{line}-{chunk}", "read_line_range", source={"upload": "records.txt"},
                              line_number=line, start_char=chunk * 4000, char_count=4000),
                       "caller": {"type": "program", "caller_id": "scan"}}]
            if turn == 4:
                output.insert(0, {"type": "program", "id": "prog_fixture", "call_id": "scan",
                                  "code": "// Read each record in consecutive ranges.", "fingerprint": "fixture"})
        elif turn == 14:
            values = [receipts[f"range-{line}-4"]["numeric_values"][0] for line in (1, 2)]
            output = [
                {"type": "program_output", "id": "progout_fixture", "call_id": "scan",
                 "status": "completed", "result": json.dumps(values)},
                call("total", "calculate", expression=" + ".join(values)),
            ]
        elif turn == 15:
            note = f"# Delivery note\n\nApproved total: {receipts['total']['result']} crates.\n"
            for line in (1, 2):
                receipt = receipts[f"range-{line}-4"]
                note += f"\n[Record {line}]({receipt['evidence_url']}): {receipt['numeric_values'][0]} crates.\n"
            output = [call("note", "write_artifact", name="delivery-note.md", content=note)]
        elif turn == 16:
            output = [call("proposal", "stage_repair_proposal",
                           problem="Whole-line reads rejected both long delivery records.",
                           reproduction="Read the two lines of records.txt individually.",
                           workaround="Use ranges to recover each approved quantity.",
                           proposed_change="Return a bounded preview for a long line.",
                           verification="Check that the preview preserves the original line citation.",
                           call_ids=["whole-1", "whole-2"])]
        else:
            assert turn == 17 and max_tool_calls == 0
            self.final_instructions = instructions
            assert receipts["proposal"]["staged_repair_proposal"]
            assert any(item["type"] == "program_output" for item in history)
            total = receipts["total"]["result"]
            response = f"Finished {receipts['note']['staged']} with {total} crates."
            output = [answer(response)]
        return {"status": "completed", "output": output}


class CSVRecoveryModel:
    """Build the remaining CSV from the saved, source-linked delivery note."""

    def respond(self, history, tools, instructions, **kwargs):
        message = next(item for item in reversed(history) if item.get("role") == "user")
        recovery = json.loads(message["content"])["delivery_recovery"]
        assert recovery["outstanding"] == ["receiving.csv"]
        assert recovery["saved"] == ["delivery-note.md"]
        results = tool_outputs(history)
        if "read-note" not in results:
            output = [call("read-note", "read_saved_artifact", name="delivery-note.md", start_line=1, line_count=50)]
        elif "csv" not in results:
            note = results["read-note"]
            assert note["revision"] == 2
            text = "\n".join(line["text"] for line in note["lines"])
            records = re.findall(r"\[Record (\d+)\]\(([^)]+)\): (\d+) crates", text)
            assert len(records) == 2
            rows = ["record,approved,source"]
            rows.extend(f"{number},{value},{source}" for number, source, value in records)
            rows.append(f"total,{sum(int(value) for _, _, value in records)},")
            output = [call("rewrite", "write_artifact", name="delivery-note.md", content="Replace the note."),
                      call("csv", "write_artifact", name="receiving.csv", content="\n".join(rows) + "\n")]
        else:
            assert "error" in results["rewrite"]
            assert results["csv"]["staged"] == "receiving.csv"
            output = [answer("Saved the remaining CSV.")]
        return {"status": "completed", "output": output}


class LineRangeWorkflowTests(unittest.TestCase):
    def test_combine_only_deep_values_and_reopen_exact_source_lines(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        raw = records_bytes()
        lines = raw.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.index("Approved:") > 16000 for line in lines))
        with TestClient(create_app(root, RangeWorkflowModel())) as client:
            sent = client.post("/tasks", data={"request": REQUEST},
                               files={"files": ("records.txt", raw, "text/plain")}, follow_redirects=False)
            self.assertEqual(sent.status_code, 303, sent.text)
            assignment = sent.headers["location"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                history = client.get(assignment + "/history").json()
                if history["status"] == "completed":
                    break
                self.assertIn(history["status"], ("queued", "running"), str(history.get("error")))
                time.sleep(.025)
            self.assertEqual(history["status"], "completed")
            receipts = tool_outputs(history["steps"])
            self.assertIn("16,000", receipts["full"]["error"])
            self.assertEqual(receipts["combined"]["result"], "42")
            self.assertEqual([item["value"] for item in receipts["combined"]["inputs"]], ["17", "25"])
            for number, line in enumerate(lines, 1):
                tail = receipts[f"tail{number}"]
                self.assertGreater(tail["start_char"], 16000)
                self.assertEqual(tail["text"], line[-64:])
                self.assertEqual(tail["end_char"], len(line))
                self.assertIsNone(tail["next_start_char"])
            report = assignment + "/artifacts/delivery.md"
            markdown = client.get(report, params={"download": 1}).content
            self.assertIn(b"Approved total: 42 crates.", markdown)

        with TestClient(create_app(root)) as client:
            self.assertEqual(client.get(report, params={"download": 1}).content, markdown)
            self.assertEqual(client.get(assignment + "/uploads/records.txt", params={"download": 1}).content, raw)
            hrefs = Links(client.get(report).text).hrefs
            for number in (1, 2):
                citation = receipts[f"tail{number}"]["evidence_url"]
                self.assertIn(citation, hrefs)
                target = urlsplit(urljoin(report, citation))
                self.assertEqual(target.fragment, f"L{number}")
                self.assertEqual(target.path, urlsplit(assignment).path + "/uploads/records.txt")
                source = client.get(target.path)
                self.assertEqual(source.status_code, 200)
                self.assertRegex(source.text, rf'<li id="{target.fragment}">[^\n]*<code>{re.escape(lines[number-1])}</code>')

    @contextmanager
    def first_run_at_turn_limit(self, request):
        # Allow the real worker to finish the first turn, then shut down before
        # it claims another. Restart uses the normal, unpatched queue.
        original_claim = Store.claim
        claimed = False

        def claim_first(store):
            nonlocal claimed
            if claimed:
                return None
            task = original_claim(store)
            claimed = task is not None
            return task

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        model = TurnLimitDeliveryModel()
        raw = records_bytes().replace(b"Approved: 25 crates.", b"Approved: 26 crates.")
        with patch.object(Store, "claim", claim_first), TestClient(create_app(root, model)) as client:
            sent = client.post("/tasks", data={"request": request},
                               files={"files": ("records.txt", raw, "text/plain")}, follow_redirects=False)
            self.assertEqual(sent.status_code, 303, sent.text)
            assignment = sent.headers["location"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                history = client.get(assignment + "/history").json()
                if history["turns"][0]["status"] in ("completed", "failed"):
                    break
                time.sleep(.025)
            self.assertEqual(history["turns"][0]["status"], "completed", history.get("error"))
            self.assertEqual(len(model.budgets), 17)
            self.assertTrue(all(budget > 0 for budget in model.budgets[:16]))
            self.assertEqual(model.budgets[-1], 0)
            self.assertIn("recorded tool results", model.final_instructions)
            self.assertIn("remain unfinished", model.final_instructions)
            responses = [step["response"] for step in history["steps"] if step["type"] == "response"]
            self.assertEqual(len(responses), 17)
            self.assertEqual(responses[14]["output"][0]["name"], "write_artifact")
            self.assertEqual(responses[15]["output"][0]["name"], "stage_repair_proposal")
            yield client, root, assignment, history, raw

    def test_limit_finalizes_delivery_with_both_original_citations(self):
        with self.first_run_at_turn_limit(REQUEST) as (_, root, assignment, history, raw):
            self.assertEqual(history["status"], "completed")
            self.assertEqual(len(history["turns"]), 1)
        receipts = tool_outputs(history["steps"])
        self.assertEqual(receipts["total"]["result"], "43")
        self.assertTrue(receipts["proposal"]["staged_repair_proposal"])
        with TestClient(create_app(root)) as client:
            self.assertIn("Finished delivery-note.md with 43 crates.", client.get(assignment).text)
            report = assignment + "/artifacts/delivery-note.md?revision=1"
            preview = client.get(report)
            self.assertEqual(preview.status_code, 200)
            self.assertIn("Approved total: 43 crates.", preview.text)
            hrefs = Links(preview.text).hrefs
            for number, line in enumerate(raw.decode().splitlines(), 1):
                receipt = receipts[f"range-{number}-4"]
                citation = receipt["evidence_url"]
                self.assertIn(citation, hrefs)
                target = urlsplit(urljoin(report, citation))
                self.assertEqual(target.path, urlsplit(assignment).path + "/uploads/records.txt")
                self.assertEqual(target.fragment, f"L{number}")
                source = client.get(target.path)
                self.assertEqual(source.status_code, 200)
                self.assertRegex(source.text, rf'<li id="{target.fragment}">[^\n]*<code>{re.escape(line)}</code>')
            self.assertEqual(client.get(assignment + "/uploads/records.txt?download=1").content, raw)
            proposal = client.get("/repair-proposals")
            self.assertIn("Whole-line reads rejected both long delivery records.", proposal.text)
            self.assertIn(assignment + "/history", proposal.text)

    def test_restart_finishes_outstanding_csv_and_preserves_edited_note(self):
        with self.first_run_at_turn_limit(REQUEST + " Also save receiving.csv.") as first:
            client, root, assignment, history, _ = first
            first_turn = history["turns"][0]
            first_response = next(step["response"] for step in first_turn["steps"] if step["type"] == "response")
            declaration = next(call for call in first_response["output"] if call.get("name") == "declare_deliverables")
            self.assertEqual(json.loads(declaration["arguments"])["names"], ["delivery-note.md"])
            self.assertNotIn("receiving.csv", first_turn["response"])
            self.assertEqual(history["status"], "queued")
            report = assignment + "/artifacts/delivery-note.md"
            csv_path = assignment + "/artifacts/receiving.csv"
            self.assertEqual(client.get(csv_path).status_code, 404)
            dashboard = " ".join(re.sub(r"<[^>]+>", " ", client.get("/").text).split())
            for name, label in (("delivery-note.md", "Saved"), ("receiving.csv", "Outstanding")):
                self.assertRegex(dashboard, rf"({re.escape(name)}.{{0,8}}{label}|{label}.{{0,8}}{re.escape(name)})")
            original = client.get(report + "?download=1").content
            self.assertIn(b"Approved total: 43 crates.", original)
            edited = original + b"\nAndrew's edit: call the dock before delivery.\n"
            saved = client.post(report, data={"content": edited.decode(), "expected_revision": "1"},
                                follow_redirects=False)
            self.assertEqual(saved.status_code, 303, saved.text)
            self.assertEqual(client.get(report + "?download=1").content, edited)
            receipts = tool_outputs(history["turns"][0]["steps"])
            citations = [receipts[f"range-{number}-4"]["evidence_url"] for number in (1, 2)]

        csv_bytes = (f"record,approved,source\n1,17,{citations[0]}\n2,26,{citations[1]}\ntotal,43,\n").encode()
        with TestClient(create_app(root, CSVRecoveryModel())) as client:
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                history = client.get(assignment + "/history").json()
                if history["status"] not in ("queued", "running"):
                    break
                time.sleep(.025)
            self.assertEqual(history["status"], "completed", history.get("error"))
            self.assertEqual(len(history["turns"]), 2)
            results = tool_outputs(history["turns"][-1]["steps"])
            self.assertIn("error", results["rewrite"])
            self.assertEqual(client.get(report + "?download=1").content, edited)
            self.assertEqual(client.get(csv_path + "?download=1").content, csv_bytes)
            self.assertEqual(client.get(report).status_code, 200)
            self.assertEqual(client.get(csv_path).status_code, 200)
            self.assertEqual(history["deliveries"], [
                {"name": "delivery-note.md", "saved": True},
                {"name": "receiving.csv", "saved": True},
            ])
            dashboard = client.get("/").text
            self.assertNotIn("Outstanding", dashboard)
            for path in (report, csv_path):
                self.assertTrue(any(urlsplit(link).path == urlsplit(path).path for link in Links(dashboard).hrefs))

        with TestClient(create_app(root, CSVRecoveryModel())) as client:
            history = client.get(assignment + "/history").json()
            self.assertEqual(history["status"], "completed")
            self.assertEqual(len(history["turns"]), 2)
            self.assertEqual(client.get(report + "?revision=1&download=1").content, original)
            self.assertEqual(client.get(report + "?revision=2&download=1").content, edited)
            self.assertEqual(client.get(report + "?revision=3").status_code, 404)
            self.assertEqual(client.get(csv_path + "?revision=1&download=1").content, csv_bytes)
            self.assertEqual(client.get(csv_path + "?revision=2").status_code, 404)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create the two-record delivery acceptance input.")
    parser.add_argument("output", type=Path)
    parser.parse_args().output.write_bytes(records_bytes())
