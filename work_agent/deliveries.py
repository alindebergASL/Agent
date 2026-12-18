"""Named file obligations on an assignment turn and its continuations."""

from .delivery_requests import explicit_outputs


SCHEMA = """
CREATE TABLE IF NOT EXISTS delivery_files (
    turn_id INTEGER NOT NULL REFERENCES turns(id),
    name TEXT NOT NULL,
    saved_revision INTEGER,
    PRIMARY KEY(turn_id,name)
);
CREATE TABLE IF NOT EXISTS delivery_recoveries (
    turn_id INTEGER PRIMARY KEY REFERENCES turns(id),
    restart_attempt INTEGER NOT NULL DEFAULT 0
);
"""


# A name counts as saved only when its published revision can still be reopened.
FILE_STATUS = """SELECT t.task_id,f.name,a.revision IS NOT NULL AS saved
    FROM delivery_files f JOIN turns t ON t.id=f.turn_id
    LEFT JOIN artifact_revisions a ON a.task_id=t.task_id AND a.name=f.name AND a.revision=f.saved_revision"""


def files(db, turn_id):
    rows = db.execute(FILE_STATUS + " WHERE t.id=? ORDER BY f.name", (turn_id,))
    return [{"name": row["name"], "saved": bool(row["saved"])} for row in rows]


def dashboard(db):
    # Read the manifests for all current assignments in one query.
    by_task = {}
    rows = db.execute(FILE_STATUS + """ WHERE t.id=(SELECT MAX(id) FROM turns WHERE task_id=t.task_id)
                      ORDER BY t.task_id,f.name""")
    for row in rows:
        by_task.setdefault(row["task_id"], []).append({"name": row["name"], "saved": bool(row["saved"])})
    return by_task


def is_recovery(db, turn_id):
    return db.execute("SELECT 1 FROM delivery_recoveries WHERE turn_id=?", (turn_id,)).fetchone() is not None


def recovery_context(db, turn_id):
    if not is_recovery(db, turn_id):
        return None
    return _targets(db, turn_id)


def _targets(db, turn_id):
    entries = files(db, turn_id)
    return {"outstanding": [item["name"] for item in entries if not item["saved"]],
            "saved": [item["name"] for item in entries if item["saved"]]}


def answer_context(db, turn_id):
    # A Continue retries its source turn. An answer is bound only when the
    # turn asking the question already identified the expected deliverables.
    inherited = db.execute("""
        WITH origin AS (
            SELECT id,task_id,kind FROM turns
            WHERE task_id=(SELECT task_id FROM turns WHERE id=?)
              AND id<=? AND kind!='continuation' ORDER BY id DESC LIMIT 1
        )
        SELECT 1 FROM origin WHERE kind='answer' AND EXISTS (
            SELECT 1 FROM delivery_files WHERE turn_id=?
        ) AND EXISTS (
            SELECT 1 FROM delivery_files WHERE turn_id=(
                SELECT MAX(id) FROM turns WHERE task_id=origin.task_id AND id<origin.id
            )
        )
    """, (turn_id, turn_id, turn_id)).fetchone()
    return _targets(db, turn_id) if inherited else None


def inherit(db, previous, turn_id, recovery):
    # Model-chosen filenames may quote personal material. Keep the prior
    # manifest in history when the user switches away from its private scope.
    if not db.execute("""
        SELECT 1 FROM turn_context old JOIN turn_context current ON current.turn_id=?
        WHERE old.turn_id=? AND (old.private=0 OR old.choice=current.choice)
    """, (turn_id, previous)).fetchone():
        return
    # Snapshot the obligations so a correction or new follow-up starts fresh and
    # the previous turn's receipts keep describing exactly what it produced.
    db.execute("""INSERT INTO delivery_files(turn_id,name,saved_revision)
        SELECT ?,name,saved_revision FROM delivery_files WHERE turn_id=?""", (turn_id, previous))
    if recovery or is_recovery(db, previous):
        db.execute("INSERT INTO delivery_recoveries(turn_id) VALUES(?)", (turn_id,))


def recheck_inherited(db, task_id, turn_id):
    # An unchanged setting can release less after a personal edit while
    # queued. Withdraw only the copied names, keeping fresh requests intact.
    if not db.execute("SELECT 1 FROM delivery_files WHERE turn_id=?", (turn_id,)).fetchone():
        return False
    # Continue can follow an interruption before the first model request.
    # Check earlier releases for this request, including across such gaps.
    removed = db.execute("""
        DELETE FROM delivery_files WHERE turn_id=? AND name IN (
            SELECT f.name FROM delivery_files f JOIN run_steps s ON s.turn_id=f.turn_id
            JOIN json_each(s.payload,'$.items') item
            JOIN guidance_revisions g ON g.id=json_extract(item.value,'$.id')
            WHERE s.task_id=? AND f.turn_id<? AND f.turn_id>=(
                SELECT MAX(id) FROM turns WHERE task_id=? AND id<=? AND kind IN ('initial','follow-up','correction'))
              AND json_extract(s.payload,'$.type')='guidance_context'
              AND g.scope='personal' AND g.revision>json_extract(item.value,'$.revision')
              AND (g.retired OR g.text!=json_extract(item.value,'$.text') OR NOT EXISTS (
                  SELECT 1 FROM goal_revisions h WHERE h.id=g.id AND h.revision=g.revision
                    AND h.horizon=json_extract(item.value,'$.horizon')))
        )
    """, (turn_id, task_id, turn_id, task_id, turn_id)).rowcount
    if not removed or not is_recovery(db, turn_id):
        return False
    db.execute("DELETE FROM delivery_recoveries WHERE turn_id=?", (turn_id,))
    return True


def add_requested_outputs(db, turn_id, request, uploads, workbench_enabled):
    names = explicit_outputs(request, uploads)
    db.executemany("INSERT OR IGNORE INTO delivery_files(turn_id,name) VALUES(?,?)",
                   ((turn_id, name) for name in names if workbench_enabled or not name.endswith(".xlsx")))


def validate_writes(db, turn_id, names):
    targets = recovery_context(db, turn_id) or answer_context(db, turn_id)
    if targets is not None:
        for name in names:
            if name not in targets["outstanding"]:
                raise ValueError(f"Write only an outstanding deliverable from the existing list: {targets['outstanding']}.")


def record_publication(db, task_id, turn_id):
    if not db.execute("SELECT 1 FROM delivery_files WHERE turn_id=?", (turn_id,)).fetchone():
        return []
    # A file predating this request does not satisfy an obligation to update it.
    # Record only named outputs published by the current turn.
    db.execute("""UPDATE delivery_files AS f SET saved_revision=a.revision
        FROM artifact_revisions a WHERE f.turn_id=? AND a.turn_id=f.turn_id
        AND a.task_id=? AND a.name=f.name""", (turn_id, task_id))
    return [entry["name"] for entry in files(db, turn_id) if not entry["saved"]]
