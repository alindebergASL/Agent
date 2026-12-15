"""CSV arithmetic must bind the selected field in a previously delivered read."""

import unittest
from pathlib import Path
from unittest.mock import Mock

from tests.quote_fixture import answer, call, tool_outputs
from work_agent.runner import run_assignment

NEXT_DELIVERY = Path(__file__).resolve().parents[1] / "examples/workbench/next-delivery"


def read(line, *, start=None, count=4000):
    if start is None:
        return call("row", "read_file", file_id="warehouse.csv", start_line=line, line_count=1)
    return call(f"range-{line}-{start}", "read_line_range", source={"upload": "warehouse.csv"},
                line_number=line, start_char=start, char_count=count)


def calc(label, line, value="8", **fields):
    binding = {"name": "quantity", "value": value, "source_url": f"../uploads/warehouse.csv#L{line}",
               "interpretation": "Received quantity", **fields}
    return call(label, "calculate_with_evidence", expression="quantity", inputs=[binding], conditions=[])


def run(uploads, *batches):
    if isinstance(uploads, str):
        uploads = {"warehouse.csv": uploads}
    model = Mock()
    model.respond.side_effect = [{"status": "completed", "output": batch}
                                 for batch in (*batches, [answer("Checked.")])]
    history = []
    run_assignment(model, "Check the quantities.", uploads, Mock(), Mock(), history.append)
    return tool_outputs(history)


class CSVCalculationTests(unittest.TestCase):
    def test_next_delivery_binds_all_nine_quantities_to_their_original_rows(self):
        uploads = {path.name: path.read_text() for path in NEXT_DELIVERY.glob("*.csv")}
        reads = [call(name, "read_file", file_id=name, start_line=1, line_count=5) for name in uploads]
        orders = {
            "000731": [("purchasing", 4, "20"), ("warehouse", 3, "3"), ("warehouse", 5, "8"),
                       ("corrections", 3, "2")],
            "731": [("purchasing", 2, "9"), ("warehouse", 4, "10"), ("corrections", 2, "-3")],
            "A-19": [("purchasing", 3, "5"), ("warehouse", 2, "5")],
        }
        calculations = []
        for order, rows in orders.items():
            inputs = [{"name": f"{file}_{line}", "value": value, "csv_column": 2,
                       "source_url": f"../uploads/{file}.csv#L{line}", "interpretation": f"{file} for {order}"}
                      for file, line, value in rows]
            calculations.append(call(order, "calculate_with_evidence", inputs=inputs, conditions=[],
                                     expression=" - ".join(item["name"] for item in inputs)))
        out = run(uploads, reads, [*calculations, calc("padded", 4, "000731", csv_column=1)])
        self.assertEqual([out[order]["result"] for order in orders], ["7", "2", "0"])
        for order, rows in orders.items():
            self.assertEqual([item["column_first_row"] for item in out[order]["inputs"]],
                             [uploads[file + ".csv"].splitlines()[0].split(",")[1] for file, _, _ in rows])
            self.assertEqual(
                [(item["source_url"], item["csv_column"], item["source_text"], item["source_field"])
                 for item in out[order]["inputs"]],
                [(f"../uploads/{file}.csv#L{line}", 2, f"{order},{value}", value) for file, line, value in rows],
            )
        self.assertIn("error", out["padded"])

    def test_column_context_needs_a_complete_matching_first_row_from_the_same_read_source(self):
        for header, expected in [('code,"received, total"', 'received, total'),
                                 ("code,received,adjustment", None), ("code,code", None), ("code,", None)]:
            with self.subTest(header=header):
                out = run(header + "\n000731,8",
                          [call("both", "read_file", file_id="warehouse.csv", start_line=1, line_count=2)],
                          [calc("result", 2, csv_column=2)])
                self.assertEqual(out["result"]["inputs"][0].get("column_first_row"), expected)
        out = run("code,received\n000731,8", [read(1, start=0, count=8), read(2)],
                  [calc("result", 2, csv_column=2)])
        self.assertNotIn("column_first_row", out["result"]["inputs"][0])

    def test_order_id_cannot_substitute_for_received_quantity(self):
        example = NEXT_DELIVERY / "warehouse.csv"
        for start in (None, 0):
            with self.subTest(start=start):
                out = run(example.read_text(),
                          [read(5, start=start), calc("early", 5, csv_column=2)],
                          [calc("legacy", 5, "731"), calc("normalized", 5, "731", csv_column=1),
                           calc("wrong", 5, "731", csv_column=2),
                           calc("valid", 5, csv_column=2)])
                self.assertIn("error", out["early"])
                self.assertIn("error", out["legacy"])
                self.assertIn("error", out["normalized"])
                self.assertIn("error", out["wrong"])
                self.assertEqual(out["valid"]["result"], "8")
                binding, = out["valid"]["inputs"]
                self.assertEqual(binding["csv_column"], 2)
                self.assertEqual(binding["source_text"], "000731,8")
                self.assertNotIn("column_first_row", binding)

    def test_csv_column_must_be_an_existing_positive_integer(self):
        invalid = [None, 0, -1, "2", True, 2.0, 3]
        bad = [calc(f"bad{i}", 1, csv_column=index) for i, index in enumerate(invalid)]
        out = run("8,8", [read(1)], [calc("omitted", 1), *bad])
        self.assertIn("error", out["omitted"])
        for i, index in enumerate(invalid):
            with self.subTest(index=index):
                self.assertIn("error", out[f"bad{i}"])

    def test_quoted_currency_and_disjoint_ranges_keep_original_columns(self):
        line = '8,"order ""A,B""","-$1,200",8'
        start = line.index("-$")
        last = len(line) - 1
        out = run(line, [read(1, start=0, count=1), read(1, start=start, count=7)],
                  [calc("hidden", 1, csv_column=4), calc("charge", 1, "-1200", csv_column=3),
                   calc("opposite", 1, "1200", csv_column=3), read(1, start=last)],
                  [calc("revealed", 1, csv_column=4)])
        self.assertIn("error", out["hidden"])
        self.assertIn("error", out["opposite"])
        self.assertEqual(out["charge"]["result"], "-1200")
        self.assertEqual(out["revealed"]["inputs"][0]["start_char"], last)

    def test_long_quoted_field_and_first_record_after_a_multiline_record(self):
        line = '"some,' + 'x' * 150_000 + '",,8'
        out = run('a,"line one\nline two"\n' + line, [read(3, start=len(line) - 1)],
                  [calc("last", 3, csv_column=3), calc("empty", 3, csv_column=2)])
        self.assertEqual(out["last"]["result"], "8")
        self.assertIn("error", out["empty"])

    def test_malformed_and_multiline_physical_rows_cannot_supply_columns(self):
        for text, line in [('a,"8"junk', 1), ('a,"8\nmemo",8', 1), ('a,"8\nmemo",8', 2)]:
            for start in (None, 0):
                with self.subTest(text=text, line=line, start=start):
                    out = run(text, [read(line, start=start)], [calc("partial", line, csv_column=2)])
                    self.assertIn("error", out["partial"])
