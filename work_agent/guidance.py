"""Direct user guidance, scoped to a person, a weekly responsibility, or one assignment."""

from . import commitments, deliveries


MAX_TEXT = 500
MAX_ACTIVE = 20
SCHEMA = """
CREATE TABLE IF NOT EXISTS guidance_revisions (
    id INTEGER NOT NULL, revision INTEGER NOT NULL, text TEXT NOT NULL,
    retired INTEGER NOT NULL CHECK(retired IN (0,1)),
    scope TEXT NOT NULL, task_id TEXT REFERENCES tasks(id), schedule_id INTEGER REFERENCES weekly_schedules(id),
    source_task_id TEXT REFERENCES tasks(id), source_turn_id INTEGER REFERENCES turns(id), excerpt TEXT,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(id, revision),
    CHECK ((scope='personal' AND task_id IS NULL AND schedule_id IS NULL) OR
           (scope='assignment' AND task_id IS NOT NULL AND schedule_id IS NULL) OR
           (scope='responsibility' AND task_id IS NULL AND schedule_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS guidance_source ON guidance_revisions(source_task_id);
CREATE INDEX IF NOT EXISTS guidance_steps ON run_steps(task_id,id)
    WHERE json_extract(payload,'$.type')='guidance_context';
CREATE TABLE IF NOT EXISTS staged_guidance (
    turn_id INTEGER NOT NULL REFERENCES turns(id), item_id INTEGER, expected_revision INTEGER,
    scope TEXT NOT NULL, excerpt TEXT NOT NULL, retire INTEGER NOT NULL,
    UNIQUE(turn_id, item_id)
);
"""


class GuidanceConflict(ValueError):
    pass


_CURRENT = """SELECT * FROM guidance_revisions g WHERE revision=(
    SELECT MAX(revision) FROM guidance_revisions WHERE id=g.id)"""


def for_schedule(db, schedule_id):
    return [dict(row) for row in db.execute(
        _CURRENT + " AND retired=0 AND schedule_id=? ORDER BY id", (schedule_id,))]


def _text(value):
    if not isinstance(value, str) or "\0" in value or not 0 < len(value.strip()) <= MAX_TEXT:
        raise ValueError(f"Supply guidance of 1 to {MAX_TEXT} characters.")
    return value.strip()


def context(db, task_id, turn_id):
    # Generated prompts can look exactly like instructions. Identify their origin
    # using durable turn metadata, both when offering the tool and at dispatch.
    turn = db.execute("""
        SELECT origin.kind,s.schedule_id,w.watch_id,e.answer_turn_id,a.turn_id AS reassessment,
               origin.id=t.id OR (origin.status='interrupted' AND origin.request=t.request) AS direct
        FROM turns t JOIN turns origin ON origin.id=(
            SELECT MAX(id) FROM turns WHERE task_id=t.task_id AND id<=t.id AND kind!='continuation')
        LEFT JOIN schedule_occurrences s ON s.task_id=t.task_id
        LEFT JOIN watch_checks w ON w.task_id=t.task_id
        LEFT JOIN evidence_waits e ON e.answer_turn_id=origin.id
        LEFT JOIN watch_reassessments a ON a.turn_id=(
            SELECT MAX(id) FROM turns WHERE task_id=t.task_id AND kind IN ('initial','follow-up'))
        WHERE t.task_id=? AND t.id=?""", (task_id, turn_id)).fetchone()
    schedule = turn["schedule_id"]
    if turn["watch_id"] or turn["reassessment"]:
        return {"items": [], "schedule_id": schedule, "can_stage": False}
    # Continue can retry a human turn lost on restart. Recoveries and evidence
    # answers stay automatic even if the user later presses Continue on them.
    can_stage = (bool(turn["direct"]) and not turn["answer_turn_id"]
                 and not (turn["kind"] == "initial" and schedule)
                 and not commitments.review_kind(db, task_id, turn_id)
                 and not deliveries.is_recovery(db, turn_id))
    items = db.execute(_CURRENT + """ AND retired=0 AND
        (scope='personal' OR task_id=? OR schedule_id=?) ORDER BY id""", (task_id, schedule))
    return {"items": [dict(row) for row in items], "schedule_id": schedule, "can_stage": can_stage}


def _existing(db, item_id, expected_revision, retire):
    if item_id is None and expected_revision is None and not retire:
        return None
    if any(type(v) is not int or not 0 < v < 2**63 for v in (item_id, expected_revision)):
        raise ValueError("To change guidance supply its ID and current revision.")
    item = db.execute("SELECT * FROM guidance_revisions WHERE id=? ORDER BY revision DESC LIMIT 1",
                      (item_id,)).fetchone()
    if not item:
        raise ValueError("Choose existing guidance.")
    if item["retired"] or item["revision"] != expected_revision:
        raise GuidanceConflict("This guidance changed. Review its current revision before editing.")
    return item


def _check_scope(db, scope, task_id, schedule_id, item_id, text, retire, *, pending_turn=None):
    """Check the projected set at staging and recheck inside the publication transaction."""
    active = {row["id"]: row["text"] for row in db.execute(
        _CURRENT + " AND retired=0 AND scope=? AND task_id IS ? AND schedule_id IS ?",
        (scope, task_id, schedule_id))}
    if item_id is not None and item_id not in active:
        raise ValueError("Guidance can only be changed in its original scope.")
    additions = []
    if pending_turn is not None:
        for draft in db.execute("SELECT * FROM staged_guidance WHERE turn_id=?", (pending_turn,)):
            if (not retire and draft["excerpt"] == text) or (item_id is not None and item_id == draft["item_id"]):
                raise ValueError("A change for this instruction is already staged.")
            if draft["scope"] == scope:
                active.pop(draft["item_id"], None)
                if not draft["retire"]:
                    additions.append(draft["excerpt"])
    if not retire:
        if text in active.values() or text in additions:
            raise ValueError("This instruction is already active in this scope.")
        if item_id is None and len(active) + len(additions) >= MAX_ACTIVE:
            raise ValueError(f"This scope already has {MAX_ACTIVE} instructions. Retire one before adding another.")


def write(db, item_id, expected_revision, text, retire, *, scope=None, task_id=None, schedule_id=None,
          source_task_id=None, source_turn_id=None, excerpt=None):
    current = _existing(db, item_id, expected_revision, retire)
    if scope is None:  # Manual edits inherit scope. New manual entries are personal.
        if current:
            scope, task_id, schedule_id = current["scope"], current["task_id"], current["schedule_id"]
        else:
            scope = "personal"
    text = current["text"] if retire else _text(text)
    _check_scope(db, scope, task_id, schedule_id, item_id, text, retire)
    if item_id is None:
        item_id = db.execute("SELECT COALESCE(MAX(id),0)+1 FROM guidance_revisions").fetchone()[0]
    db.execute("""INSERT INTO guidance_revisions
        (id,revision,text,retired,scope,task_id,schedule_id,source_task_id,source_turn_id,excerpt)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (item_id, (expected_revision or 0) + 1, text, retire, scope, task_id, schedule_id,
         source_task_id, source_turn_id, excerpt))
    return item_id


def publish(db, task_id, turn_id, snapshot):
    drafts = db.execute("SELECT * FROM staged_guidance WHERE turn_id=? ORDER BY rowid", (turn_id,)).fetchall()
    if snapshot is None and not drafts:
        return
    current = context(db, task_id, turn_id)
    if snapshot is not None and current["items"] != snapshot["items"]:
        raise GuidanceConflict("Guidance changed while this turn was running. Review it and retry.")
    for draft in drafts:
        scope = draft["scope"]
        try:
            write(db, draft["item_id"], draft["expected_revision"], draft["excerpt"], draft["retire"],
                  scope=scope, task_id=task_id if scope == "assignment" else None,
                  schedule_id=current["schedule_id"] if scope == "responsibility" else None,
                  source_task_id=task_id, source_turn_id=turn_id, excerpt=draft["excerpt"])
        except ValueError as exc:
            raise GuidanceConflict(str(exc)) from exc


class GuidanceStore:
    def list_guidance(self):
        with self._connection() as db:
            return [dict(row) for row in db.execute(_CURRENT + " ORDER BY id")]

    def guidance_history(self, item_id):
        with self._connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM guidance_revisions WHERE id=? ORDER BY revision", (item_id,))]

    def stage_guidance(self, task_id, turn_id, *, scope, item_id, expected_revision, action, excerpt):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            turn_id = self._running_turn(db, task_id, turn_id)
            frame = context(db, task_id, turn_id)
            if not frame["can_stage"]:
                raise ValueError("Only a direct user request can change guidance.")
            if scope not in ("personal", "assignment", "responsibility") or action not in ("save", "retire"):
                raise ValueError("Choose a valid guidance scope and action.")
            if scope == "responsibility" and not frame["schedule_id"]:
                raise ValueError("Only a weekly assignment can change guidance for its responsibility.")
            excerpt = _text(excerpt)
            request = db.execute("SELECT request FROM turns WHERE id=?", (turn_id,)).fetchone()[0]
            if excerpt not in request:
                raise ValueError("Quote the current user request verbatim, including the scope.")
            retire = action == "retire"
            _existing(db, item_id, expected_revision, retire)
            _check_scope(db, scope, task_id if scope == "assignment" else None,
                         frame["schedule_id"] if scope == "responsibility" else None,
                         item_id, excerpt, retire, pending_turn=turn_id)
            db.execute("""INSERT INTO staged_guidance
                (turn_id,item_id,expected_revision,scope,excerpt,retire) VALUES(?,?,?,?,?,?)""",
                (turn_id, item_id, expected_revision, scope, excerpt, retire))
            return {"id": item_id, "scope": scope, "action": action, "excerpt": excerpt}
