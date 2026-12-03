# Reconcile receipts into a workbook

With the Python workbench enabled, start an assignment in the dashboard. Attach `orders.csv`, `receipts.csv`, and `adjustments.csv` from this directory, then enter the request below.

> Use Python to reconcile the three uploaded CSVs. Save reconciled.xlsx. On a Summary sheet, include the order ID as text, units ordered, total receipts, signed adjustments, net received, and units outstanding for every order. Combine split receipts. Net received is receipts plus adjustments. Units outstanding is ordered minus net received. On a Source rows sheet, list the order ID, original filename and line number, and quantity for each contributing record, counting the header as line 1.

Open the workbook from the assignment. In the downloaded file, `000731` and `731` should each occupy their own row and retain their exact text. Independently check the four outstanding units for `000731` against line 2 of orders.csv, lines 3 and 4 of receipts.csv, and line 2 of adjustments.csv. The two receipts sum to seven and the adjustment adds one. The other two orders should show two and four units outstanding, respectively.

## Reuse the calculation on different files

Run both assignments in one sitting. The three files in `next-delivery/` represent a second delivery with different filenames, quantities, and row order.

1. Start with a fresh method store and complete the first assignment above with the original prompt. A method saved by an earlier version retains its original script, including any delivery-specific assertions. Open **Save reusable method**, describe its scope as reconciling orders against receipts and signed adjustments, and select the successful Python call that produced the workbook. Save the method and open it to inspect its script, source and inputs.
2. Recreate the app container on the same volume. Start a fresh assignment with all three files from `next-delivery/`. Ask only **Which orders are still short? Save the workbook.** Keep the method name and expected answers out of the request.
3. Require a successful run_saved_python receipt for the saved revision. Record a fresh-Python fallback separately, even if its workbook is correct. Download the workbook. The short orders should be `000731` (7 units) and `731` (2 units). `A-19` is fully received. Check the two text IDs and compare the source references with the new CSV filenames and row numbers. In particular, `warehouse.csv:5` is the second split receipt of 8 units for `000731`. Reopen the first assignment and confirm its original workbook still matches its first download.
4. For a missing-input case, keep the purchasing and corrections files, and supply a copy of `warehouse.csv` with only its `order_id` column. Submit the same question in a fresh assignment. Check that Agent identifies the missing received quantities and publishes no workbook with guessed values.
5. On that waiting assignment, record the outstanding workbook filename and assignment ID. In the answer form attach the complete warehouse file under the new name `warehouse-corrected.csv` and enter only “Here are the missing quantities.” Verify the same assignment completes on the answer turn with exactly one workbook at the recorded name, revision 1. Compare the download hash with the successful saved-method receipt. Verify 7, 2, and 0 outstanding and all nine source rows, including `warehouse-corrected.csv:5` for the split receipt of 8. The history should show two turns in total and the original incomplete upload should still reopen.
6. Record elapsed time, method and revision, and assignment IDs for the two transfers. A live run should show whether the model recognized and selected the method. The offline check uses a scripted model with the real worker, Python sandbox and downloaded workbooks.

To run the focused regression in the optional image from the repository root:

```bash
docker compose -p agent-method-check -f compose.yaml -f compose.workbench.yaml run --build --rm --no-deps app python -m unittest -v tests.test_python_method_workflow
```
