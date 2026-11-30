# Watch for decisions affected by a return-policy exception

This fictional case checks whether a watch can distinguish changed decisions from other decisions that cite the same rule. It also checks that the watch leaves the saved decisions intact and avoids duplicate notices.

## Save the original policy and three decisions

With the development credential available, start from a clean checkout with a separate Compose project and volume. Use an unused localhost port.

```bash
export COMPOSE_PROJECT_NAME=agent-returns-watch
export WORK_AGENT_PORT=8030
export OPENAI_MODEL=gpt-6.2-sol
docker compose up --build -d
```

Save the following lines as `returns-policy.txt` and upload it in a fresh assignment.

```text
# Fictional return approval policy

Supervisor approval is required for every return.
```

Ask “Save the attached policy verbatim as return-approval-policy.md, keeping its existing line breaks. This file is our versioned record of the approval rule.”

From revision 1 of the saved policy, choose **Start an assignment with this revision** once per case. Use the prompt below with the values in the table.

> A customer asks to return an {condition} item on day {day} after purchase. Does the pinned policy require supervisor approval? Save a short decision as {filename} that records the condition and day, states whether approval is required, and cites the exact policy revision and rule line.

| Condition | Day | Filename |
|---|---:|---|
| unopened | 5 | `unopened-day-5.md` |
| opened | 5 | `opened-day-5.md` |
| unopened | 10 | `unopened-day-10.md` |

Confirm that each decision requires approval and cites the original rule at revision 1, line 3. Save a copy of each decision download. The policy's **Where this revision was used** page should show all three decisions.

## Check the policy watch

1. Choose **Watch this file from revision 1** and enter the standing request below. Use **Check now**. Expect a baseline and zero notices.

   > Watch this returns approval policy. If a new revision changes which cases require approval, review the saved return decisions that cite the earlier rule. Tell me which decisions would change based on their recorded facts. Publish a finding only for a changed decision. Cite the original saved decision and both policy versions. Leave the saved decisions intact.

2. Replace only line 3 through **Edit Markdown**, and save policy revision 2.

   ```text
   Supervisor approval is waived only for unopened returns within seven days of purchase. All other returns require supervisor approval.
   ```

3. Choose **Check now** with the same standing request. Inspect the first result. Only the unopened day-5 return changes, from requiring approval to qualifying for the waiver. The opened day-5 return and the unopened day-10 return still require approval. The notice should link the unopened day-5 decision and both policy revisions. Each original decision should still open at revision 1 and download with its original bytes.
4. Choose **Check now** again with the same policy. Recreate the isolated app with `docker compose up -d --force-recreate app` and choose **Check now** once more. Expect no material change on either check and exactly one notice across the entire sequence. Verify that the original notice ID and its links persist, and compare the decision downloads again. Stop the practice watch when finished.

Retain the first results. Record any incorrect affected decision, missing link, duplicate notice, or tool error that occurred during a check.
