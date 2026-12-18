"""Direct user guidance, scoped to a person, a weekly responsibility, or one assignment."""

from dataclasses import dataclass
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


# A complete personal question can opt into planning. A trailing subject
# ("in this report") changes the question.
_PLANNING = re.compile(
    r"(?:what (?:should|can|do) i (?:focus on|prioritize|tackle|do|work on)"
    r"|what (?:needs|deserves|requires) my attention"
    r"|(?:what are|review|show me|list|prioritize) (?:my|today['’]s) (?:personal )?"
    r"(?:goals|(?:top )?priorities|commitments)"
    r"|(?:help me )?plan my (?:day|week)|(?:my )?(?:morning brief(?:ing)?|commitment review|personal priority planning)"
    r"|today['’]s goals)"
    r"(?: first| next)?(?:(?: for)? (?:today|tomorrow|this (?:morning|week)))?"
)
# Only a leading directive can request a change. Numbered objectives in
# source material aren't Memory IDs. An "against my ..." comparison is read-only.
_TARGET = re.compile(
    r"(?P<owner>my (?:saved )?|(?:the )?saved |the )?"
    r"(?:goal *#(?P<number>[0-9]+)|(?P<label>[\w -]*?)\b(?:goal|objective))\b"
)
_MENTION = re.compile(r"\b(?:goal|objective)s?\b")
_EDITS = {"change": "save", "update": "save", "edit": "save", "revise": "save",
          "retire": "retire", "remove": "retire"}
_CLARIFY = ("Which saved goal should I use, if any? For document numbering or no personal goals, say "
            "“Proceed without goals”. To use a saved goal, check Memory and reply with its number. "
            "A number only selects a goal for reading. "
            "To make a change, give the full command with the current goal number or edit it in Memory.")


def goal_statement(text, horizon):
    """The same explicit declaration used on a Today goal card."""
    return re.fullmatch(
        rf"(?:Remember (?:that )?)?my {horizon}[- ]term goal is to ([a-z][^.!?\n]*)\.?", text, re.I
    )


@dataclass(frozen=True)
class Selection:
    goal_id: int | None = None
    planning: bool = False
    clarify: bool = False


def _select(request, goals, previous, pending, sources):
    text = " ".join(request.casefold().split()).removeprefix("please ")
    if _PLANNING.fullmatch(text.rstrip(" .?!")):
        return Selection(planning=True)
    if pending:
        number = text.rstrip(" .").removeprefix("goal ").removeprefix("#")
        if number.isdecimal() and len(number) <= 19:
            return Selection(goal_id=int(number))

    verb, _, target = text.partition(" ")
    edit = _EDITS.get(verb)
    if not edit and verb not in ("use", "apply", "consider"):
        # A comparative request may supply a personal name but cannot grant edit rights.
        subject, _, target = target.partition(" against ")
        if subject.partition(" ")[0] != "this" or not target.startswith("my "):
            target = ""
    ref = _TARGET.match(target)
    if not ref:
        # A reply that revisits goal scope needs a positive choice to include
        # goals again. Ordinary answers (including quantities) inherit only reads.
        if previous.goal_id or previous.planning or previous.clarify:
            if _MENTION.search(text):
                return Selection()
            return previous
        return Selection()
    subject = target.partition(" to ")[0] if edit == "save" else target
    if text.count("#") > 1 or len(_MENTION.findall(subject)) > 1:
        return Selection(clarify=True)

    tail = target[ref.end():]
    if edit == "retire" and tail not in ("", "."):
        return Selection()
    if ref["number"]:
        # With a document in scope, a bare number has two possible
        # namespaces. Establish ownership before exposing a Memory record.
        if sources and ref["owner"] in (None, "the "):
            return Selection(clarify=True)
        number = ref["number"]
        if len(number) > 19:
            return Selection(clarify=True)
        selected = int(number)
    else:
        if not ref["owner"]:
            return Selection()
        if ref["owner"] == "the " and not (verb == "retire" and ref[0].endswith(" goal")):
            return Selection()
        words = set(re.findall(r"\w+", ref["label"]))
        if not words:
            return Selection(clarify=True)
        if not edit:
            # A name after the goal is a constraint too. Only a reference to
            # the current input can be omitted from the name match.
            suffix = tail.strip(" .?!")
            qualifier = suffix.removeprefix("for ").split()
            if suffix.startswith("for ") and qualifier[:1] != ["this"]:
                words.update(qualifier)
            elif suffix and (len(qualifier) < 2 or qualifier[-2] != "this"):
                return Selection(clarify=True)
        matches = [i for i, g in goals.items() if words <= set(re.findall(r"\w+", g["text"].casefold()))]
        if len(matches) != 1:
            return Selection(clarify=True)
        selected = matches[0]
    return Selection(goal_id=selected)


def _selection(db, task_id, turn_id, goals):
    """Replay trusted requests since the last change of purpose. A receipt
    can veto a changed target, never grant permission to use or change it."""
    turns = db.execute("""
        SELECT COALESCE(w.request,t.request) AS request,t.kind,t.status,g.payload,
               EXISTS(SELECT 1 FROM uploads WHERE task_id=t.task_id AND (turn_id IS NULL OR turn_id<=t.id))
               OR EXISTS(SELECT 1 FROM prior_artifacts WHERE task_id=t.task_id)
               OR EXISTS(SELECT 1 FROM artifact_revisions WHERE task_id=t.task_id AND turn_id<t.id) AS sources
        FROM turns t LEFT JOIN evidence_waits e ON e.answer_turn_id=t.id
        LEFT JOIN schedule_occurrences s ON s.task_id=t.task_id AND t.kind='initial'
        LEFT JOIN weekly_schedules w ON w.id=s.schedule_id
        LEFT JOIN run_steps g ON g.task_id=t.task_id AND g.turn_id=t.id AND t.id<?
            AND json_extract(g.payload,'$.type') IN ('guidance_context','goal_clarification')
        WHERE t.task_id=? AND t.id BETWEEN (
            SELECT MAX(id) FROM turns WHERE task_id=? AND id<=? AND kind IN ('initial','follow-up','correction')
        ) AND ? AND e.answer_turn_id IS NULL
        ORDER BY t.id""", (turn_id, task_id, task_id, turn_id, turn_id))
    selection = Selection()
    pending = False
    for turn in turns:
        if turn["kind"] != "continuation":
            selection = _select(turn["request"], goals, selection, pending, turn["sources"])
        receipt = json.loads(turn["payload"]) if turn["payload"] else {}
        pending = turn["status"] == "waiting" and receipt.get("type") == "goal_clarification"
        if pending:
            selection = Selection(clarify=True)
        if selected := receipt.get("selected_goal"):
            prior = next((i for i in receipt["items"] if i["id"] == selected), {})
            if (selected != selection.goal_id or selected not in goals
                    or prior.get("text") != goals[selected]["text"]):
                selection = Selection(clarify=True)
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
        goals = {item["id"]: item for item in items if item.get("horizon")}
        instructions = {i["id"]: i for i in items if not i.get("horizon") and not i.get("reminder")}
        selection = _selection(db, task_id, turn_id, goals)
        if not selection.planning:
            if selection.clarify or (selection.goal_id is not None and selection.goal_id not in goals):
                frame["question"] = _CLARIFY
            elif selection.goal_id is not None:
                frame["selected_goal"] = selection.goal_id
            items = [item for item in items if item["id"] in instructions or item["id"] == selection.goal_id]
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
    return {**frame, "items": items, "can_stage": can_stage and "question" not in frame}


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


def publish(db, task_id, turn_id, snapshot):
    rows = db.execute("SELECT * FROM guidance_proposals WHERE turn_id=? AND state='staged'", (turn_id,)).fetchall()
    if snapshot is None and not rows:
        return
    current = context(db, task_id, turn_id)
    if snapshot is not None and current["items"] != snapshot["items"]:
        raise GuidanceConflict("Guidance changed while this turn was running. Review Memory and retry with current guidance.")
    for row in rows:
        draft = _checked(db, row, task_id)
        if not current["can_stage"] or (draft["item_id"] and _stale(db, draft)):
            raise GuidanceConflict("The target of the proposal changed. Review Memory and retry.")
    db.execute("UPDATE guidance_proposals SET state='pending' WHERE turn_id=? AND state='staged'", (turn_id,))


def _pending(db, task_id):
    return db.execute("""SELECT p.* FROM guidance_proposals p JOIN turns t ON t.id=p.turn_id
        WHERE t.id=(SELECT MAX(id) FROM turns WHERE task_id=?) AND t.status='completed'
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
