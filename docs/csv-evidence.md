# Check a calculation against the original CSV

Open **CSV calculations** on an assignment turn. For each CSV input, check the variable, value, interpretation, original line and column. Tap the filename or highlighted field to inspect the source line. A saved artifact link includes its revision. Historical receipts without column data stay in tool history.

The highlight shows the original field when the receipt contains a complete field of up to 120 characters. New receipts can also show the same column on line 1 when Agent read that whole line, the labels are short and distinct, and both rows have the same width. This gives context from the file header. In a headerless file, line 1 is data. For excerpts and large fields, follow the source link to see the original.

The calculator requires a one-based `csv_column` for CSV inputs. Count empty fields, and treat a quoted comma as part of one field. For other formats the model sends null. A calculation needs an earlier completed read of the same source in this turn. On a long line, a complete numeric literal must occur inside a delivered excerpt of the selected field. Partial quoted records and ambiguous rows after malformed quoting cannot supply operands. An input of 731 cannot match a source token of 000731 or vice versa.

The calculator verifies that the number occurs in the selected field. Agent chooses which rows belong together, which fields represent quantities and which formula to use. Check those choices, especially when an identifier looks like a number. Python and plain arithmetic have separate receipts.

## Same-day acceptance

From this branch in a clean checkout, use an unused local port and an isolated project in Bash. Keep the project name and volume for the entire check. Use the configured development credential only for the live run.

```bash
export WORK_AGENT_PORT=8053 OPENAI_MODEL=gpt-6.2-sol
trial=(docker compose -p "agent-field-$(date -u +%Y%m%d%H%M%S)" -f compose.yaml -f compose.workbench.yaml)
"${trial[@]}" build app
"${trial[@]}" run --rm --no-deps app python -m unittest tests.test_csv_calculations tests.test_csv_receipts tests.test_calculation_evidence tests.test_knowledge_workflow tests.test_range_receipts tests.test_programmatic -v
"${trial[@]}" run --rm --no-deps app python -m unittest discover -s tests -v
"${trial[@]}" up -d --no-build --pull never app
```

1. At the local dashboard attach all three files from [next-delivery](../examples/workbench/next-delivery). Submit once and save the first history, including errors.
   > Calculate outstanding quantities for each order using the evidence calculator. Subtract all receipts and signed adjustments from the ordered quantity. Keep identifiers exactly as supplied. Show the source of every input.
2. Expect 7, 2 and 0 for `000731`, `731` and `A-19`. Check all nine source rows against the three files. Each operand should use column 2. On desktop and phone open **CSV calculations**. For the second delivery of `000731`, check that the column label reads `received` and that tapping the highlighted `8` opens `warehouse.csv` line 5 with `000731,8`. Verify the history shows direct `calculate_with_evidence` calls and no attempt to call the calculator from a hosted program.
3. Run `"${trial[@]}" up -d --force-recreate --no-build --pull never app`. Reopen that turn and link. Verify the same line, value and column. Record any rejected tool calls verbatim. The scripted suite separately submits the wrong value and omitted selector so negative checks do not depend on inducing a model mistake.
