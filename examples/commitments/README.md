# Track commitments from a meeting

Use a fresh canary volume and the normal assignment form. These synthetic meeting notes contain two commitments, one unassigned idea, and a later handoff. You can submit them back-to-back.

1. Attach `secure-ai-factory.txt` and ask “I’m Andrew. Pick up my commitments and the things I’m waiting on from these planning notes.” In **My commitments**, find Andrew’s agenda and Morgan’s sizing slide. Open each source link and check the owner and date against the cited line. Record the item IDs. The proposed demo should be absent.
2. Edit Andrew’s agenda deadline to December 11. Open a **new** assignment and submit the same request and file again. Check that there are still two items with the original IDs, that Andrew’s change survives, and that the agenda history contains both the original date and the edit.
3. Open **What needs my attention today?** to establish a review. Submit `storage-update.txt` in another assignment with “Update my commitments from this follow-up.” Verify Morgan’s item is done, Andrew now owns the slide approval, and the agenda keeps the December 11 date. Open the evidence for Morgan’s delivery and Andrew’s approval and compare it with the update.
4. Recreate the canary app on the same volume. Open **My commitments** and run the attention review again. Read the final review before inspecting its history. It should put Andrew’s approval first, explain that approval unblocks the agenda, and report the agenda deadline as December 11. Advice to plan for December 9 or to reconfirm the edited deadline fails the date check. Morgan’s delivery should appear as complete. Follow the approval citation to revision 1 and then to line 3 of `storage-update.txt`. The first sentence records the approval action and the second explains the dependency.

Record IDs, revisions, citations, first-attempt tool history, the exact final review, and elapsed time. In the review’s `read_commitments` receipt, compare the saved approval excerpt with its source context and check the current agenda date against its user-edited revision. The live run measures the model’s choices of commitments and priorities. The offline regression uses a scripted model with the real worker, database, forms, and source routes.

From a clean checkout, run the focused regression with:

```bash
docker compose -p agent-commitments-check run --rm --build --no-deps app python -m unittest -v tests.test_commitment_workflow
```
