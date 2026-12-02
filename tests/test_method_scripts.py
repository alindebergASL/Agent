import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from tests.quote_fixture import call
from work_agent.method_scripts import csv_columns
from work_agent.storage import Store


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class MethodScriptTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store.initialize()
        self.raw = b'"order, id",qty\r\n000731,9\r\n'
        self.task = self.store.submit("Produce a report.", {"order.csv": self.raw})
        self.store.claim()
        self.turn = self.store.get_run(self.task)["turn_id"]
        self.result = b"id,qty\n000731,9\n"
        self.code = ("import csv\n"
                     "with open('/inputs/order.csv', newline='') as src, open('/outputs/report.csv', 'w') as dst:\n"
                     "    w = csv.writer(dst, lineterminator='\\n')\n"
                     "    w.writerow(['id', 'qty'])\n"
                     "    for row in csv.DictReader(src):\n"
                     "        w.writerow([row['order, id'], row['qty']])")
        self.meta = dict(title="Reconcile", scope="Weekly order totals", procedure="Run", evidence="Confirmed rows")

    def record(self, call_id, *, tool="run_python", raw=None, source=None, selection=None, caller=None):
        selection = selection or {"name": "order.csv", "source": "upload"}
        raw = raw if raw is not None else self.raw
        args = {"code": self.code, "inputs": [selection], "output_name": "report.csv"}
        declared = call(call_id, tool, **args)
        if caller:
            declared["caller"] = caller
        self.store.record_step(self.task, {"type": "response", "response": {"output": [declared]}})
        receipt = {"staged": "report.csv"}
        if tool == "run_python":
            receipt.update(ok=True, sha256=digest(self.result), size=len(self.result),
                           inputs=[{**selection, **(source or {}), "sha256": digest(raw), "size": len(raw)}])
        self.store.record_step(self.task, {"type": "function_call_output", "call_id": call_id,
                                          "output": json.dumps(receipt)})

    def publish(self):
        self.store.stage_workbench_output(self.task, "report.csv", self.result, turn_id=self.turn)
        self.store.complete(self.task, "Saved.", turn_id=self.turn)

    def test_only_final_writer_to_published_bytes_can_be_saved(self):
        self.record("earlier")
        self.record("final")
        self.assertFalse(self.store.python_method_candidates(self.task))
        self.publish()
        item, = self.store.python_method_candidates(self.task)
        self.assertEqual(item["call_id"], "final")
        self.assertEqual(item["inputs"], [{"name": "order.csv", "columns": ["order, id", "qty"]}])
        self.assertEqual((item["turn_id"], item["output_revision"], item["output_sha256"]),
                         (self.turn, 1, digest(self.result)))
        self.assertNotIn("000731", json.dumps(item))
        method = self.store.save_method(self.task, **self.meta, python_step_id=item["step_id"])
        self.store.update_method(method, **dict(self.meta, title="Monthly"), expected_revision=1)
        self.store.initialize()
        self.assertEqual(self.store.get_method(method)["python"], item)
        self.assertEqual(self.store.get_method(method)["revision"], 2)

        other = self.store.submit("Other job", {})
        self.store.claim()
        self.store.complete(other, "Done.")
        with self.assertRaises(ValueError):
            self.store.save_method(other, **self.meta, python_step_id=item["step_id"])
        self.assertEqual(len(self.store.list_methods()), 1)
        text_only = self.store.save_method(self.task, **self.meta)
        self.assertNotIn("python", self.store.get_method(text_only))

        self.store.remove_method(method, expected_revision=2)
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM saved_python_methods").fetchone()[0], 0)

    def test_nested_and_unpublished_calls_are_ineligible(self):
        self.record("hosted", caller={"type": "program", "caller_id": "parent"})
        self.publish()
        self.assertEqual(self.store.python_method_candidates(self.task), [])
        self.store.follow_up(self.task, "Check again.")
        self.store.claim()
        self.record("no-output")
        self.store.complete(self.task, "Checked.")
        self.assertEqual(self.store.python_method_candidates(self.task), [])

    def test_later_text_write_does_not_certify_an_earlier_python_run(self):
        self.record("earlier")
        self.record("later-text", tool="write_artifact")
        self.publish()
        self.assertEqual(self.store.python_method_candidates(self.task), [])

    def test_source_or_output_hash_mismatch_is_ineligible(self):
        self.record("wrong-source", raw=b"other")
        self.publish()
        self.assertFalse(self.store.python_method_candidates(self.task))

        self.store.follow_up(self.task, "Update.")
        self.store.claim()
        self.turn = self.store.get_run(self.task)["turn_id"]
        self.record("different-output")
        self.result = b"different"
        self.publish()
        self.assertFalse(self.store.python_method_candidates(self.task))

    def test_uses_saved_input_revision_pinned_before_the_turn(self):
        self.publish()
        self.store.follow_up(self.task, "Revise the report.")
        self.store.claim()
        self.turn = self.store.get_run(self.task)["turn_id"]
        selection = {"source": "saved", "name": "report.csv"}
        previous = self.result
        self.result = b"new,header\nfresh,1\n"
        self.record("pin", raw=previous, source={"revision": 1}, selection=selection)
        self.publish()
        script, = self.store.python_method_candidates(self.task)
        self.assertEqual(script["inputs"], [{"name": "report.csv", "columns": ["id", "qty"]}])
        self.assertEqual(script["output_revision"], 2)

    def test_limits_the_serialized_contract_even_for_valid_unicode_headers(self):
        self.store.complete(self.task, "Done.")
        self.raw = ("é" * 2000 + ",qty\n").encode()
        self.task = self.store.submit("Report.", {"order.csv": self.raw})
        self.store.claim()
        self.turn = self.store.get_run(self.task)["turn_id"]
        self.record("wide")
        self.publish()
        self.assertEqual(self.store.python_method_candidates(self.task), [])

    def test_reads_bom_and_quoted_multiline_header_and_rejects_ambiguity(self):
        self.assertEqual(csv_columns(b'\xef\xbb\xbf"id\nkey",qty\r\n'), ["id\nkey", "qty"])
        for header in (b"", b"qty,qty", b'"a', b",b", b"bad\xff", b"x" * 8193):
            with self.subTest(header=header), self.assertRaises(ValueError):
                csv_columns(header)
