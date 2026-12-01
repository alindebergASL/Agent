"""Bind a source check and its eventual answer to the exact turn that asked to wait."""

import json


INTERVAL_SECONDS = 15 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence_waits (
    watch_id INTEGER PRIMARY KEY REFERENCES watches(id),
    waiting_turn_id INTEGER NOT NULL UNIQUE REFERENCES turns(id),
    source_tool TEXT NOT NULL,
    notice_id INTEGER UNIQUE REFERENCES watch_findings(id),
    answer_turn_id INTEGER UNIQUE REFERENCES turns(id)
);
"""

DETAILS = """
    SELECT e.watch_id, t.id AS turn_id, t.task_id, t.response AS question,
           w.request AS condition, e.source_tool
    FROM evidence_waits e JOIN turns t ON t.id=e.waiting_turn_id JOIN watches w ON w.id=e.watch_id
"""


def for_watch(db, watch_id):
    row = db.execute(DETAILS + " WHERE e.watch_id=?", (watch_id,)).fetchone()
    return dict(row) if row else None


def for_turn(db, turn_id):
    row = db.execute(DETAILS + " WHERE e.waiting_turn_id=? AND w.stopped_at IS NULL", (turn_id,)).fetchone()
    return dict(row) if row else None


def cancel(db, turn_id):
    db.execute("""UPDATE watches SET stopped_at=unixepoch() WHERE stopped_at IS NULL
                  AND id=(SELECT watch_id FROM evidence_waits WHERE waiting_turn_id=?)""", (turn_id,))


def answer_context(db, turn_id):
    row = db.execute("""SELECT f.id AS notice_id,f.watch_id,f.title,f.why,f.evidence
                        FROM evidence_waits e JOIN watch_findings f ON f.id=e.notice_id
                        WHERE e.answer_turn_id=?""", (turn_id,)).fetchone()
    return {**dict(row), "evidence": json.loads(row["evidence"])} if row else None


def can_retry(db, task_id, turn):
    if turn["status"] != "failed":
        return False
    # Every continuation of the automatic answer reopens the original source snapshot.
    return db.execute("""SELECT e.answer_turn_id FROM evidence_waits e WHERE e.answer_turn_id=(
                          SELECT id FROM turns WHERE task_id=? AND id<=? AND kind!='continuation'
                          ORDER BY id DESC LIMIT 1)""", (task_id, turn["id"])).fetchone() is not None


def deliver(store, db, wait, check_task, check_turn, notice_id):
    watch_id = wait["watch_id"]
    # Completion holds the same write lock as a manual answer, Stop, and watch cancellation.
    current = store._latest_turn(db, wait["task_id"])
    if current["id"] != wait["turn_id"] or current["status"] != "waiting":
        raise ValueError("The original turn is no longer waiting for evidence.")
    finding = db.execute("SELECT evidence FROM watch_findings WHERE id=?", (notice_id,)).fetchone()
    receipts = db.execute("""SELECT json_extract(payload,'$.source_ref') AS ref,
                                    json_extract(payload,'$.output') AS result FROM run_steps
                             WHERE task_id=? AND turn_id=? AND json_extract(payload,'$.type')='function_call_output'
                               AND json_extract(payload,'$.source_ref') IS NOT NULL""", (check_task, check_turn))
    allowed = set()
    for receipt in receipts:
        data = json.loads(receipt["result"])
        value = data.get("data")
        # Reopening an archived receipt carries source_url and is not a live read.
        if "source_url" in data or "error" in data or value is None or isinstance(value, dict) and value.get("error"):
            continue
        if f"mcp_{data.get('source')}__{data.get('tool')}" == wait["source_tool"]:
            allowed.add(f"/tasks/{check_task}/evidence/{receipt['ref']}")
    citations = json.loads(finding["evidence"])
    if not citations or not set(citations).issubset(allowed):
        raise ValueError("Resuming an assignment requires fresh evidence from its requested connected source.")
    request = "Check the attached source evidence against the pending question and finish the original assignment."
    answer = store._queue_turn(db, wait["task_id"], request, "answer")
    db.execute("UPDATE evidence_waits SET notice_id=?,answer_turn_id=? WHERE watch_id=?",
               (notice_id, answer, watch_id))
    cancel(db, wait["turn_id"])
