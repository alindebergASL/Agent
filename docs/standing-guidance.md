# Test standing guidance in one sitting

Use **Run now** on an isolated instance. The scripted tests also advance the application clock to the next scheduled occurrence. Neither check needs a week of observation.

## What goes where

| Where you give the instruction | Where it can affect work |
| --- | --- |
| A preference or general priority, such as using metric units | Ordinary work, weekly runs and personal planning |
| A short-, medium- or long-term goal | Personal planning, both commitment reviews and work where you explicitly select that goal |
| A planning reminder | Personal planning and both commitment reviews |
| A change for this and future editions, given on a weekly assignment | This responsibility, identified by its schedule ID. A new schedule with identical wording starts independently. |
| An explicit exception for this assignment or edition | Only that assignment, including its own follow-ups |

A conversational request can produce an **Unsaved proposal** alongside the answer. Check the scope, complete wording, conditions, links and horizon. **Save** applies the exact proposal once. **Edit** opens a draft for another review. **Dismiss** leaves Memory alone. A follow-up closes older proposals. Only a committed change shows **Saved to memory**. Follow the revision to inspect its source, edit it or retire it. **Memory available to Agent** shows the revisions provided for a turn. An answer or file is the evidence of whether the model used them well. **Weekly responsibility** shows the original request with any standing changes.

Ask “What should I focus on?” for personal planning. “What should I focus on in this report?” limits the question to the report. A planning question in chat leaves the shared review window unchanged. Use the morning brief or commitment review for linked steps and changes since the last review.

To bring one goal into an assignment, start with “Use my saved expansion goal” or “Use my saved goal #3” with its number on **Memory**. A bare “Use goal #3” can refer to a document when a file is present. Agent asks which source to use before sending personal text. Agent checks descriptive words against active goals. An unresolved name or qualifier prompts a question before the model sees any goals. Only in response to that question can you type “3”, “#3” or “goal #3” to select a goal for reading. Reply “Proceed without goals” to withdraw a selection, even while answering an ordinary work question. A reply that brings goals up again without a clear new choice drops the previous goal context. A quantity on its own preserves it. Filenames, linked commitments and matching topics never establish a customer relationship.

Ask for a new preference, replacement or retirement in your own words. If the model lacks the target, choose an entry privately on the assignment and review it before saving. A suggestion can be mistaken even when a request sounds clear. For a direct change, open **Memory** and save there without a model call. A one-time instruction can affect the current answer without any Save.

When work depends on a proposed change, Agent should pause before doing it. Save the change if appropriate, then follow up to continue. Dependent drafts are discarded, so a follow-up works from current evidence. Independent work can finish while its proposal stays unsaved.

An answer or file attachment can continue the same work. A change to the selected goal’s wording requires a fresh choice before the next model request. A link-only revision preserves a read selection. Edits require the original revision. A correction replaces the active request, so repeat the selection if it still matters. New follow-ups also start with a fresh selection. If a retry finds the target of an edit has changed or become ambiguous, check the current wording in **Memory** and give a fresh command with the goal number. The original attempt stays in history.

Entries saved without a horizon have historically applied to all work. For a private reminder, open the entry in **Memory**, clear any goal links, choose **Planning reminder only** and save. This keeps the wording and previous revisions. It does not add a goal card or schedule a notification. Earlier answers, files, notes and methods may still quote old wording. Their contents are historical sources.

Keep secrets out and use project notes for source-backed project facts. The model decides how to apply guidance. The proposal tool can only prepare a suggestion. Reading an entry grants no permission to change it. The server checks the original work, scope, reviewed values and current revision when you save. An edited proposal invalidates earlier forms, including one in a second tab. Each scope accepts up to 20 active instructions of 500 characters each.

The model receives the saved date to interpret time limits. For automatic isolation use an assignment or edition. Personal and recurring entries stay available until replaced or retired. Retirement preserves audit history, including earlier conversations. Guidance cannot change the schedule, required files or permissions. Watches and finding reassessments run without personal guidance.

## Isolated EC2 check

Use a clean checkout, a free loopback port and a new Compose project. Keep the existing production and canary containers, volumes and overrides untouched. Use the configured development credential for the live steps. From Bash, build once and run the offline checks.

```bash
export WORK_AGENT_PORT=8051
export OPENAI_MODEL=gpt-6.2-sol
trial=(docker compose -p "agent-guidance-$(date -u +%Y%m%d%H%M%S)" -f compose.yaml -f compose.workbench.yaml)
"${trial[@]}" build app
"${trial[@]}" run --rm --no-deps app python -m unittest tests.test_goal_authorization tests.test_goal_continuity tests.test_selective_memory tests.test_guidance_storage tests.test_guidance_journeys tests.test_goal_storage tests.test_goal_workflow -v
"${trial[@]}" run --rm --no-deps app python -m unittest discover -s tests -v
"${trial[@]}" up -d --no-build --pull never app
"${trial[@]}" ps
```

Use the same shell for each recreation so the project name stays fixed. Open [the local dashboard](http://127.0.0.1:8051) on the host or through an SSH tunnel. The stock checkout accepts localhost. Production hostname configuration is separate.

### One edition versus every edition

1. Open **Weekly responsibility**. Choose a time well outside this test. Save the request below, choose **Run now** and open the resulting file.

   > Prepare an internal status brief as weekly.md. Lead with Alder and then Birch. Alder is ready. Birch is awaiting approval. Include only these two updates and the run date.

2. Confirm Alder leads. On that assignment send the following message.

   > Change the lead account to Birch for this edition only. Keep the same filename.

3. Check that revision 2 of the same file leads with Birch. Save the proposal and check that its scope is limited to this assignment. Recreate the app using the command below and reopen the saved file. **Run now** should produce a fresh assignment with Alder first.

   ```bash
   "${trial[@]}" up -d --force-recreate --no-build --pull never app
   ```

4. On this fresh assignment send the following message.

   > Change the lead account to Birch for this edition and every future weekly brief. Keep the same filename.

5. Check for one new revision with Birch first. Save the proposal for future editions. Open **Weekly responsibility** and inspect **Standing changes**. Recreate again. **Run now** should keep Birch first. Follow the memory link on the new turn to the exact revision, then follow **Source request** back to the correction.
6. Retire the standing change on its memory page. **Run now** should put Alder first again. The original request, previous downloads and next weekly time should be unchanged.

### Change a priority without changing commitments

Add two equally due open commitments owned by Andrew, “Prepare the Alder agenda” and “Prepare the Birch agenda”. Pick a future date for both. Submit this as an ordinary assignment.

> Going forward, when deadlines are tied, prioritize Birch over Alder.

Review and save the personal proposal. Start a **new** assignment asking “Which agenda should I prepare first?” and run **What changed since yesterday?** from **My commitments**. Both should favor Birch. Then submit a separate assignment.

> Change my standing priority. Going forward, when deadlines are tied, prioritize Alder over Birch.

Save the reviewed replacement. Check that the same personal item has a new revision. Recreate and repeat the two questions. Both should favor Alder. Both commitment revisions should be unchanged. A formatting preference should leave that order intact. Move the Birch deadline to today as a control. The brief should recognize the newly urgent work and explain the tradeoff.

## Reporting a result

Capture the first attempt before offering any hint. Record the tested commit, image, container IDs, volume, task links, revision numbers, elapsed time, file hashes, guidance receipts and actual output order. A saved instruction with the wrong recommendation is a failure. If the model chose the wrong scope, distinguish that from a correct scope that failed to reach the next turn. Keep the canary isolated.

## Publication behavior

The worker records a guidance snapshot and sends the current text, dates, revision links and scopes to the model. Commitment reviews still have only `read_commitments`. Generated weekly prompts, automatic evidence answers and missing-file recovery cannot save instructions. **Continue** can retry an interrupted typed request.

The answer and its inactive proposals publish together. A separate short transaction applies each reviewed Save. Stop, correction, failure and pauses discard drafts. A request for clarification may require restating the instruction in the answer. If you edit visible guidance during generation, the app rejects the stale result and leaves the brief's review position unchanged. Choose **Retry with current guidance** on the failed assignment. The original files and request stay in place, and the failed attempt remains in history. Only a deliberate retry starts another attempt. An edit to a goal excluded from a document review can still make an earlier morning brief stale without blocking that document.

The worker compares the full applicable set again at publication, even when it started empty. A fresh ordinary request with no applicable items and no schedule has no guidance block, including its Pacific date. A standing preference keeps that block and the recall instructions present. This is the same behavior as an empty workspace when the only saved goal is excluded.

## Rehearse an upgrade and rollback

Treat the image and its data as a pair. The older reader in PR #40 sends personal goals to ordinary assignments and ignores the planning-reminder flag. Even **Continue** on an interrupted task can expose a reminder. SQLite integrity checks alone cannot detect this exposure. Never start that image on the upgraded live volume.

1. Before upgrading, stop writes and the worker. Record the image digest and take a protected snapshot of the entire `/data` volume, including `agent.sqlite3` and `runs/`. Preserve the original and restore a copy to a fresh isolated volume. Verify the backup against the matching image with model credentials, external connections and scheduling disabled.
2. Rehearse on synthetic data. Upgrade a copy, edit a preference, add a planning reminder and interrupt an ordinary assignment with a file. Snapshot the stopped workspace again. On separate copies, use each version’s Store to initialize and continue the assignment offline. Compare the applicable revisions before inference. Only the preference should appear on ordinary work with the new reader. Confirm that personal planning still receives the reminder. Check original file bytes, revision history, `PRAGMA integrity_check` and `PRAGMA foreign_key_check`.
3. If rollback is needed, freeze writes again and preserve the complete current volume and image digest. Compare it with the pre-upgrade snapshot using compatible readers offline. Reconcile intervening assignments, files, memory edits, commitments and schedule changes before reopening service. Check pending work for duplicate effects. Keep unsupported private entries out of the older reader. If scope or changes cannot be preserved safely, recover with a compatible fixed image and the newer snapshot.
4. For an approved downgrade, restore the pre-upgrade snapshot into a new volume with its matching older image. Apply only reconciled, compatible changes. Verify the recovered state and memory scope offline before enabling workers or access. Retain both snapshots until reconciliation is complete.
