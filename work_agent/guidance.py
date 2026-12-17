"""Direct user guidance, scoped to a person, a weekly responsibility, or one assignment."""

import re

from . import commitments, deliveries


FILE_ANSWER = "I attached the requested source files."
MAX_TEXT = 500
MAX_ACTIVE = 20
HORIZONS = ("short", "medium", "long")
MAX_LINKS = 8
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
    scope TEXT NOT NULL, excerpt TEXT NOT NULL, retire INTEGER NOT NULL, horizon TEXT,
    UNIQUE(turn_id, item_id)
);
CREATE TABLE IF NOT EXISTS planning_reminders (
    id INTEGER NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY(id,revision),
    FOREIGN KEY(id,revision) REFERENCES guidance_revisions(id,revision)
);
CREATE TABLE IF NOT EXISTS goal_revisions (
    id INTEGER NOT NULL, revision INTEGER NOT NULL,
    horizon TEXT NOT NULL CHECK(horizon IN ('short','medium','long')),
    PRIMARY KEY(id,revision),
    FOREIGN KEY(id,revision) REFERENCES guidance_revisions(id,revision)
);
CREATE TABLE IF NOT EXISTS goal_links (
    id INTEGER NOT NULL, revision INTEGER NOT NULL,
    commitment_id INTEGER NOT NULL, commitment_revision INTEGER NOT NULL,
    PRIMARY KEY(id,revision,commitment_id),
    FOREIGN KEY(id,revision) REFERENCES goal_revisions(id,revision),
    FOREIGN KEY(commitment_id,commitment_revision) REFERENCES commitment_revisions(id,revision)
);
"""


class GuidanceConflict(ValueError):
    pass


_LATEST = "g.revision=(SELECT MAX(revision) FROM guidance_revisions WHERE id=g.id)"
_CURRENT = "SELECT * FROM guidance_revisions g WHERE " + _LATEST


def _items(db, where, args=(), *, links=None):
    """Only goal history and planning views resolve IDs to commitment details."""
    details = join = ""
    if links:
        revision = ("(SELECT MAX(revision) FROM commitment_revisions WHERE id=l.commitment_id)"
                    if links == "current" else "l.commitment_revision")
        details = ", c.revision AS linked_revision, c.title, c.status, c.owner, c.due_date"
        join = f"LEFT JOIN commitment_revisions c ON c.id=l.commitment_id AND c.revision={revision}"
    rows = db.execute(f"""
        SELECT g.*, r.id AS reminder, h.horizon, l.commitment_id {details}
        FROM guidance_revisions g LEFT JOIN goal_revisions h USING(id,revision)
        LEFT JOIN planning_reminders r USING(id,revision)
        LEFT JOIN goal_links l USING(id,revision) {join}
        WHERE {where} ORDER BY g.id, g.revision, l.commitment_id""", args)
    metadata = {"reminder", "horizon", "commitment_id", "linked_revision", *commitments.FIELDS}
    guidance_fields = [col[0] for col in rows.description if col[0] not in metadata]
    items = {}
    for row in rows:
        key = row["id"], row["revision"]
        if key not in items:
            item = {k: row[k] for k in guidance_fields}
            if row["reminder"]:
                item["reminder"] = True
            if row["horizon"]:
                item.update(horizon=row["horizon"], commitment_ids=[])
                if links:
                    item["links"] = []
            items[key] = item
        if row["commitment_id"] is not None:
            items[key]["commitment_ids"].append(row["commitment_id"])
            if links:
                items[key]["links"].append({
                    "id": row["commitment_id"], "revision": row["linked_revision"],
                    **{field: row[field] for field in commitments.FIELDS}})
    return list(items.values())


def active_goals(db):
    return _items(db, _LATEST + " AND g.scope='personal' AND g.retired=0 AND h.horizon IS NOT NULL",
                  links="current")


def goal_coverage(goal):
    """Report only the state of explicit links. No claim about overall progress."""
    states = {item["status"] for item in goal["links"]}
    if "open" in states:
        return "open"
    if "waiting" in states:
        return "waiting"
    return "all_done" if states else "unlinked"


def for_schedule(db, schedule_id):
    return [dict(row) for row in db.execute(
        _CURRENT + " AND retired=0 AND schedule_id=? ORDER BY id", (schedule_id,))]


def _text(value):
    if not isinstance(value, str) or "\0" in value or not 0 < len(value.strip()) <= MAX_TEXT:
        raise ValueError(f"Supply guidance of 1 to {MAX_TEXT} characters.")
    return value.strip()


# Recognize whole personal questions. A trailing subject ("in this report")
# changes the question. Leave anything open-ended on the ordinary path.
_PLANNING = re.compile(
    r"(?:what (?:should|can|do) i (?:focus on|prioritize|tackle|do|work on)"
    r"|what (?:needs|deserves|requires) my attention"
    r"|(?:what are|review|show me|list|prioritize) (?:my|today['’]s) (?:personal )?(?:goals|priorities|commitments)"
    r"|(?:help me )?plan my (?:day|week)|(?:my )?(?:morning brief(?:ing)?|commitment review|personal priority planning)"
    r"|today['’]s goals)"
    r"(?: first| next)?(?:(?: for)? (?:today|tomorrow|this (?:morning|week)))?"
)
_REFERENCE = re.compile(
    r"\b(?P<action>use|apply|against|consider|change|update|edit|retire|remove|revise) "
    r"(?P<owner>my (?:saved )?|(?:the )?saved |the )?(?P<label>[\w -]*?)\b(?:goal|objective)\b"
    r"(?: *#(?P<number>[0-9]+))?"
)
_EDITS = {"change": "save", "update": "save", "edit": "save", "revise": "save",
          "retire": "retire", "remove": "retire"}
_CLARIFY = "Which saved goal should I use? Open Memory and reply with its number, such as goal #3."


def _select(request, goals, previous):
    """Return planning, an explicit ID, zero for clarification, or None for ordinary work."""
    text = " ".join(request.casefold().split()).strip(" .?!").removeprefix("please ")
    if _PLANNING.fullmatch(text):
        return "planning"
    if not re.search(r"\b(?:goals?|objectives?)\b", text):
        return previous
    if re.search(r"\b(?:ignore|exclude|without|not|don['’]t)\b", text):
        return None
    reply = re.fullmatch(r"(?:goal|objective) *#([0-9]+)", text)
    ref = _REFERENCE.search(text)
    if not reply and not ref:
        return previous
    if len(re.findall(r"\b(?:goal|objective)\b", text)) > 1:
        return 0
    number = reply[1] if reply else ref["number"]
    if number:
        return int(number) if len(number) <= 19 else 0
    # A reference to a document's own objective is not a personal selection.
    if ref["owner"] in (None, "the ") and ref["action"] != "retire":
        return previous
    # Require every descriptor word. Never rank partial matches.
    words = set(re.findall(r"\w+", ref["label"]))
    matches = [g["id"] for g in goals if words <= set(re.findall(r"\w+", g["text"].casefold()))]
    return matches[0] if len(matches) == 1 else 0


def _selection(db, task_id, turn_id, goals):
    """Only human turns since the last new request can select personal context."""
    turns = db.execute("""
        SELECT t.id,COALESCE(w.request,t.request) AS request,t.kind,
            (SELECT json_extract(payload,'$.selected_goal') FROM run_steps
             WHERE task_id=t.task_id AND turn_id=t.id AND json_extract(payload,'$.type')='guidance_context') AS selected
        FROM turns t LEFT JOIN evidence_waits e ON e.answer_turn_id=t.id
        LEFT JOIN schedule_occurrences s ON s.task_id=t.task_id AND t.kind='initial'
        LEFT JOIN weekly_schedules w ON w.id=s.schedule_id
        WHERE t.task_id=? AND t.id BETWEEN (
            SELECT MAX(id) FROM turns WHERE task_id=? AND id<=? AND kind IN ('initial','follow-up')
        ) AND ? AND e.answer_turn_id IS NULL
        ORDER BY t.id""", (task_id, task_id, turn_id, turn_id))
    selection = None
    for turn in turns:
        if turn["id"] < turn_id and turn["selected"]:
            # A continuation follows the same identity even after a rename.
            selection = turn["selected"]
        elif turn["kind"] != "continuation":
            selection = _select(turn["request"], goals, selection)
    return selection


def context(db, task_id, turn_id):
    # Generated prompts can look exactly like instructions. Identify their origin
    # using durable turn metadata, both when offering the tool and at dispatch.
    turn = db.execute("""
        SELECT origin.kind,origin.request,s.schedule_id,w.watch_id,e.answer_turn_id,a.turn_id AS reassessment,
               origin.id=t.id OR (origin.status IN ('interrupted','failed') AND origin.request=t.request) AS direct
        FROM turns t JOIN turns origin ON origin.id=(
            SELECT MAX(id) FROM turns WHERE task_id=t.task_id AND id<=t.id AND kind!='continuation')
        LEFT JOIN schedule_occurrences s ON s.task_id=t.task_id
        LEFT JOIN watch_checks w ON w.task_id=t.task_id
        LEFT JOIN evidence_waits e ON e.answer_turn_id=origin.id
        LEFT JOIN watch_reassessments a ON a.turn_id=(
            SELECT MAX(id) FROM turns WHERE task_id=t.task_id AND id<=t.id AND kind IN ('initial','follow-up'))
        WHERE t.task_id=? AND t.id=?""", (task_id, turn_id)).fetchone()
    schedule = turn["schedule_id"]
    if turn["watch_id"] or turn["reassessment"]:
        return {"items": [], "schedule_id": schedule, "can_stage": False}
    # Continue can retry a human turn lost on restart. Recoveries and evidence
    # answers stay automatic even if the user later presses Continue on them.
    review = commitments.review_kind(db, task_id, turn_id)
    can_stage = (bool(turn["direct"]) and turn["request"] != FILE_ANSWER and not turn["answer_turn_id"]
                 and not (turn["kind"] == "initial" and schedule)
                 and not review
                 and not deliveries.is_recovery(db, turn_id))
    items = _items(db, _LATEST + """ AND retired=0 AND
        (scope='personal' OR task_id=? OR schedule_id=?)""", (task_id, schedule))
    frame = {"schedule_id": schedule, "can_stage": can_stage}
    if not review:
        goals = [item for item in items if item.get("horizon")]
        selection = _selection(db, task_id, turn_id, goals)
        if selection != "planning":
            if selection is not None:
                if any(g["id"] == selection for g in goals):
                    frame["selected_goal"] = selection
                else:
                    frame["question"] = _CLARIFY
            items = [item for item in items if not item.get("reminder") and
                     (not item.get("horizon") or item["id"] == selection)]
    # Linking a commitment next week must not renew "this week". Keep the
    # revision date for history and anchor relative words to the last text edit.
    for row in items:
        if row["scope"] == "personal" and row["revision"] > 1:
            written = db.execute("""
                SELECT updated_at FROM guidance_revisions WHERE id=? AND revision=(
                    SELECT COALESCE(MAX(revision),0)+1 FROM guidance_revisions
                    WHERE id=? AND revision<? AND text!=?)""",
                (row["id"], row["id"], row["revision"], row["text"])).fetchone()
            if written and written[0] != row["updated_at"]:
                row["text_saved_at"] = written[0]
    return {**frame, "items": items}


def _existing(db, item_id, expected_revision, retire):
    if item_id is None and expected_revision is None and not retire:
        return None
    if any(type(v) is not int or not 0 < v < 2**63 for v in (item_id, expected_revision)):
        raise ValueError("To change guidance supply its ID and current revision.")
    items = _items(db, _LATEST + " AND g.id=?", (item_id,))
    if not items:
        raise ValueError("Choose existing guidance.")
    item, = items
    if item["retired"] or item["revision"] != expected_revision:
        raise GuidanceConflict("This guidance changed. Review its current revision before editing.")
    return item


def _check_scope(db, scope, task_id, schedule_id, item_id, text, retire, *, pending_turn=None,
                 goal_changed=False):
    """Check the projected set at staging and recheck inside the publication transaction."""
    active = {row["id"]: row["text"] for row in db.execute(
        _CURRENT + " AND retired=0 AND scope=? AND task_id IS ? AND schedule_id IS ?",
        (scope, task_id, schedule_id))}
    if item_id is not None and item_id not in active:
        raise ValueError("Guidance can only be changed in its original scope.")
    if goal_changed and item_id is not None:
        active.pop(item_id)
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


def _goal(current, scope, retire, horizon, commitment_ids):
    old_horizon = (current or {}).get("horizon", "")
    old_ids = (current or {}).get("commitment_ids", [])
    if horizon is None:
        horizon = old_horizon
    if commitment_ids is None:
        commitment_ids = old_ids if horizon else []
    if (not isinstance(commitment_ids, (list, tuple)) or len(commitment_ids) > MAX_LINKS
            or any(type(i) is not int or not 0 < i < 2**63 for i in commitment_ids)
            or len(set(commitment_ids)) != len(commitment_ids)):
        raise ValueError(f"Choose up to {MAX_LINKS} distinct commitments by ID.")
    if horizon != "" and (scope != "personal" or horizon not in HORIZONS):
        raise ValueError("Only personal goals may have a short, medium or long horizon.")
    if not horizon and commitment_ids:
        raise ValueError("Select a goal horizon before linking commitments.")
    # Checkbox order can change when items move between Open, Waiting and Done.
    changed = horizon != old_horizon or sorted(commitment_ids) != old_ids
    if retire and changed:
        raise ValueError("Retire guidance without changing its goal.")
    return horizon, commitment_ids, changed


def write(db, item_id, expected_revision, text, retire, *, scope=None, task_id=None, schedule_id=None,
          source_task_id=None, source_turn_id=None, excerpt=None, horizon=None, commitment_ids=None):
    current = _existing(db, item_id, expected_revision, retire)
    if scope is None:  # Manual edits inherit scope. New manual entries are personal.
        if current:
            scope, task_id, schedule_id = current["scope"], current["task_id"], current["schedule_id"]
        else:
            scope = "personal"
    text = current["text"] if retire else _text(text)
    was_reminder = bool(current and current.get("reminder"))
    reminder = was_reminder if horizon is None else horizon == "reminder"
    if reminder and scope != "personal":
        raise ValueError("Only personal guidance can be a planning reminder.")
    horizon, commitment_ids, changed = _goal(current, scope, retire, "" if reminder else horizon, commitment_ids)
    changed |= reminder != was_reminder
    if retire and changed:
        raise ValueError("Retire guidance without changing its type.")
    _check_scope(db, scope, task_id, schedule_id, item_id, text, retire, goal_changed=changed)
    if item_id is None:
        item_id = db.execute("SELECT COALESCE(MAX(id),0)+1 FROM guidance_revisions").fetchone()[0]
    revision = (expected_revision or 0) + 1
    db.execute("""INSERT INTO guidance_revisions
        (id,revision,text,retired,scope,task_id,schedule_id,source_task_id,source_turn_id,excerpt)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (item_id, revision, text, retire, scope, task_id, schedule_id,
         source_task_id, source_turn_id, excerpt))
    if reminder:
        db.execute("INSERT INTO planning_reminders VALUES(?,?)", (item_id, revision))
    if horizon:
        db.execute("INSERT INTO goal_revisions VALUES(?,?,?)", (item_id, revision, horizon))
        for linked in commitment_ids:
            result = db.execute("""INSERT INTO goal_links
                SELECT ?,?,id,revision FROM commitment_revisions
                WHERE id=? ORDER BY revision DESC LIMIT 1""", (item_id, revision, linked))
            if not result.rowcount:
                raise ValueError("Choose existing commitments to link to this goal.")
    return item_id


def publish(db, task_id, turn_id, snapshot):
    drafts = db.execute("SELECT * FROM staged_guidance WHERE turn_id=? ORDER BY rowid", (turn_id,)).fetchall()
    if snapshot is None and not drafts:
        return
    current = context(db, task_id, turn_id)
    targets = {d["item_id"] for d in drafts if d["item_id"] is not None}
    if ((snapshot is not None and current["items"] != snapshot["items"])
            or not targets.issubset(i["id"] for i in current["items"])):
        raise GuidanceConflict("Guidance changed while this turn was running. Review Memory and retry with current guidance.")
    for draft in drafts:
        scope = draft["scope"]
        try:
            write(db, draft["item_id"], draft["expected_revision"], draft["excerpt"], draft["retire"],
                  scope=scope, task_id=task_id if scope == "assignment" else None,
                  schedule_id=current["schedule_id"] if scope == "responsibility" else None,
                  source_task_id=task_id, source_turn_id=turn_id, excerpt=draft["excerpt"],
                  horizon=draft["horizon"])
        except ValueError as exc:
            raise GuidanceConflict(str(exc)) from exc


class GuidanceStore:
    def goal_choices(self):
        with self._connection() as db:
            items, _ = commitments.current_items(db, order="status='done', id")
            return items

    def list_guidance(self):
        with self._connection() as db:
            return _items(db, _LATEST)

    def guidance_history(self, item_id):
        with self._connection() as db:
            return _items(db, "g.id=?", (item_id,), links="pinned")

    def stage_guidance(self, task_id, turn_id, *, scope, item_id, expected_revision, action, excerpt,
                       horizon=None):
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
            if horizon is not None and (retire or horizon not in HORIZONS):
                raise ValueError("Only a personal save may set a short, medium or long goal horizon.")
            if item_id is not None and not any(row["id"] == item_id for row in frame["items"]):
                raise ValueError("Choose guidance available for this request.")
            current = _existing(db, item_id, expected_revision, retire)
            if current and (current.get("horizon") or current.get("reminder")):
                ref = _REFERENCE.search(" ".join(request.casefold().split()))
                if frame.get("selected_goal") != item_id or not ref or _EDITS.get(ref["action"]) != action:
                    raise ValueError("Explicitly request a change to this goal or edit it in Memory.")
            _, _, changed = _goal(current, scope, retire, horizon, None)
            _check_scope(db, scope, task_id if scope == "assignment" else None,
                         frame["schedule_id"] if scope == "responsibility" else None,
                         item_id, excerpt, retire, pending_turn=turn_id, goal_changed=changed)
            db.execute("""INSERT INTO staged_guidance
                (turn_id,item_id,expected_revision,scope,excerpt,retire,horizon) VALUES(?,?,?,?,?,?,?)""",
                (turn_id, item_id, expected_revision, scope, excerpt, retire, horizon))
            receipt = {"id": item_id, "scope": scope, "action": action, "excerpt": excerpt}
            if horizon is not None:
                receipt["horizon"] = horizon
            return receipt
