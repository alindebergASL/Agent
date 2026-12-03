# Python workbench

Start a normal assignment and ask Agent to calculate something from attached files, inspect an earlier revision, or save a workbook. The workbench adds one tool, `run_python`, to the existing worker. Each call starts fresh. The assignment, source files and published results survive restart.

## Run an isolated acceptance check

From the checkout, use Bash to select a separate Compose project and a free loopback port. This gives the trial its own SQLite volume. The image build and offline tests require no model key.

```bash
export WORK_AGENT_PORT=8041
bench=(docker compose -p agent-workbench-check -f compose.yaml -f compose.workbench.yaml)
"${bench[@]}" build app
"${bench[@]}" run --rm --no-deps app python -m unittest discover -s tests -v
```

For a live run, export your usual development `OPENAI_API_KEY` and start the same project. The app's default model is `gpt-6.2-sol`.

```bash
"${bench[@]}" up -d app
```

1. Open `http://127.0.0.1:8041` on the host or through an SSH tunnel. Start a new assignment using the three uploads and the request in the [reconciliation example](../examples/workbench/README.md).
2. Open the completed workbook from the dashboard. Its Summary sheet should show three different text IDs. The outstanding amounts are 4 for `000731`, 2 for `731`, and 4 for `A-19`. Check the source rows against the originals. Download revision 1.
3. Recreate the app with `"${bench[@]}" up -d --force-recreate app`. Reopen revision 1 from the dashboard. Both downloads should have the same SHA-256 digest.

The ordinary `docker compose up` builds the base app. The additional Compose file selects the workbench image and enables the tool. Previously saved workbooks can still be read and downloaded with the base app.

## How a file becomes a saved revision

The model selects uploads, saved revisions pinned at the start of the turn, or explicitly referenced files from earlier assignments. The program receives their original bytes through a read-only directory at `/inputs`. It can inspect the inputs and print a short answer, or write one named deliverable to `/outputs`. Multiple calls can create multiple files. Stage receipts record input identities and SHA-256 digests, program output, and the digest of the returned file.

CSV and Markdown follow the existing text path. Agent opens each generated XLSX independently, records a searchable projection of its cells, and keeps the original workbook bytes alongside that projection. The dashboard can preview specific cells and download an exact revision, including sheets, formatting and formulas. Formulas are displayed as formulas. Publication uses the same turn and revision checks as other saved files. Stop and corrections can retire the turn while Python runs or the workbook is being checked. A late result cannot publish. Delivery recovery may fill an outstanding file while preserving previously delivered work and subsequent user edits.

Direct replacement uses Agent's existing rule that the model must first read the entire saved revision. The reader returns at most 100 projected lines per call, and the turn has a total budget of 48 tool calls. A large workbook can be inspected or used as input for a newly named output even when it exceeds the budget for in-place replacement.

## Execution choice and limits

We compared a Docker job launcher with WebAssembly Python. A Docker launcher could use arbitrary native programs but would require a privileged daemon connection or a separate launch service. The selected runtime fits the existing worker, runs Python, pandas and XlsxWriter, and only receives the files the assignment selected. The guest cannot reach host files, open a network connection or launch a host shell. Code, tool receipts and printed results are part of the existing model conversation. [Docker Engine security](https://docs.docker.com/engine/security/) · [Wasmtime security model](https://docs.wasmtime.dev/security.html) · [Python runtime and packages](https://pypi.org/project/wasi-python/0.1.6/) · [Excel support](https://claygendron.github.io/wasi-python/how-to/excel-pdf-xml/)

| Per call | Limit |
| --- | --- |
| Source and inputs | 32 KiB of Python, up to 8 selected files and 32 MiB of input |
| Execution | One guest per worker process, 15 seconds of guest execution, 10 billion units of Wasmtime fuel and 256 MiB of guest linear memory |
| Captured output | 8 KiB each for stdout and stderr, one generated file up to 1 MiB |
| Workbook preview | Up to 50,000 nonempty cells and 4 MiB of projected text |

The optional image pins both package hashes and precompiles the guest as the app user into a private cache outside the data volume. In a local x86-64 Linux measurement, initial compilation took 73 seconds and peaked at 2.85 GiB of host memory. The compiled cache occupied 362 MiB. A new process using the prepared cache generated a small workbook in 0.71 seconds and peaked at about 85 MiB. Build on a machine with headroom above the observed peak. The lock file includes a Linux ARM64 wheel. The ARM64 EC2 build at `66e7c5c` took 4 minutes 18 seconds and passed all 242 offline tests. A live model created the reconciliation workbook on EC2. The public follow-up at `3c410fc` clarified the mounted output path. EC2 carried forward its hostname patch at `6fc9c1a`. The deployment report identifies the production ARM64 image as `sha256:ed2bcda12d0ed59d4d2a88ea0390fba935a1f823e14b500987e3ada1414d462d`. The live production workbook passed the independent row checks and its download matched the workbench receipt.
