from contextlib import contextmanager
import hashlib
import unittest
from unittest.mock import Mock

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_runner_review import completed
from work_agent.runner import run_assignment
from work_agent.workbench import WorkbenchResult


def python_call(call_id, selections=(), output=""):
    return call(call_id, "run_python", code="print(5)", output_name=output, inputs=[
        {"source": source, "name": name} for source, name in selections
    ])


class WorkbenchRunnerTests(unittest.TestCase):
    def setUp(self):
        self.execute = Mock(return_value=WorkbenchResult("5\n", "", None))
        self.read = Mock(return_value=b"\xff")
        self.stage = Mock()
        self.model = Mock()

    def run_turn(self, *responses, **kwargs):
        self.model.respond.side_effect = [*(completed(*items) for items in responses), completed(answer("Done."))]
        records = []
        options = dict(execute_python=self.execute, read_workbench_input=self.read, stage_workbench_output=self.stage)
        options.update(kwargs)
        uploads = options.pop("uploads", {})
        request = options.pop("request", "Review my files")
        run_assignment(self.model, request, uploads, Mock(), Mock(), records.append, **options)
        return tool_outputs(records)

    def test_preserves_input_identities_and_refuses_ambiguous_names(self):
        pins = [{"reference_id": n, "source_task_id": f"source{n}", "revision": 3, "name": name}
                for n, name in enumerate(["prior.xlsx", "other.csv", "other.csv"], 1)]
        outputs = self.run_turn(
            [python_call("ok", [("upload", "original.csv"), ("saved", "note.md"), ("prior", "prior.xlsx")])],
            [python_call("overlap", [("upload", "original.csv"), ("saved", "original.csv")]),
             python_call("ambiguous", [("prior", "other.csv")]), python_call("unknown", [("prior", "absent")])],
            uploads={"original.csv": "projection"}, prior_artifacts=pins,
            saved_artifacts={"note.md": {"revision": 7}, "original.csv": {"revision": 1}},
        )
        self.execute.assert_called_once_with("print(5)", {
            "original.csv": b"\xff", "note.md": b"\xff", "prior.xlsx": b"\xff",
        }, None)
        self.read.assert_any_call("prior", 1)
        valid = outputs["ok"]
        self.assertTrue(valid["ok"])
        self.assertEqual(valid["inputs"][1]["revision"], 7)
        self.assertEqual(valid["inputs"][2], {
            "source": "prior", "reference_id": 1, "source_task_id": "source1", "name": "prior.xlsx",
            "revision": 3, "size": 1, "sha256": hashlib.sha256(b"\xff").hexdigest(),
        })
        self.assertIn("Two selections", outputs["overlap"]["error"])
        self.assertIn("matches 2", outputs["ambiguous"]["error"])
        self.assertIn("matches 0", outputs["unknown"]["error"])
        self.stage.assert_not_called()

    def test_overwrite_requires_a_completed_direct_read_in_an_earlier_response(self):
        self.execute.return_value = WorkbenchResult("", "", b"x")
        outputs = self.run_turn(
            [python_call("early", output="result.md")],
            [call("read", "read_saved_artifact", name="result.md", start_line=1, line_count=100),
             python_call("same_batch", output="result.md")],
            [python_call("later", output="result.md")],
            saved_artifacts={"result.md": {"revision": 1}}, read_saved_artifact=lambda name: b"Old note",
        )
        for key in ("early", "same_batch"):
            self.assertIn("read_saved_artifact", outputs[key]["error"])
        self.stage.assert_called_once_with("result.md", b"x")
        self.assertEqual(outputs["later"]["sha256"], hashlib.sha256(b"x").hexdigest())

    def test_workbench_needs_a_declaration_and_honors_recovery_manifest(self):
        self.execute.return_value = WorkbenchResult("", "", b"rows")
        outputs = self.run_turn(
            [python_call("undeclared", output="receiving.csv")],
            [call("declare", "declare_deliverables", names=["receiving.csv"])],
            [python_call("declared", output="receiving.csv")],
            expect_files=lambda names: {"expected_files": names},
        )
        self.assertIn("declare_deliverables", outputs["undeclared"]["error"])
        self.assertEqual(outputs["declared"]["staged"], "receiving.csv")
        outputs = self.run_turn(
            [python_call("overwrite", output="note.md"), python_call("missing", output="receiving.csv")],
            delivery_recovery={"saved": ["note.md"], "outstanding": ["receiving.csv"]},
        )
        self.assertIn("outstanding", outputs["overwrite"]["error"])
        self.assertTrue(outputs["missing"]["ok"])
        self.assertEqual(self.stage.call_count, 2)

    def test_programmatic_calls_and_unavailable_tool_are_never_dispatched(self):
        hosted_call = {**python_call("guest"), "caller": {"type": "program", "caller_id": "p"}}
        self.assertIn("directly", self.run_turn([hosted_call])["guest"]["error"])
        for options in ({"execute_python": None},
                        {"watch_finding": {"target": {"name": "brief.md"}, "evidence": []}}):
            outputs = self.run_turn([python_call("off")], **options)
            self.assertIn("error", outputs["off"])
            offered = self.model.respond.call_args.args[1]
            self.assertNotIn("run_python", [tool.get("name") for tool in offered])
        self.execute.assert_not_called()

    def test_disabled_workbench_preserves_existing_workbook_reads_and_avoids_new_obligations(self):
        expect = Mock()
        outputs = self.run_turn(
            [call("declare", "declare_deliverables", names=["new.xlsx"])],
            [call("write", "write_artifact", name="new.md", content="records", requested_files=["new.md", "new.xlsx"])],
            [call("read", "read_saved_artifact", name="previous.xlsx", start_line=1, line_count=20)],
            request="Save new.xlsx.", execute_python=None, expect_files=expect,
            saved_artifacts={"previous.xlsx": {"revision": 4}},
            read_saved_artifact=lambda name: b"'Sheet1'!A1 text 00042",
        )
        expect.assert_not_called()
        for handle in ("declare", "write"):
            self.assertIn("requires the Python workbench", outputs[handle]["error"])
        self.assertEqual(outputs["read"]["revision"], 4)
        self.assertEqual(outputs["read"]["lines"][0]["text"], "'Sheet1'!A1 text 00042")

    def test_input_loading_execution_and_output_validation_leave_stop_lock_free(self):
        locked = False

        @contextmanager
        def scope():
            nonlocal locked
            self.assertFalse(locked)
            locked = True
            try:
                yield
            finally:
                locked = False

        def read(source, name):
            self.assertFalse(locked)
            return b"7"

        def execute(code, files, output_name):
            self.assertFalse(locked)
            return WorkbenchResult("", "", b"7")

        def stage(name, data):
            self.assertFalse(locked)

        outputs = self.run_turn(
            [python_call("job", [("upload", "prices.csv")], output="copy.csv")],
            tool_scope=scope, read_workbench_input=read, execute_python=execute, stage_workbench_output=stage,
            uploads={"prices.csv": "7"},
        )
        self.assertTrue(outputs["job"]["ok"])

    def test_workbench_becomes_available_after_receiving_the_resumption_evidence(self):
        receipt_url = "/tasks/" + "a" * 32 + "/evidence/" + "b" * 32
        store = Mock()
        store.source_evidence.return_value = {"data": {"rate": "10"}}
        outputs = self.run_turn(
            [python_call("early"), call("verify", "read_cited_evidence", source_url=receipt_url,
                                        start_line=0, line_count=1), python_call("same_batch")],
            [python_call("verified")],
            project_note_store=store, evidence_answer={"evidence": [receipt_url]},
        )
        self.assertIn("read_cited_evidence", outputs["early"]["error"])
        self.assertIn("read_cited_evidence", outputs["same_batch"]["error"])
        self.assertTrue(outputs["verified"]["ok"])
        self.execute.assert_called_once()
