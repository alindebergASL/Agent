# Reconcile receipts into a workbook

With the Python workbench enabled, start an assignment in the dashboard. Attach `orders.csv`, `receipts.csv`, and `adjustments.csv` from this directory, then enter the request below.

> Use Python to reconcile the three uploaded CSVs. Save reconciled.xlsx. On a Summary sheet, include the order ID as text, units ordered, total receipts, signed adjustments, net received, and units outstanding for every order. Combine split receipts. Net received is receipts plus adjustments. Units outstanding is ordered minus net received. On a Source rows sheet, list the order ID, original filename and line number, and quantity for each contributing record, counting the header as line 1.

Open the workbook from the assignment. In the downloaded file, `000731` and `731` should each occupy their own row and retain their exact text. Independently check the four outstanding units for `000731` against line 2 of orders.csv, lines 3 and 4 of receipts.csv, and line 2 of adjustments.csv. The two receipts sum to seven and the adjustment adds one. The other two orders should show two and four units outstanding, respectively.
