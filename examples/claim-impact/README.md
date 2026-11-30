# A decision that cites a shared project-note claim

If a dispatch rule changes, a user needs to find the decisions that depended on it, including a decision whose only citation leads through a shared project note. This probe compares that route with the existing route through a saved Markdown checklist.

From the repository root, run in a separate Compose project:

```sh
docker compose -p agent-claim-impact run --rm --build --no-deps -v "$PWD/examples/claim-impact/probe.py:/app/claim_probe.py:ro" app python -m claim_probe
```

The fixture publishes one original rule, a project-note claim and a checklist line that both cite the rule, and two equivalent decisions in separate assignments. Each decision cites exactly one intermediate. The probe queries the original source's evidence ledger, checks whether the decision preview renders its claim link and whether the claim URL opens directly, and repeats the comparison after reopening storage. It uses a temporary directory and makes no provider calls. Exit status 1 means a decision is missing from the indirect candidate list or the claim citation is not clickable.

On main at `c312e1c`, the ledger found the checklist-only decision in both checks and omitted the claim-only decision in both. The original source still listed the claim, and the exact claim URL opened directly, and the decision preview rendered the citation as plain text. This measures ledger discovery; a live agent might locate the decision through another search.

With claim citation indexing enabled, the probe should find both decisions and render the claim link in both passes. Starting the updated app over a volume with saved decisions builds the new index from their Markdown revisions. The existing decision files keep their original bytes.

To check the historical path in the browser, open the source's **Where this original was used** page and follow the claim-only decision and its **Basis** link. Edit the current project note to cite a different original and save a new revision. Recreate the test app with the same volume. The old decision should still lead to the claim it cited and the supporting source line it opened before the edit. The replacement source should list the new claim without showing the old decision as its dependent.
