"""Direct user guidance, scoped to a person, a weekly responsibility, or one assignment."""

from dataclasses import dataclass, replace
import json
import re

from . import commitments, deliveries, delivery_requests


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
class Change:
    scope: str
    excerpt: str
    item_id: int | None = None
    revision: int | None = None
    action: str = "save"
    horizon: str | None = None


@dataclass(frozen=True)
class Selection:
    goal_id: int | None = None
    planning: bool = False
    clarify: bool = False
    changes: tuple[Change, ...] = ()


def _horizon(text):
    return next((h for h in HORIZONS if goal_statement(text, h)), None)


def _edit(item, action, request, tail):
    """Grant only a complete directive. The replacement can include a condition."""
    if not item or not action:
        return ()
    command = Change(item["scope"], request, item["id"], item["revision"], action)
    if action == "retire":
        return (command,) if tail in ("", ".") else ()
    if not tail.startswith(" to ") or any(c in request for c in "?!;,\n"):
        return ()
    if ". " in " ".join(request.split()):
        return ()
    # Take complete words from the original, preserving case and spacing.
    start = len(request.split()) - len(tail[4:].split())
    replacement = request.split(None, start)[-1]
    if not replacement.strip(" ."):
        return ()
    command = replace(command, horizon=_horizon(replacement))
    return command, replace(command, excerpt=replacement)


def _instruction(sentence, items, weekly):
    """Resolve an explicit scope before considering a personal default."""
    text = sentence.casefold().removeprefix("please ").removesuffix(".")
    verb, _, target = text.partition(" ")
    if verb in _EDITS and target.startswith(("preference #", "instruction #")):
        label, _, reference = target.partition("#")
        number = reference.partition(" ")[0]
        if not number.isdecimal() or len(number) > 19:
            return ()
        item = items.get(int(number))
        if not item or (label == "preference " and item["scope"] != "personal"):
            return ()
        return _edit(item, _EDITS[verb], sentence, reference[len(number):])

    # A scope can introduce the instruction or follow it. Require the whole
    # duration at that boundary, not a keyword anywhere in the request.
    prefix, sep, _ = text.partition(", ")
    if sep:
        scope = prefix.removeprefix("just ").removeprefix("for ").removeprefix("in ")
    else:
        scope = text.partition(" for ")[2] or text.partition(" in ")[2]
    if scope.removesuffix(" only") in ("this assignment", "this edition"):
        return (Change("assignment", sentence),)
    if "every" in scope.split() and scope.endswith((" edition", " brief")):
        return (Change("responsibility", sentence),) if weekly else ()

    if text.startswith(("always ", "prefer ", "going forward, ")):
        # Only a unique standing rule with the same condition and action can
        # be replaced implicitly. Otherwise require an explicit entry number.
        condition, _, action = text.rpartition(", ")
        stem = condition + ", " + action.partition(" ")[0] + " "
        matches = [i for i in items.values() if i["scope"] == "personal" and ", " in condition
                   and i["text"].casefold().startswith(stem)]
        if not matches:
            return (Change("personal", sentence),)
        scope, action = "personal", "save"
    else:
        if verb == "drop" and target.partition(" ")[2] == "exception":
            scope = "assignment"
        elif weekly and verb == "stop" and target.endswith(" in future editions"):
            scope = "responsibility"
        else:
            return ()
        action = "retire"
        matches = [i for i in items.values() if i["scope"] == scope]
    if len(matches) != 1:
        return ()
    item, = matches
    return (Change(scope, sentence, item["id"], item["revision"], action),)


def _instructions(request, items, weekly):
    if any(c in request for c in "?!;\n") or delivery_requests.QUOTED.search(request):
        return ()
    if horizon := _horizon(request):
        return (Change("personal", request, horizon=horizon),)
    parts = request.split(". ")
    batch = [_instruction(part + ("." if i < len(parts) - 1 else ""), items, weekly)
             for i, part in enumerate(parts)]
    if all(batch):
        return tuple(change for group in batch for change in group)

    # Allow a separate direction alongside an edition change. Keep the
    # full retirement request as evidence. Never trim a personal edit.
    if batch[0] and batch[0][0].scope != "personal":
        change = batch[0][0]
        return (replace(change, excerpt=request),) if change.action == "retire" else batch[0]
    if not batch[-1]:
        return ()
    # An introductory edit must resolve to a single existing standing rule.
    verb, _, target = parts[0].casefold().partition(" ")
    if len(parts) == 2 and _EDITS.get(verb) == "save" and target.startswith("my ") and "#" not in target:
        return tuple(c for c in batch[-1] if c.scope == "personal" and c.item_id and c.action == "save")
    # Work with requested files may also declare an independent new preference.
    if delivery_requests.explicit_outputs(request, ()):
        return tuple(c for c in batch[-1] if c.item_id is None)
    return ()


def _select(request, goals, previous, pending, sources, instructions, weekly):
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
            return replace(previous, changes=())
        return Selection(changes=_instructions(request.strip(), instructions, weekly))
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
    return Selection(goal_id=selected, changes=_edit(goals.get(selected), edit, request.strip(), tail))


def _selection(db, task_id, turn_id, goals, instructions, weekly):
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
            selection = _select(turn["request"], goals, selection, pending, turn["sources"], instructions, weekly)
        receipt = json.loads(turn["payload"]) if turn["payload"] else {}
        pending = turn["status"] == "waiting" and receipt.get("type") == "goal_clarification"
        if pending:
            selection = Selection(clarify=True)
        if selection.changes and not selection.goal_id and turn["status"] in ("failed", "interrupted"):
            # An empty starting set has no receipt. A retry must not turn a
            # creation into an overwrite, or change an edit's target revision.
            prior = {i["id"]: i for i in receipt.get("items", [])
                     if not i.get("horizon") and not i.get("reminder")}
            if _instructions(turn["request"].strip(), prior, weekly) != selection.changes:
                selection = replace(selection, changes=())
        if selected := receipt.get("selected_goal"):
            prior = next((i for i in receipt["items"] if i["id"] == selected), {})
            if (selected != selection.goal_id or selected not in goals
                    or prior.get("text") != goals[selected]["text"]
                    or (selection.changes and prior.get("revision") != goals[selected]["revision"])):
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
    frame = {"schedule_id": schedule, "can_stage": False}
    if not review:
        goals = {item["id"]: item for item in items if item.get("horizon")}
        instructions = {i["id"]: i for i in items if not i.get("horizon") and not i.get("reminder")}
        selection = _selection(db, task_id, turn_id, goals, instructions, schedule)
        if not selection.planning:
            if selection.clarify or (selection.goal_id is not None and selection.goal_id not in goals):
                frame["question"] = _CLARIFY
            elif selection.goal_id is not None:
                frame["selected_goal"] = selection.goal_id
            if can_stage and selection.changes and "question" not in frame:
                frame.update(can_stage=True, changes=selection.changes)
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


def _authorize(frame, change):
    if change not in frame.get("changes", ()):
        raise ValueError("Quote the complete, explicit instruction verbatim for this scope and revision, "
                         "or make the change in Memory.")


def publish(db, task_id, turn_id, snapshot):
    drafts = db.execute("SELECT * FROM staged_guidance WHERE turn_id=? ORDER BY rowid", (turn_id,)).fetchall()
    if snapshot is None and not drafts:
        return
    current = context(db, task_id, turn_id)
    if snapshot is not None and current["items"] != snapshot["items"]:
        raise GuidanceConflict("Guidance changed while this turn was running. Review Memory and retry with current guidance.")
    for draft in drafts:
        scope = draft["scope"]
        try:
            _authorize(current, Change(scope, draft["excerpt"], draft["item_id"], draft["expected_revision"],
                                       "retire" if draft["retire"] else "save", draft["horizon"]))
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
            if scope not in ("personal", "assignment", "responsibility") or action not in ("save", "retire"):
                raise ValueError("Choose a valid guidance scope and action.")
            if scope == "responsibility" and not frame["schedule_id"]:
                raise ValueError("Only a weekly assignment can change guidance for its responsibility.")
            excerpt = _text(excerpt)
            _authorize(frame, Change(scope, excerpt, item_id, expected_revision, action, horizon))
            request = db.execute("SELECT request FROM turns WHERE id=?", (turn_id,)).fetchone()[0]
            if excerpt not in request:
                raise ValueError("Quote the current user request verbatim, including the scope.")
            retire = action == "retire"
            if horizon is not None and (retire or horizon not in HORIZONS):
                raise ValueError("Only a personal save may set a short, medium or long goal horizon.")
            current = _existing(db, item_id, expected_revision, retire)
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
