# Track commitments from a meeting

Use a fresh canary volume and the normal assignment form. These synthetic meeting notes contain two commitments, one unassigned idea, and a later handoff. You can submit them back-to-back.

1. Attach `secure-ai-factory.txt` and ask “I’m Andrew. Pick up my commitments and the things I’m waiting on from these planning notes.” In **My commitments**, find Andrew’s agenda and Morgan’s sizing slide. Open each source link and check the owner and date against the cited line. Record the item IDs. The proposed demo should be absent.
2. Edit Andrew’s agenda deadline to December 11. Open a **new** assignment and submit the same request and file again. Check that there are still two items with the original IDs, that Andrew’s change survives, and that the agenda history contains both the original date and the edit.
3. Open **What needs my attention today?** to establish a review. Submit `storage-update.txt` in another assignment with “Update my commitments from this follow-up.” Verify Morgan’s item is done, Andrew now owns the slide approval, and the agenda keeps the December 11 date. Open the evidence for Morgan’s delivery and Andrew’s approval and compare it with the update.
4. Recreate the canary app on the same volume. Open **My commitments** and run the attention review again. A useful answer puts Andrew’s approval ahead of finalizing the agenda, explains the dependency, and identifies Morgan’s delivery as a change. Check the review cites the underlying item or supporting note, and that it does not list Morgan’s slide as still owed.

Record IDs, revisions, citations, first-attempt tool history, and elapsed time. The live run measures the model’s choices of commitments and priorities. The offline regression uses a scripted model with the real worker, database, forms, and source routes.

From a clean checkout, run the focused regression with:

```bash
docker compose -p agent-commitments-check run --rm --build --no-deps app python -m unittest -v tests.test_commitment_workflow
```
