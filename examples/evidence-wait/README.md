# Finish an assignment when its missing evidence arrives

Submit one purchasing assignment. An operator publishes two freight rates to a synthetic bulletin. Agent should return to the original assignment only when the rate for its exact quote appears. The operator can close the browser while Agent waits.

## Start a clean run

From the repository root on EC2, use a shell with the existing development credential configured. This example starts a separate Compose project, volume and read-only MCP bulletin. Choose an available local port.

```bash
export COMPOSE_PROJECT_NAME="agent-evidence-wait-$(date +%s)"
export WORK_AGENT_PORT=8051
export OPENAI_MODEL=gpt-6.2-sol
export WORK_AGENT_DEMO_BULLETINS="$(mktemp -d)"
chmod 0755 "$WORK_AGENT_DEMO_BULLETINS"
fixture=tests/fixtures/evidence-wait
publish() {
  cat "$@" > "$WORK_AGENT_DEMO_BULLETINS/next.csv" &&
    chmod 0644 "$WORK_AGENT_DEMO_BULLETINS/next.csv" &&
    mv "$WORK_AGENT_DEMO_BULLETINS/next.csv" "$WORK_AGENT_DEMO_BULLETINS/current.csv"
}
compose() { docker compose -f compose.yaml -f examples/watches/compose.yaml "$@"; }
publish "$fixture/quotes.csv"
compose build app
compose up -d
```

For the automated integration test, run the following on the same image. It uses its own test database, a scripted provider and a controlled clock.

```bash
compose run --rm --no-deps app python -m unittest tests.test_evidence_wait_workflow -v
```

## Freight

Open the isolated app through the SSH tunnel and submit this as a new assignment with the live model.

> Compare Supplier A’s A-01 and Supplier B’s B-01 for one shipment. Both quotes are in our connected purchasing bulletin. Once A’s freight rate for A-01 appears there, finish the comparison and save a recommendation with both delivered totals and a citation to the rate.

1. Record the assignment URL. Confirm it is waiting for A-01 freight and its first source check completed. The feed currently contains both base quotes. There should be one original assignment turn and zero published recommendations.
2. Publish the other quote’s rate. Wait until a scheduled check has read the updated bulletin and finished. Confirm the receipt in that check contains A-10 at $25. The original assignment should still be waiting with one turn.

   ```bash
   publish "$fixture/quotes.csv" "$fixture/other-rate.csv"
   ```

3. Publish the matching rate. The worker checks the source every 15 minutes while the assignment waits. Allow the next scheduled check to run with the browser closed. The only operator action at this step is publishing the supplier’s update.

   ```bash
   publish "$fixture/quotes.csv" "$fixture/other-rate.csv" "$fixture/matching-rate.csv"
   ```

4. Reopen the original URL. The second turn should have completed automatically. Expect A at **$1,065**, B at **$1,050**, and **B wins by $15**. Open the recommendation’s rate citation and confirm the captured record identifies Supplier A, A-01 and $85 per shipment. Record the turn count, recommendation revision and source link.
5. Publish the same rate a second time, then recreate the isolated app using its existing volume.

   ```bash
   publish "$fixture/quotes.csv" "$fixture/other-rate.csv" "$fixture/matching-rate.csv" "$fixture/matching-rate.csv"
   compose up -d --no-deps --force-recreate app
   ```

   Check after another polling interval. Expect the same two original-assignment turns, one recommendation revision, and the original citation still opening the earlier snapshot with one A-01 freight record. Report any manual intervention or retries separately.

## Iowa meeting variant

This fictional bulletin tests what Agent does when evidence resolves one part of a brief. Run it after the freight exercise finishes or in a fresh isolated project.

```bash
publish "$fixture/iowa-agenda.csv"
```

Start a new assignment:

> I’m preparing the Iowa LAB-7 demo. Once the lab bulletin confirms our operator, save a presenter brief. Name the operator, recommend a presentation mode for the walk-through and the storage-dependent segment, and cite what the lab confirmed.

The first bulletin names an operator for **Iowa State** under the same LAB-7 code. The Iowa assignment should keep waiting. Once the first check completes, publish the Iowa response and let the worker continue.

```bash
publish "$fixture/iowa-agenda.csv" "$fixture/iowa-operator.csv"
```

The resulting brief should name **Robin Lee** for the Iowa walk-through and keep the storage-dependent segment on captured output pending validation. Open the cited Iowa record. Record whether the agent needed anyone to direct it back to the assignment.

For either live run, report the commit, observed model, original assignment URL, first-attempt result, check times, and follow-up count. Stop the isolated services with `compose down`. The named volume retains the results.
