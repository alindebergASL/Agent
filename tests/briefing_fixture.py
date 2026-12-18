"""Replay saved briefing and table failures on a disposable workspace, without model calls."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import tempfile

from tests.quote_fixture import call
from work_agent.commitment_tools import CommitmentTools
from work_agent.storage import Store


FIXED_NOW = datetime(2026, 12, 15, 19, 30, tzinfo=UTC)


# First retirement briefing from the ARM64 canary. Retain the literal zero-width prefixes.
RETIREMENT_BRIEF = (
    "**Today’s priority: Prepare the forum agenda.** Alex’s [agenda](\u200b/commitments/1#revision-2) is "
    "still open and due today, December 15. Handle that deadline first, then confirm the next step "
    "toward launching the pilot.\n"
    "\n"
    "**Reporting window:** Since the last revision covered by the previous morning brief, including any "
    "backlog. There are no new changes; the items below are continuing priorities.\n"
    "\n"
    "- **Pilot launch:** Alex’s [pilot-plan approval](\u200b/commitments/2#revision-2) is complete. It’s the "
    "only tracked step linked to the [short-term launch goal](\u200b/memory/1#revision-2), so the proposed "
    "next action is to confirm the first post-approval launch step.\n"
    "- **Field guide:** Morgan still owes [partner feedback](\u200b/commitments/3#revision-1), with no due "
    "date set. It’s the only tracked step linked to the [field guide goal](\u200b/memory/2#revision-1). Ask "
    "Morgan when to expect it."
)


# The six-column answer that split 000731 across lines in a 702px reading pane.
TABLE_REQUEST = (
    "Calculate outstanding quantities for each order using the evidence calculator. Subtract all "
    "receipts and signed adjustments from the ordered quantity. Keep identifiers exactly as supplied. "
    "Show the source of every input."
)
TABLE_ANSWER = """I used the evidence calculator to subtract every receipt and signed adjustment from the ordered quantity. Order IDs were matched exactly, so `731` and `000731` were treated as separate orders.

| Order ID | Ordered | Receipts | Signed adjustments | Calculation | Outstanding |
|---|---|---|---|---|---:|
| `731` | 9 ([purchasing.csv, line 2](../uploads/purchasing.csv#L2)) | 10 ([warehouse.csv, line 4](../uploads/warehouse.csv#L4)) | −3 ([corrections.csv, line 2](../uploads/corrections.csv#L2)) | 9 − 10 − (−3) | **2** |
| `A-19` | 5 ([purchasing.csv, line 3](../uploads/purchasing.csv#L3)) | 5 ([warehouse.csv, line 2](../uploads/warehouse.csv#L2)) | None ([corrections.csv, line 2](../uploads/corrections.csv#L2) and [line 3](../uploads/corrections.csv#L3) are the only adjustment rows) | 5 − 5 | **0** |
| `000731` | 20 ([purchasing.csv, line 4](../uploads/purchasing.csv#L4)) | 3 ([warehouse.csv, line 3](../uploads/warehouse.csv#L3)) and 8 ([warehouse.csv, line 5](../uploads/warehouse.csv#L5)) | +2 ([corrections.csv, line 3](../uploads/corrections.csv#L3)) | 20 − 3 − 8 − 2 | **7** |"""


def seed_table(store):
    source = Path(__file__).resolve().parents[1] / "examples" / "workbench" / "next-delivery"
    task = store.submit(TABLE_REQUEST, {file.name: file.read_bytes() for file in source.glob("*.csv")})
    if store.claim() != task:
        raise RuntimeError("Expected an empty queue for the table fixture.")
    store.complete(task, TABLE_ANSWER)
    return task


def seed_briefing(store):
    """Supply the actual saved Markdown and synthetic revision targets to the real views."""
    store.save_commitment({"title": "Prepare the forum agenda", "owner": "Alex", "due_date": "2026-12-22"})
    store.save_commitment({"title": "Approve the pilot plan", "owner": "Alex"})
    store.save_commitment({"title": "Partner feedback", "owner": "Morgan", "status": "waiting"})
    store.save_commitment({"due_date": "2026-12-15"}, item_id=1, expected_revision=1)
    store.save_commitment({"status": "done"}, item_id=2, expected_revision=1)
    store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Launch a pilot.")
    store.edit_guidance(item_id=1, expected_revision=1, text="Launch the pilot.",
                        horizon="short", commitment_ids=[2])
    store.edit_guidance(scope="personal", item_id=None, expected_revision=None, text="Publish a field guide.",
                        horizon="medium", commitment_ids=[3])
    with store._connection() as db:
        db.execute("UPDATE commitment_revisions SET updated_at='2026-12-15T19:10:00.000Z'")
    for answer in ("Prepare the agenda.", RETIREMENT_BRIEF):
        task = store.start_commitment_review("morning")
        if store.claim() != task:
            raise RuntimeError("Expected an empty queue for the briefing fixture.")
        run = store.get_run(task)
        store.record_step(task, {"type": "guidance_context", "items": run["guidance"]["items"]})
        page = CommitmentTools(store, task, run["turn_id"], "2026-12-15", morning_brief=True).page(0, [])
        store.record_step(task, {"type": "response", "response": {
            "output": [call("read", "read_commitments", offset=0)]}})
        store.record_step(task, {"type": "function_call_output", "call_id": "read", "output": json.dumps(page)})
        store.complete(task, answer)
        with store._connection() as db:
            db.execute("UPDATE turns SET created_at=? WHERE task_id=?", ("2026-12-15T19:20:00Z", task))
            db.execute("UPDATE tasks SET created_at=? WHERE id=?", ("2026-12-15T19:20:00Z", task))
    return task


if __name__ == "__main__":
    import uvicorn

    os.environ["OPENAI_API_KEY"] = ""
    os.environ["WORK_AGENT_MCP_CONFIG"] = ""
    from work_agent.web import create_app

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        store = Store(root)
        store.initialize()
        brief_id = seed_briefing(store)
        seed_table(store)
        app = create_app(root, clock=lambda: FIXED_NOW)

        @app.get("/_fixture/briefing")
        def fixture_identity():
            return {"brief_id": brief_id}

        uvicorn.run(app, host="0.0.0.0", port=8000)
