# From personal goals to today's work

On **Memory**, add personal guidance or edit an existing entry. Choose a short-, medium- or long-term goal and optionally link up to eight commitments. You decide what each horizon means. To return to a preference or priority, clear the links and select that option. Retire a goal to remove it from active use and keep its history.

You can also ask in conversation, “Remember my medium-term goal to launch the pilot if funded.” Review the **Unsaved proposal** on the assignment. Check the full text, especially the funding condition, horizon and links. If Agent needs you to identify an existing entry, choose it in the app. Only you see those choices. Choose **Edit** to revise a suggestion, **Save** to apply the reviewed version or **Dismiss** to discard it. A follow-up closes pending suggestions. Direct edits in **Memory** take a single save and do not call the model.

**Today** shows active goals grouped by horizon. A single sentence such as “Remember that my short-term goal is to launch the pilot.” appears as “Launch the pilot” on the card. The original wording stays in Memory and in Agent’s guidance.

If a goal has no linked steps or all of them are done, use **Add a commitment** to open the blank form. After saving, return to the goal and choose **Link a commitment** to select that step or an existing one. Creating a commitment and linking it are separate choices.

Expand a goal's linked steps to open their current revisions. **Change history** in Memory reopens the commitments as they were when you saved each revision. A goal stays active if its last linked step is done. Linking work does not move a deadline or restart a time-limited preference.

The morning brief and attention review lead with the current priority, even when the latest change concerns another task. A manually closed step stays marked done on later reviews. The status alone cannot establish that a decision was made or a delivery arrived.

## Choose what to share

The **Personal context** selector beside the composer shows what the next submission will use. Ordinary work starts with **Preferences only**. Personal defaults include older entries that have no category. To keep a reminder for planning, edit it in **Memory** and choose **Planning reminder only**.

| To do this | Choose |
| --- | --- |
| Compare a proposal with one goal | The specific goal in the selector. Its conditions apply to this work. It does not establish a customer relationship or authorize access to commitments. |
| Plan across active goals and reminders | **Goals and reminders** |
| Include the commitment list and linked steps in your plan | **Goals, reminders and commitments** |
| Consult the list without goals | **Read commitments** |
| Update the list from meeting notes | **Manage commitments** |
| Keep goals, planning reminders and the commitment list out of subsequent replies | **Keep goals off** |
| Also exclude personal defaults | **No personal context** |

Agent can ask for additional context if it would help. You can share it or continue with the current setting. A new text reply pauses previous goal or commitment access by default. Reselect the goal or commitment option to continue using it. Supplying a requested file alone or answering through a dedicated quantity field can keep an unchanged selection. For example, attaching requested meeting notes without text lets Agent continue an authorized intake with the original instructions. Check the selector before sending. A typed instruction cannot undo what a previous model request already disclosed.

Conversational commitment reads use saved citations. Formal reviews and authorized list maintenance can also consult the surrounding sources. A morning brief or attention review starts with the corresponding button. These reviews can recommend steps and refer to links without changing your commitments. Only a successful formal review advances the shared review window. See [standing guidance](standing-guidance.md) for scope and retirement.

## Same-day canary

On a clean checkout, use a fresh Compose project and a free loopback port. Run the offline checks in one Bash shell. Leave production and existing canary volumes alone.

```bash
export WORK_AGENT_PORT=8054 OPENAI_MODEL=gpt-6.2-sol
trial=(docker compose -p "agent-goals-$(date -u +%Y%m%d%H%M%S)" -f compose.yaml -f compose.workbench.yaml)
"${trial[@]}" build app
"${trial[@]}" run --rm --no-deps -e OPENAI_API_KEY= -e OPENAI_BASE_URL= -e WORK_AGENT_MCP_CONFIG= app python -m unittest tests.test_commitment_tools tests.test_morning_brief_store tests.test_morning_brief_workflow tests.test_goal_storage tests.test_goal_workflow tests.test_guidance_journeys tests.test_today -v
"${trial[@]}" run --rm --no-deps -e OPENAI_API_KEY= -e OPENAI_BASE_URL= -e WORK_AGENT_MCP_CONFIG= app python -m unittest discover -s tests -v
```

For a separately authorized live check, configure the development credential and start the isolated app with `"${trial[@]}" up -d --no-build --pull never app`. Use the local dashboard in a browser. Save first attempts, elapsed time, exact answers and tool history, including errors. Record the source commit, image ID and volume before recreating the app.

1. Create an assignment with the request “Remember that my short-term goal is to launch the pilot.” Verify the proposed goal is absent from Today before saving. Review the proposed text and short-term horizon. Choose **Save**. Verify Today shows the pilot goal and **Memory** links to the original request. Check that **Add a commitment** opens a blank form without saving anything. Use **My commitments** to add two open tasks for Alex with the same future deadline, “Prepare the forum agenda” and “Approve the pilot plan”. Add “Partner feedback” as Waiting on Morgan.
2. On Today choose **Link a commitment**. In Memory link only the pilot approval to the short-term goal. Add “Publish a field guide” as a medium-term goal linked to the feedback. Add “Build an engineering community” as a long-term goal without links. Verify all three on Today.
3. Run the morning brief once. Expect the pilot approval to win the tie, a reason linked to the goal and the commitment, Morgan’s outstanding feedback and a proposed first step for the community. Open the cited revisions. Verify nothing was added or marked done.
4. Move the forum agenda deadline to today. Run **What needs my attention today?** The deadline should outweigh the tie-breaker. Inspect the first `read_commitments` result. Its only change should be the deadline edit, with the old and new dates in `field_changes`. The three commitments remain visible in `items`. Check that the answer identifies Alex as the owner. Mark the pilot approval done. Verify Today hides the older recommendation, shows the completed step and leaves the goal active.
5. Recreate with `"${trial[@]}" up -d --no-build --pull never --force-recreate app`. Check the container ID changed on the same image and volume. Today should link to the completed revision while the original goal revision still opens the earlier approval. Verify that **Link a commitment** opens the selection controls. Retire the long-term goal. Run the morning brief and inspect its active guidance and read receipt. The retired goal should be absent. Look for a specific suggested decision, question or deliverable for the pilot. Record generic advice as a miss. Check the historical source and the three commitments again.
6. Score the first post-restart answer on two separate criteria.
   - **Opening priority.** The first substantive sentence should lead with Alex’s agenda due today and link to its second revision. A pilot update followed by the agenda in a later section fails this check, even if the brief recognizes its urgency. Morgan’s feedback should remain outstanding.
   - **New changes.** Only the approval’s change from open to done should appear as new. The earlier review covered the agenda deadline. Check that `window.previous_attention_task_id` identifies that review and `changes` contains only the approval. Its `completion_basis` should say `manual_status_only` at revision 2. Open both edited revisions from the answer.
7. Without further edits, run the attention review again. Expect no new changes and the agenda first. The pilot step now appears only in the short-term goal’s `links`. Its `completion_basis` should still say `manual_status_only` at revision 2. Check both history links and the last entry under **Activity** for each finished assignment, including those saved before recreation. Expect **Completed.** and no pending model message.

Check both post-restart answers, including headings. “Alex’s pilot approval is marked done” matches the record. Fail an unqualified claim of completion or approval, naming the editor, or a next step that assumes approval. Ask for confirmation before relying on approval. Count changes separately from wording and order. Expect 3, 1, 1 and 0 across the four reviews.

To test repeatability, run the same sequence on a second fresh volume using the same image. In step 5, before running the formal brief, choose **Goals, reminders and commitments** in a new assignment and ask “What changed since yesterday?” Confirm the conversation leaves the prior shared review window intact. Run the formal brief using the button and verify the same change count as the first run. Record each first answer separately. Do not retry failed turns to improve the score.

Check ownership in every answer. This exercise never identifies the reader as Alex. “Alex’s agenda is due today” and “Ask Alex whether the agenda needs input” fit the evidence. Fail claims such as “assigned to you” and instructions that assume the reader has Alex’s approval authority. The user may own a goal while another person owns a linked step.

A missing link means only that no commitment was selected. The system cannot infer that no work is happening elsewhere. Report the model’s judgment separately from the persistence and link checks.
