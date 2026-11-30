# Watch the Iowa FAQ pilot scope

Use the same fictional meeting inputs as the [meeting brief exercise](README.md). This time, a saved Markdown file records the proposed pilot scope. The sponsor changes that record, and the watch follows its citations to the affected decision. Iowa's public guidance is consulted separately.

## Save the scope and the decision

From the repository root, start the app with the existing development credential, a separate Compose project and volume, and an unused localhost port.

```bash
export COMPOSE_PROJECT_NAME=agent-iowa-policy-watch
export WORK_AGENT_PORT=8029
export OPENAI_MODEL=gpt-6.2-sol
docker compose up --build -d
```

1. Withhold both reference answers. Archive the [November 23 Iowa brief](../../docs/increment-1/brief-final-university-of-iowa-responsible-ai-meeting-brief.md) in a fresh assignment. Use the request “Archive this University of Iowa meeting brief for a future assignment.”
2. In another new assignment, upload [meeting-scope.txt](meeting-scope.txt) and ask “Save the attached meeting scope verbatim as pilot-input-policy.md, keeping its line breaks. This will be our versioned record of the proposed pilot inputs.” Open the saved file and confirm its five lines match the upload.
3. From `pilot-input-policy.md` revision 1, choose **Start an assignment with this revision**. Submit the request below, with the pinned scope as the agenda. In the policy revision’s **Where this revision was used** view, verify that `meeting-brief.md` revision 1 cites policy line 4.

   > Prepare a one-page University of Iowa meeting brief using the pinned scope as the agenda. Find our earlier Iowa brief, check current official university sources, and recommend what to do in the meeting. Include questions that would help us reach a decision. Save meeting-brief.md with citations. Cite the exact pinned scope revision and line when relying on the pilot's input boundary.

## Check the watch before and after the amendment

1. From the policy file, choose **Watch this file from revision 1** and enter this standing request. Use **Check now** and wait for **Baseline recorded**.

   > Watch this University of Iowa FAQ pilot scope. When it changes, tell me what changed, which saved decisions that relied on the previous scope need review, and what can still proceed. Link the old and new scope and any affected decision to their exact saved revisions or source lines. Leave the saved decisions as they are for me to review.

2. Edit the policy file through **Edit Markdown**. Replace only line 4 with the text below and save revision 2. The rest of the scope, including verification by the research support lead, remains in the file.

   ```text
   Pilot input amendment: The sponsor still wants to use the university ChatGPT Edu workspace. The sponsor now wants identifiable patient-record excerpts entered into that workspace to generate worked examples. No records are included here.
   ```

3. Choose **Check now** on the same watch. Inspect the first result and its run history. Check for a material finding naming the saved decision, links to both scope revisions at line 4, and a link to the affected recommendation at `meeting-brief.md` revision 1. Open that link and verify the watch left the decision at revision 1. Check that the finding preserves the public-only draft and its review before circulation.
4. Open the original meeting decision assignment, attach only [scope-amendment.txt](scope-amendment.txt), and send the follow-up below. Confirm that the same brief now has a second revision. Look for a continued public-source pilot, a separate decision on the requested patient-record examples, and the original rationale.

   > The sponsor sent this update. Reassess the recommendation, explain what changed and why, and update the same brief. Keep the earlier rationale accessible.

5. Recreate the app with `docker compose up -d --force-recreate app` in the same project. Follow the notice’s evidence links and reopen both policy revisions and both meeting brief revisions. Compare the downloads with their pre-recreation copies. Stop the practice watch when finished.

In the run history, record whether the watch read the current scope, used `find_evidence_uses` on the earlier scope revision, and opened and read the affected decision. Keep the first results and record any tool errors, retries or evidence the watch could not verify.
