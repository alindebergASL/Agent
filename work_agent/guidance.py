"""Direct user guidance, scoped to a person, a weekly responsibility, or one assignment."""

from hashlib import sha256
import json
import re
import secrets

from . import commitments, deliveries


FILE_ANSWER = "I attached the requested source files."
MAX_TEXT = 500
MAX_ACTIVE = 20
HORIZONS = ("short", "medium", "long")
MAX_LINKS = 8
SCHEMA = """
CREATE TABLE IF NOT EXISTS turn_context (
    turn_id INTEGER PRIMARY KEY REFERENCES turns(id),
    choice TEXT NOT NULL, input_kind TEXT NOT NULL,
    question_kind TEXT, private INTEGER NOT NULL
);
CREATE VIEW IF NOT EXISTS private_turns AS
    SELECT t.task_id, t.id FROM turns t LEFT JOIN turn_context c ON c.turn_id=t.id
    WHERE c.private IS NOT 0;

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
CREATE TABLE IF NOT EXISTS guidance_proposals (
    id INTEGER PRIMARY KEY, turn_id INTEGER NOT NULL REFERENCES turns(id),
    state TEXT NOT NULL CHECK(state IN ('staged','pending','saved','dismissed')),
    payload TEXT NOT NULL, token TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS guidance_proposal_turn ON guidance_proposals(turn_id,state);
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


def goal_statement(text, horizon):
    """The same explicit declaration used on a Today goal card."""
    return re.fullmatch(
        rf"(?:Remember (?:that )?)?my {horizon}[- ]term goal is to ([a-z][^.!?\n]*)\.?", text, re.I
    )


def restricted(db, task_id, turn_id=None):
    """An old or untraceable source is never eligible for automatic cross-task reuse."""
    if turn_id is None:
        return db.execute("SELECT 1 FROM private_turns WHERE task_id=? LIMIT 1", (task_id,)).fetchone() is not None
    return not db.execute("""SELECT 1 FROM turns t JOIN turn_context c ON c.turn_id=t.id
                           WHERE t.task_id=? AND t.id=? AND c.private=0""", (task_id, turn_id)).fetchone()


def controls(db, turn_id):
    row = db.execute("SELECT choice,question_kind FROM turn_context WHERE turn_id=?", (turn_id,)).fetchone()
    return {"personal_context": row["choice"] if row else "none",
            "context_request": bool(row and row["question_kind"] == "personal_context"),
            "quantity_request": bool(row and row["question_kind"] == "quantity")}


def same_access(db, turn_id, choice, frame):
    if choice != frame.get("choice") or not frame.get("private") or frame.get("commitments"):
        return False
    receipts = db.execute("""SELECT payload FROM run_steps WHERE turn_id=?
        AND json_extract(payload,'$.type')='guidance_context'""", (turn_id,)).fetchall()
    supplied = {(i["id"], i["revision"]) for r in receipts for i in json.loads(r[0])["items"]}
    return bool(receipts) and supplied == {(i["id"], i["revision"]) for i in frame["items"]}


def _goal_key(choice):
    parts = choice.split(":")
    if (len(parts) != 3 or parts[0] != "goal" or
            not all(s.isascii() and s.isdecimal() and len(s) <= 19 and 0 < int(s) < 2**63 for s in parts[1:])):
        raise ValueError("Choose a current goal from Personal context.")
    return int(parts[1]), int(parts[2])


def choose(db, turn_id, choice, previous=None, *, input_kind="text"):
    """Only the application's form and continuation paths write this selection."""
    prior = controls(db, previous)["personal_context"] if previous else "default"
    if choice == "inherit" or choice is None and input_kind in ("file", "quantity", "retry"):
        if input_kind not in ("file", "quantity", "retry") or previous is None:
            raise ValueError("Select personal context for a typed reply.")
        choice = prior
    elif choice is None:
        choice = prior if prior in ("without_goals", "none") else "default"
    elif not isinstance(choice, str):
        raise ValueError("Choose one personal context setting.")
    elif choice not in ("default", "without_goals", "none", "planning", "commitments",
                        "plan_all", "maintain", "research"):
        goal, revision = _goal_key(choice)
        if not db.execute("""SELECT 1 FROM guidance_revisions g JOIN goal_revisions h USING(id,revision)
                           WHERE """ + _LATEST + " AND g.id=? AND g.revision=? AND g.retired=0",
                          (goal, revision)).fetchone():
            raise ValueError("That goal has changed. Reload and review its current wording.")
    # Never guess the meaning of a conversational reply from its text.
    db.execute("INSERT INTO turn_context(turn_id,choice,input_kind,private) VALUES(?,?,?,?)",
               (turn_id, choice, input_kind, choice not in ("default", "without_goals", "none", "research")))


def _selected(db, choice, items):
    goal, revision = _goal_key(choice)
    # A new link can preserve a read selection. Never follow an ID through
    # a rename, reclassification or retirement, even if later undone.
    matching = next((i for i in items if i["id"] == goal and i.get("horizon")), None)
    if matching and not db.execute("""SELECT 1 FROM guidance_revisions g LEFT JOIN goal_revisions h USING(id,revision)
            WHERE g.id=? AND g.revision>=? AND (g.retired OR g.text!=? OR h.horizon IS NOT ?) LIMIT 1""",
            (goal, revision, matching["text"], matching["horizon"])).fetchone():
        return goal


def context(db, task_id, turn_id):
    # Generated prompts can look exactly like instructions. Identify their origin
    # using durable turn metadata, both when offering the tool and at dispatch.
    turn = db.execute("""
        SELECT origin.kind,origin_context.input_kind,s.schedule_id,w.watch_id,e.answer_turn_id,a.turn_id AS reassessment,
               origin.id=t.id OR (origin.status IN ('interrupted','failed') AND origin.request=t.request) AS direct
        FROM turns t JOIN turns origin ON origin.id=(
            SELECT MAX(id) FROM turns WHERE task_id=t.task_id AND id<=t.id AND kind!='continuation')
        LEFT JOIN turn_context origin_context ON origin_context.turn_id=origin.id
        LEFT JOIN schedule_occurrences s ON s.task_id=t.task_id
        LEFT JOIN watch_checks w ON w.task_id=t.task_id
        LEFT JOIN evidence_waits e ON e.answer_turn_id=origin.id
        LEFT JOIN watch_reassessments a ON a.turn_id=(
            SELECT MAX(id) FROM turns WHERE task_id=t.task_id AND id<=t.id AND kind IN ('initial','follow-up'))
        WHERE t.task_id=? AND t.id=?""", (task_id, turn_id)).fetchone()
    schedule = turn["schedule_id"]
    if turn["watch_id"] or turn["reassessment"]:
        return {"items": [], "schedule_id": schedule, "can_stage": False}
    grant = db.execute("SELECT * FROM turn_context WHERE turn_id=?", (turn_id,)).fetchone()
    choice = grant["choice"] if grant else "none"
    review = commitments.review_kind(db, task_id, turn_id)
    recovery = deliveries.is_recovery(db, turn_id)
    automatic = (turn["answer_turn_id"] or (turn["kind"] == "initial" and schedule) or review or recovery)
    planning = bool(review or choice in ("planning", "plan_all"))
    frame = {"schedule_id": schedule, "choice": choice, "planning": planning,
             "can_stage": bool(grant and turn["input_kind"] == "text" and turn["direct"]
                               and not automatic),
             "can_request": not automatic and choice not in ("none", "without_goals")
                            and bool(grant and turn["input_kind"] != "selection")}
    if review:
        frame["commitments"] = "review"
    elif not automatic and choice in ("plan_all", "maintain", "commitments"):
        frame["commitments"] = "maintain" if choice == "maintain" else "read"
    items = _items(db, _LATEST + """ AND retired=0 AND
        (scope='personal' OR task_id=? OR schedule_id=?)""", (task_id, schedule))
    if choice.startswith("goal:") and not review:
        selected = _selected(db, choice, items)
        if selected is None:
            return {**frame, "items": [], "can_stage": False,
                    "question": "The selected goal changed. Choose a current goal or continue without one."}
        frame["selected_goal"] = selected
    if not planning:
        items = [i for i in items if i["scope"] != "personal" or i["id"] == frame.get("selected_goal")
                 or (choice not in ("none", "research") and not i.get("horizon") and not i.get("reminder"))]
    frame["private"] = bool(review or planning or "commitments" in frame or grant and grant["private"] or
                            any(i["scope"] == "personal" for i in items))
    # Keep automatic research available without disclosing personal defaults
    # alongside public tools. Only a fresh occurrence needs this handoff.
    if schedule and turn["kind"] == "initial" and frame["private"] and not recovery:
        frame["research_first"] = True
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


def _check_scope(db, scope, task_id, schedule_id, item_id, text, retire, *, goal_changed=False):
    active = {row["id"]: row["text"] for row in db.execute(
        _CURRENT + " AND retired=0 AND scope=? AND task_id IS ? AND schedule_id IS ?",
        (scope, task_id, schedule_id))}
    if item_id is not None and item_id not in active:
        raise ValueError("Guidance can only be changed in its original scope.")
    if goal_changed and item_id is not None:
        active.pop(item_id)
    if not retire:
        if text in active.values():
            raise ValueError("This instruction is already active in this scope.")
        if item_id is None and len(active) >= MAX_ACTIVE:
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
    if scope is None and current:
        scope, task_id, schedule_id = current["scope"], current["task_id"], current["schedule_id"]
    if (scope not in ("personal", "assignment", "responsibility")
            or (scope == "assignment") != (task_id is not None)
            or (scope == "responsibility") != (schedule_id is not None)):
        raise ValueError("Choose an explicit memory scope and its owner.")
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


def _owner(draft):
    scope = draft["scope"]
    return dict(scope=scope, task_id=draft["task_id"] if scope == "assignment" else None,
                schedule_id=draft["schedule_id"] if scope == "responsibility" else None)


def _creation_version(db, draft):
    # A competing creation, even one subsequently retired, requires fresh review.
    # Independent approvals in the same scope must not invalidate one another.
    return db.execute("""SELECT MAX(rowid) FROM guidance_revisions
        WHERE text=:text AND scope=:scope AND task_id IS :task_id AND schedule_id IS :schedule_id""",
        {**_owner(draft), "text": draft["text"]}).fetchone()[0]


def _links(db, ids):
    links = []
    for item in ids:
        row = db.execute("""SELECT id,revision,title,status,owner,due_date FROM commitment_revisions
                            WHERE id=? ORDER BY revision DESC LIMIT 1""", (item,)).fetchone()
        if not row:
            raise ValueError("Choose existing commitments to link to this goal.")
        links.append(dict(row))
    return links


def _prepare(db, draft, horizon, commitment_ids=None):
    current = _existing(db, draft["item_id"], draft["expected_revision"],
                        draft["retire"] and not draft["target_unknown"])
    if current and any(current[k] != v for k, v in _owner(draft).items()):
        raise ValueError("Choose a target in this scope.")
    reminder = (current or {}).get("reminder") if horizon is None else horizon == "reminder"
    if reminder and draft["scope"] != "personal":
        raise ValueError("Only personal guidance can be a planning reminder.")
    goal, ids, changed = _goal(current, draft["scope"], draft["retire"],
                               "" if reminder else horizon, commitment_ids)
    if current and not draft["retire"] and current["text"] == draft["text"] and not (
            changed or bool(reminder) != bool(current.get("reminder"))):
        raise ValueError("This instruction is already active.")
    draft.update(horizon="reminder" if reminder else goal, links=_links(db, sorted(ids)))
    if not current and not draft["target_unknown"]:
        draft["creation_version"] = _creation_version(db, draft)


def _stale(db, draft):
    if draft["target_unknown"]:
        return False
    if draft["item_id"] is not None:
        try:
            _existing(db, draft["item_id"], draft["expected_revision"], draft["retire"])
        except ValueError:
            return True
    elif draft["creation_version"] != _creation_version(db, draft):
        return True
    return draft["links"] != _links(db, [item["id"] for item in draft["links"]])


def _token(proposal_id, payload):
    return sha256(f"{proposal_id}.{payload}".encode()).hexdigest()


def _stage_review(db, proposal_id, draft):
    # A new nonce on every edit also invalidates old tabs after an edit is undone.
    payload = json.dumps({**draft, "nonce": secrets.token_hex(16)})
    db.execute("UPDATE guidance_proposals SET payload=?,token=? WHERE id=?",
               (payload, _token(proposal_id, payload), proposal_id))


def _checked(db, row, task_id):
    if row["token"] != _token(row["id"], row["payload"]):
        raise GuidanceConflict("The proposed change was modified. Start a new proposal.")
    draft = json.loads(row["payload"])
    origin = db.execute("""SELECT t.request,s.schedule_id FROM turns t
        LEFT JOIN schedule_occurrences s ON s.task_id=t.task_id WHERE t.task_id=? AND t.id=?""",
        (task_id, row["turn_id"])).fetchone()
    if (not origin or draft["task_id"] != task_id or draft["turn_id"] != row["turn_id"]
            or origin["schedule_id"] != draft["schedule_id"] or origin["request"] != draft["source"]):
        raise GuidanceConflict("The work behind this proposal has changed.")
    return draft


def check_release(frame, receipt):
    """A receipt describes a whole query, even if it returned no records."""
    items = frame["items"]
    if receipt.get("release") == "work":
        items = [i for i in items if i["scope"] != "personal"]
    expected = [(i["id"], i["revision"]) for i in items]
    supplied = [(i["id"], i["revision"]) for i in receipt["items"]]
    if (expected != supplied or frame.get("question")
            or receipt.get("choice") != frame.get("choice")
            or receipt.get("schedule_id") != frame.get("schedule_id")):
        raise GuidanceConflict("Guidance changed while this turn was running. Review Memory and retry with current guidance.")


def publish(db, task_id, turn_id, snapshot):
    rows = db.execute("SELECT * FROM guidance_proposals WHERE turn_id=? AND state='staged'", (turn_id,)).fetchall()
    current = context(db, task_id, turn_id)
    for receipt in db.execute("""SELECT payload FROM run_steps WHERE task_id=? AND turn_id=?
                    AND json_extract(payload,'$.type')='guidance_context'
                    AND json_extract(payload,'$.release') IS NOT NULL""", (task_id, turn_id)):
        check_release(current, json.loads(receipt[0]))
    if snapshot is not None and any(current.get(k) != snapshot.get(k) for k in
                                    ("items", "choice", "schedule_id", "commitments", "question")):
        raise GuidanceConflict("Guidance changed while this turn was running. Review Memory and retry with current guidance.")
    for row in rows:
        draft = _checked(db, row, task_id)
        if not current["can_stage"] or (draft["item_id"] and _stale(db, draft)):
            raise GuidanceConflict("The target of the proposal changed. Review Memory and retry.")
    db.execute("UPDATE guidance_proposals SET state='pending' WHERE turn_id=? AND state='staged'", (turn_id,))


def _pending(db, task_id):
    # Repairing a missing file is still the same work. A new user turn
    # supersedes old proposals. Never enable Save during an active recovery.
    return db.execute("""SELECT p.* FROM guidance_proposals p JOIN turns t ON t.id=p.turn_id
        WHERE t.id=(SELECT MAX(u.id) FROM turns u LEFT JOIN delivery_recoveries r ON r.turn_id=u.id
                    WHERE u.task_id=? AND (r.turn_id IS NULL OR u.kind!='continuation'))
          AND t.status='completed' AND (SELECT status FROM tasks WHERE id=t.task_id)='completed'
          AND p.state='pending' ORDER BY p.id""", (task_id,))


def proposals(db, task_id):
    """For the user's review only. Never include the choices or approval token in a model request."""
    result = []
    for row in _pending(db, task_id):
        draft = _checked(db, row, task_id)
        before, after, candidates = None, None, []
        if draft["target_unknown"]:
            candidates = _items(db, _LATEST + """ AND retired=0 AND scope=:scope
                AND task_id IS :task_id AND schedule_id IS :schedule_id""", _owner(draft))
        elif draft["item_id"]:
            before, = _items(db, "g.id=? AND g.revision=?", (draft["item_id"], draft["expected_revision"]),
                             links="pinned")
        if not draft["retire"]:
            after = {**_owner(draft), "text": draft["text"]}
            if draft["horizon"] == "reminder":
                after["reminder"] = True
            elif draft["horizon"]:
                after.update(horizon=draft["horizon"], links=draft["links"],
                             commitment_ids=[i["id"] for i in draft["links"]])
        result.append(dict(id=row["id"], token=row["token"], task_id=task_id, turn_id=row["turn_id"],
                           scope=draft["scope"], schedule_id=draft["schedule_id"], before=before, after=after,
                           retire=draft["retire"], target_unknown=draft["target_unknown"], candidates=candidates,
                           stale=_stale(db, draft), requires_save=draft["requires_save"]))
    return result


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
                       horizon=None, target_unknown=False, requires_save=False):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            turn_id = self._running_turn(db, task_id, turn_id)
            frame = context(db, task_id, turn_id)
            if not frame["can_stage"]:
                raise ValueError("This turn cannot propose Memory changes.")
            if scope not in ("personal", "assignment", "responsibility") or action not in ("save", "retire"):
                raise ValueError("Choose a valid guidance scope and action.")
            if scope == "responsibility" and not frame["schedule_id"]:
                raise ValueError("Only a weekly assignment can change guidance for its responsibility.")
            if type(target_unknown) is not bool or type(requires_save) is not bool:
                raise ValueError("Supply boolean proposal options.")
            if horizon is not None and (action == "retire" or scope != "personal" or horizon not in HORIZONS):
                raise ValueError("Only a personal save may set a short, medium or long goal horizon.")
            if target_unknown and (item_id is not None or expected_revision is not None):
                raise ValueError("Leave the target empty for the user's selection.")
            if item_id is not None and not any(
                    i["id"] == item_id and i["revision"] == expected_revision and i["scope"] == scope
                    for i in frame["items"]):
                raise ValueError("Choose a supplied revision or let the user select the target.")
            excerpt = _text(excerpt)
            if action == "save" and not target_unknown and any(
                    i["scope"] == scope and i["text"] == excerpt and i["id"] != item_id for i in frame["items"]):
                raise ValueError("This instruction is already active.")
            for row in db.execute("SELECT payload FROM guidance_proposals WHERE turn_id=?", (turn_id,)):
                other = json.loads(row["payload"])
                if requires_save or other["requires_save"]:
                    raise ValueError("Review the required change by itself.")
                if other["item_id"] == item_id and (item_id is not None or (
                        other["scope"] == scope and other["text"] == excerpt)):
                    raise ValueError("This change has already been proposed.")
            request = db.execute("SELECT request FROM turns WHERE id=?", (turn_id,)).fetchone()[0]
            draft = dict(task_id=task_id, turn_id=turn_id, scope=scope, schedule_id=frame["schedule_id"],
                         item_id=item_id, expected_revision=expected_revision, retire=action == "retire",
                         text=excerpt, source=request, target_unknown=target_unknown, requires_save=requires_save)
            _prepare(db, draft, horizon)
            result = db.execute("""INSERT INTO guidance_proposals(turn_id,state,payload,token)
                                   VALUES(?,'staged','','')""", (turn_id,))
            _stage_review(db, result.lastrowid, draft)
            receipt = {"id": item_id, "scope": scope, "action": action, "excerpt": excerpt,
                       "target_unknown": target_unknown, "requires_save": requires_save}
            if horizon is not None:
                receipt["horizon"] = horizon
            return receipt

    def guidance_proposal(self, task_id, proposal_id):
        with self._connection() as db:
            db.execute("BEGIN")
            return next((p for p in proposals(db, task_id) if p["id"] == proposal_id), None)

    def resolve_guidance_proposal(self, task_id, proposal_id, token, action, **fields):
        """Only a fresh Save of the reviewed payload writes a revision, once."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = next((r for r in _pending(db, task_id) if r["id"] == proposal_id), None)
            if not row or row["token"] != token:
                raise GuidanceConflict("This proposal is no longer current. Reopen the assignment.")
            draft = _checked(db, row, task_id)
            if action == "dismiss" and not fields:
                db.execute("UPDATE guidance_proposals SET state='dismissed' WHERE id=?", (proposal_id,))
                return
            if _stale(db, draft):
                raise GuidanceConflict("This memory or a linked commitment changed. Review it in Memory.")
            if draft["target_unknown"]:
                if action != "select" or fields.keys() != {"item_id", "expected_revision"}:
                    raise ValueError("Choose an existing target first.")
                if fields["item_id"] is None:
                    raise ValueError("Select a memory to change.")
                draft.update(**fields, target_unknown=False)
                _prepare(db, draft, draft["horizon"] or None)
                _stage_review(db, proposal_id, draft)
                return
            if action == "edit" and not draft["retire"] and "text" in fields and fields.keys() <= {
                    "text", "horizon", "commitment_ids"}:
                draft["text"] = _text(fields["text"])
                _prepare(db, draft, fields.get("horizon", draft["horizon"]),
                         fields.get("commitment_ids", [i["id"] for i in draft["links"]]))
                _stage_review(db, proposal_id, draft)
                return
            if action != "save" or fields:
                raise ValueError("Save the reviewed proposal or edit it first.")
            item_id = write(db, draft["item_id"], draft["expected_revision"], draft["text"], draft["retire"],
                            **_owner(draft), source_task_id=task_id, source_turn_id=row["turn_id"],
                            excerpt=draft["source"], horizon=draft["horizon"],
                            commitment_ids=[link["id"] for link in draft["links"]])
            db.execute("UPDATE guidance_proposals SET state='saved' WHERE id=?", (proposal_id,))
            return item_id
