import json
import unittest
from unittest.mock import Mock

from tests.quote_fixture import answer, call, tool_outputs
from work_agent.delivery_requests import explicit_outputs
from work_agent.runner import run_assignment


def response(*items):
    return {"status": "completed", "output": list(items)}


class DeliveryRunnerTests(unittest.TestCase):
    def test_explicit_save_survives_a_text_only_reply_or_an_incomplete_model_declaration(self):
        request = "Save a delivery note with the totals. Also save receiving.csv."
        for declares_note in (False, True):
            with self.subTest(declares_note=declares_note):
                declarations = []
                def expect(names):
                    declarations.extend(names)
                    return {"expected_files": declarations.copy()}

                model = Mock()
                replies = [response(answer("Done."))]
                if declares_note:
                    replies.insert(0, response(call("plan", "declare_deliverables", names=["delivery.md"])))
                model.respond.side_effect = replies
                run_assignment(model, request, {}, Mock(), Mock(), Mock(), expect_files=expect)
                self.assertEqual(declarations, ["receiving.csv", "delivery.md"] if declares_note else ["receiving.csv"])

    def test_only_unambiguous_save_sentences_add_filenames(self):
        self.assertEqual(explicit_outputs("Read prices.csv. Please save `brief.md` and `result.csv`.",
                                          {"prices.csv": ""}), ["brief.md", "result.csv"])
        ignored = [
            "Do not save metrics.csv.", "If approved, save metrics.csv.", "Save metrics.csv if approved.",
            "Should I save metrics.csv?", "Save metrics.csv or summary.md.", "Open metrics.csv.",
            "He asked, “You're done. Save metrics.csv.”",
            "Translate the phrase `I am finished. Save metrics.csv.`",
            "> Save metrics.csv.", "~~~\nSave metrics.csv.\n~~~",
            "If the audit passes:\n\nSave metrics.csv.", "A colleague wrote:\n\nSave metrics.csv.",
            "Compare my options. Save source.csv.",
        ]
        for text in ignored:
            with self.subTest(request=text):
                self.assertEqual(explicit_outputs(text, {"source.csv": ""}), [])

    def test_first_file_write_records_all_requested_outputs_without_an_extra_model_turn(self):
        names = ["memo.md", "costs.csv"]
        model = Mock()
        model.respond.side_effect = [
            response(call("save", "write_artifact", name="memo.md", content="Decision", requested_files=names)),
            response(answer("The memo is ready.")),
        ]
        expect = Mock(return_value={"expected_files": names})
        stage = Mock()
        run_assignment(model, "Save a memo and costs.", {}, stage, Mock(), Mock(), expect_files=expect)

        expect.assert_called_once_with(names)
        stage.assert_called_once_with("memo.md", "Decision")
        first, second = model.respond.call_args_list
        for call_args, requires_names in ((first, True), (second, False)):
            write = next(tool for tool in call_args.args[1] if tool.get("name") == "write_artifact")
            self.assertEqual("requested_files" in write["parameters"]["required"], requires_names)

    def test_recovery_receives_existing_obligations_and_cannot_add_extra_files_to_them(self):
        recovery = {"outstanding": ["costs.csv"], "saved": ["memo.md"]}
        model = Mock()
        model.respond.side_effect = [
            response(call("extend", "declare_deliverables", names=["extra.md"])),
            response(answer("Need a price.")),
        ]
        expect, records = Mock(), []
        run_assignment(model, "Finish the outstanding files.", {}, Mock(), Mock(), records.append,
                       expect_files=expect, delivery_recovery=recovery)
        offered = model.respond.call_args_list[0].args[1]
        self.assertNotIn("declare_deliverables", [tool.get("name") for tool in offered])
        message = model.respond.call_args_list[0].args[0][0]
        self.assertEqual(json.loads(message["content"])["delivery_recovery"], recovery)
        expect.assert_not_called()
        self.assertIn("error", tool_outputs(records)["extend"])

    def test_text_only_assignment_completes_in_one_response(self):
        model = Mock()
        model.respond.return_value = response(answer("The total is four."))
        expect = Mock()
        result = run_assignment(model, "What is two plus two?", {}, Mock(), Mock(), Mock(), expect_files=expect)
        self.assertEqual(result, "The total is four.")
        expect.assert_not_called()
        model.respond.assert_called_once()
