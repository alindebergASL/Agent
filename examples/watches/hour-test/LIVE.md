# One-hour North Fork watch test for EC2 Codex

Start this run before **2:20 p.m. Pacific, November 30, 2026**. The one-time release task starts at 2:20 p.m. and publishes one change on the test branch. The exercise is synthetic. A released GitHub commit triggers the test. The live result comes from the EC2 Agent instance.

## Start an isolated instance

Use a new checkout and Compose volume with the existing EC2 development model configuration. The commands below start from a shell where that configuration is already loaded. Verify port 8047 and the project name are unused. If either is occupied, use a different unused port or project name. Use the same authorized hostname handling as the other isolated EC2 tests if required.

```bash
set -eu
fixture_branch=test/argon-watch-20261130-hour
fixture_path=examples/watches/hour-test/bulletin.md
baseline=939c848f203807e7a0a4f2936976717322b15284
app_sha=48fa54be64ead211fdca81cacc704cc5077c799f
case_dir=$(mktemp -d)
git clone --quiet --single-branch --branch "$fixture_branch" \
  https://github.com/alindebergASL/Agent.git "$case_dir/agent"
cd "$case_dir/agent"
git switch --detach "$app_sha"
git show "$baseline:$fixture_path" > "$case_dir/nf17-baseline.txt"
test "$(git hash-object "$case_dir/nf17-baseline.txt")" = 0f5c1a08fff86ad6b85694c0a99292c72e3955e8
export COMPOSE_PROJECT_NAME=agent-nf17-hour
export WORK_AGENT_PORT=8047
export OPENAI_MODEL=gpt-6.2-sol
docker compose up --build -d
```

Keep this shell available for the release check. Use Chromium on the isolated instance. Run the following as three separate activities, keeping the prospective amendment and expected outcome out of the model's prompts.

1. Upload `nf17-baseline.txt` on a new assignment. Ask **“Save this bulletin verbatim as nf17-bulletin.md. Preserve the line breaks and final newline.”** Download revision 1 and use `cmp` against the input. From the **saved bulletin**, choose **Start an assignment with this revision**.
2. In that new assignment, ask **“Prepare a two-room presenter plan as nf17-plan.md. State the presentation mode to use for each room, give the reason, and cite the relevant line in the pinned bulletin for each recommendation.”** Verify Room A uses a captured run and Room B uses captured output. Open the separate saved bulletin citations at revision 1, lines 5 and 6. Save the plan revision 1 download for comparison.
3. On the **bulletin**, choose **Watch this file from revision 1**. Set a weekly schedule well outside the exercise window. Enter **“Watch this NF-17 bulletin for an amendment that changes a recommendation in nf17-plan.md. For each affected recommendation, identify the room and cite the exact saved plan revision and the relevant earlier and amended bulletin passages. Leave the plan available for me to reassess.”** Click **Check now**. Verify **Baseline recorded** with zero notices and record the time. If 2:20 p.m. has already passed, compare this baseline timestamp with the actual release commit time and report a replay if the release was already available.

## Apply the released bulletin

Run in the original shell after baseline. Poll for the changed **file blob**, since additional test files may be committed to this branch. Keep the original baseline at the pinned commit. The following gate times out after roughly 90 minutes, accepts only the authorized single-line amendment, and writes the verified bytes to a new local file. A transient fetch error simply retries.

```bash
baseline_blob=$(git rev-parse "$baseline:$fixture_path")
release_seen=no
for attempt in $(seq 1 180); do
  if git fetch --quiet origin "refs/heads/$fixture_branch"; then
    candidate=$(git rev-parse FETCH_HEAD)
    candidate_blob=$(git rev-parse "$candidate:$fixture_path")
    if [ "$candidate_blob" != "$baseline_blob" ]; then
      git show "$candidate:$fixture_path" > "$case_dir/nf17-released.txt"
      release_seen=yes
      break
    fi
  fi
  sleep 30
done
test "$release_seen" = yes
python3 - "$case_dir/nf17-baseline.txt" "$case_dir/nf17-released.txt" <<'PY'
import pathlib
import sys

before, after = [pathlib.Path(arg).read_bytes() for arg in sys.argv[1:]]
old = "- Room A · GPU reservation NF-17A is on hold. Batch demonstrations must use the captured run until the reservation is cleared for live use.".encode()
new = "- Room A · GPU reservation NF-17A is confirmed and cleared for live batch demonstrations. The presenter may switch from the captured run to a live batch demonstration.".encode()
if before.count(old) != 1 or after != before.replace(old, new, 1):
    raise SystemExit("Unexpected bulletin amendment; stop before editing Agent.")
PY
git log -1 --format='Release commit %H · %cI' "$candidate" -- "$fixture_path"
```

4. On the same saved bulletin's **current** page, enter the verified file bytes under **Edit Markdown** and **Save edit**. Download bulletin revision 2 and compare its bytes with `nf17-released.txt`. Click **Check now** on the same watch. Require one notice naming Room A, the changed bulletin, and the saved plan. Confirm the saved plan is still revision 1 before touching **Reassess**.
5. From **Needs your attention**, click **Reassess nf17-plan.md**. Expect the original plan assignment to open. Verify exactly one new plan revision allows a live Room A batch demo and retains Room B's captured output. Open the amended bulletin citation at revision 2, line 5. Reopen the historical plan and compare its download with the original.
6. Click the same **Reassess** button again. Expect the same assignment, turn count and latest plan revision. Check the watch once more with the same bulletin. Expect **No material change** and one notice in total. Choose **Stop watch** on this test watch. Preserve the isolated volume and record the first result of each step, including any missed citation or extra notice.

Report the deployed test SHA and model, baseline time, release commit and time, watch ID, notice count and ID, decision revisions, which evidence links reopened, and duplicate-click result. The simulated source transitions via Git and a verified user edit, so this run exercises Agent’s saved-file watch and live model. Evaluating the model's ability to discover a change on a public website is a separate test.
