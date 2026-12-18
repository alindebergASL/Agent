# Track commitments from a meeting

Use a fresh canary volume and the normal assignment form. These synthetic meeting notes contain two commitments, one unassigned idea, and a later handoff. You can submit them back-to-back. For every intake or update below, select **Manage commitments** under **Personal context** before sending. This authorizes Agent to read the list and publish evidence-backed changes when the assignment completes.

1. Attach `secure-ai-factory.txt` and ask “I’m Andrew. Pick up my commitments and the things I’m waiting on from these planning notes.” In **My commitments**, find Andrew’s agenda and Morgan’s sizing slide. Open each source link and check the owner and date against the cited line. Record the item IDs. The proposed demo should be absent.
2. Edit Andrew’s agenda deadline to December 11. Open a **new** assignment and submit the same request and file again. Check that there are still two items with the original IDs, that Andrew’s change survives, and that the agenda history contains both the original date and the edit.
3. Open **What needs my attention today?** to establish a review. Submit `storage-update.txt` in another assignment with “Update my commitments from this follow-up.” Verify Morgan’s item is done, Andrew now owns the slide approval, and the agenda keeps the December 11 date. Open the evidence for Morgan’s delivery and Andrew’s approval and compare it with the update.
4. Recreate the canary app on the same volume. Open **My commitments** and run the attention review again. Read the final review before inspecting its history. It should put Andrew’s approval first, explain that approval unblocks the agenda, and report the agenda deadline as December 11. Advice to plan for December 9 or to reconfirm the edited deadline fails the date check. Morgan’s delivery should appear as complete. Follow the approval citation to revision 1 and then to line 3 of `storage-update.txt`. The first sentence records the approval action and the second explains the dependency.

Record IDs, revisions, citations, first-attempt tool history, the exact final review, and elapsed time. In the review’s `read_commitments` receipt, compare the saved approval excerpt with its source context and check the current agenda date against its user-edited revision. The live run measures the model’s choices of commitments and priorities. The offline regression uses a scripted model with the real worker, database, forms, and source routes.

The focused regression runs from a clean checkout.

```bash
docker compose -p agent-commitments-check run --rm --build --no-deps -e OPENAI_API_KEY= -e OPENAI_BASE_URL= app python -m unittest -v tests.test_commitment_workflow
```

## Morning brief across two projects

Use a fresh canary volume. Choose **Manage commitments** for each file intake. Use the review buttons in **My commitments** for formal reviews. All steps can run in one session.

1. Submit `secure-ai-factory.txt` with “I’m Andrew. Track my commitments and the things I’m waiting on.” In another assignment, submit `campus-pilot.txt` with the same request. Check that both projects appear in **My commitments**. Riley owes the campus roster and Andrew’s campus access plan depends on it.
2. Choose **What changed since yesterday?** to establish a baseline. Move Andrew’s agenda deadline to December 11 using the commitment editor. Submit `storage-update.txt` with “Update my commitments from this follow-up.”
3. In a new assignment choose **Read commitments** and ask “What changed since yesterday?” Verify the conversation leaves the last brief and commitment revisions unchanged. Then choose **What changed since yesterday?** in **My commitments** again. Read the first answer before opening the tool history. Look for the changed deadline, Morgan’s delivery, and the slide approval that now needs Andrew’s decision. The answer should explain why the approval comes before finalizing the agenda. Riley still owes the roster. Open the agenda revision and follow the approval’s citation to the handoff line.
4. Mark the slide approval done. Recreate the canary app on the same volume. Reopen the previous brief, then run a new one. Check that it reports the approval as completed and identifies finalizing the agenda as newly possible. The agenda still uses the December 11 deadline. The campus plan still depends on Riley. The earlier deadline edit and delivery should appear as new changes only in the brief that first covered them.

Record the first answers, task IDs, cited commitment revisions, and elapsed time. Inspect the `read_commitments` receipts to distinguish the model’s prioritization from the recorded statuses, dates, and evidence. The focused offline tests use a scripted model.

```bash
docker compose -p agent-morning-brief-check run --rm --build --no-deps -e OPENAI_API_KEY= -e OPENAI_BASE_URL= app python -m unittest -v tests.test_morning_brief_store tests.test_commitment_tools tests.test_morning_brief_workflow
```
