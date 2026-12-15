"""Replay the recorded five-link failure on a disposable workspace, without model calls."""

from datetime import UTC, datetime
import os
from pathlib import Path
import tempfile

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


def seed_briefing(store):
    """Supply the actual saved Markdown and synthetic revision targets to the real views."""
    store.save_commitment({"title": "Prepare the forum agenda", "owner": "Alex"})
    store.save_commitment({"title": "Approve the pilot plan", "owner": "Alex"})
    store.save_commitment({"title": "Partner feedback", "owner": "Morgan", "status": "waiting"})
    store.save_commitment({"due_date": "2026-12-15"}, item_id=1, expected_revision=1)
    store.save_commitment({"status": "done"}, item_id=2, expected_revision=1)
    store.edit_guidance(item_id=None, expected_revision=None, text="Launch a pilot.")
    store.edit_guidance(item_id=1, expected_revision=1, text="Launch the pilot.")
    store.edit_guidance(item_id=None, expected_revision=None, text="Publish a field guide.")
    for answer in ("Prepare the agenda.", RETIREMENT_BRIEF):
        task = store.start_commitment_review("morning")
        if store.claim() != task:
            raise RuntimeError("Expected an empty queue for the briefing fixture.")
        run = store.get_run(task)
        store.record_step(task, {"type": "guidance_context", "items": run["guidance"]["items"]})
        store.record_commitment_review_read(task, run["turn_id"], store.commitments_snapshot()["cursor"])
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
        seed_briefing(store)
        uvicorn.run(create_app(root, clock=lambda: FIXED_NOW), host="0.0.0.0", port=8000)
