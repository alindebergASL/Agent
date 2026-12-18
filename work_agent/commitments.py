"""A personal commitment persists across assignments. Each edit appends a revision."""

from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
import uuid

from .scheduling import PACIFIC


SCHEMA = """
CREATE TABLE IF NOT EXISTS commitment_revisions (
    sequence INTEGER PRIMARY KEY, id INTEGER NOT NULL, revision INTEGER NOT NULL,
    title TEXT NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL, due_date TEXT NOT NULL,
    author TEXT NOT NULL, source_task_id TEXT REFERENCES tasks(id), source_turn_id INTEGER REFERENCES turns(id),
    source_file TEXT NOT NULL, source_line INTEGER NOT NULL, source_page INTEGER NOT NULL,
    evidence_text TEXT NOT NULL, source_key TEXT, updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE(id,revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS commitment_intake ON commitment_revisions(source_key) WHERE revision=1;
CREATE INDEX IF NOT EXISTS commitment_evidence ON commitment_revisions(id,source_key);
CREATE TABLE IF NOT EXISTS staged_commitments (
    turn_id INTEGER NOT NULL REFERENCES turns(id), item_id INTEGER NOT NULL,
    expected_revision INTEGER, source_key TEXT NOT NULL, fields TEXT NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY(turn_id,item_id,source_key)
);
CREATE TABLE IF NOT EXISTS commitment_reviews (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id), initial_turn INTEGER NOT NULL REFERENCES turns(id),
    read_turn INTEGER REFERENCES turns(id), read_cursor INTEGER, completed_cursor INTEGER,
    kind TEXT NOT NULL DEFAULT 'attention' CHECK(kind IN ('attention','morning'))
);
"""

FIELDS = {"title": "", "owner": "", "status": "open", "due_date": ""}
STATES = ("open", "waiting", "done")
BRIEF_OPEN_LIMIT = 40
BRIEF_DONE_LIMIT = 20
BRIEF_CHANGE_LIMIT = 60


class CommitmentConflict(ValueError):
    pass


def _add_revision_context(db, entries):
    # Each revision stores a complete row. Compare adjacent revisions so an agent
    # updating status doesn't become the author of an unchanged manual deadline.
    revisions = {}
    for entry in entries:
        revisions.setdefault(entry["id"], {})[entry["revision"]] = None
    for item_id, wanted in revisions.items():
        history = db.execute("""SELECT revision,author,title,owner,status,due_date FROM commitment_revisions
                                WHERE id=? AND revision<=? ORDER BY revision""", (item_id, max(wanted)))
        previous = {}
        user_fields = {}
        status_revision = None
        for row in history:
            if row["status"] != previous.get("status"):
                status_revision = row["revision"]
            for field in FIELDS:
                if row[field] != previous.get(field, ""):
                    if row["author"] == "user":
                        user_fields[field] = row["revision"]
                    else:
                        user_fields.pop(field, None)
            if row["revision"] in wanted:
                wanted[row["revision"]] = user_fields.copy(), status_revision
            previous = dict(row)
    for entry in entries:
        manual, status_revision = revisions[entry["id"]][entry["revision"]]
        entry["user_field_revisions"] = manual
        if entry["status"] == "done":
            # A manual edit retains the prior citation, which may only describe a promise.
            entry["completion_basis"] = {
                "kind": "manual_status_only" if "status" in manual else "source_update",
                "revision": status_revision,
            }
        if previous := entry.get("previous"):
            entry["field_changes"] = {
                field: {"from": old, "to": entry[field], "editor_role": entry["author"]}
                for field, old in previous.items() if old != entry[field]
            }


def add_goal_completion_context(db, goals):
    """Resolve how each done step was closed, even when it only appears in a goal."""
    _add_revision_context(db, [link for goal in goals for link in goal["links"] if link["status"] == "done"])


def _fields(values, creating):
    if not isinstance(values, dict) or not values or not values.keys() <= FIELDS.keys():
        raise ValueError("Supply commitment fields to save.")
    result = FIELDS.copy() if creating else {}
    for key, value in values.items():
        if not isinstance(value, str) or "\0" in value:
            raise ValueError(f"Supply text for {key}.")
        result[key] = value.strip()
    if "title" in result and not 0 < len(result["title"]) <= 240:
        raise ValueError("Enter a title of 1 to 240 characters.")
    if len(result.get("owner", "")) > 120:
        raise ValueError("Enter an owner of up to 120 characters.")
    if "status" in result and result["status"] not in STATES:
        raise ValueError("Choose open, waiting, or done.")
    if due := result.get("due_date"):
        if date.fromisoformat(due).isoformat() != due:
            raise ValueError("Enter a due date as YYYY-MM-DD.")
    return result


def _current(db, item_id):
    return db.execute("SELECT * FROM commitment_revisions WHERE id=? ORDER BY revision DESC LIMIT 1",
                      (item_id,)).fetchone()


def _seen(db, item_id, key):
    # The same action can be quoted in full or as a phrase on the second read.
    # Match overlapping spans on the same immutable upload line. Disjoint
    # phrases can represent distinct actions on a line with several commitments.
    scope = "revision=1" if item_id is None else "id=?"
    args = [] if item_id is None else [item_id]
    if ":" not in key:
        return db.execute(f"SELECT id FROM commitment_revisions WHERE {scope} AND source_key=?",
                          (*args, key)).fetchone()
    anchor, start, end = key.rsplit(":", 2)
    matches = {}
    for row in db.execute(f"SELECT id,source_key FROM commitment_revisions WHERE {scope} AND source_key GLOB ?",
                          (*args, anchor + ":*")):
        _, old_start, old_end = row["source_key"].rsplit(":", 2)
        if int(start) < int(old_end) and int(old_start) < int(end):
            matches[row["id"]] = row
    if len(matches) > 1:
        raise CommitmentConflict("This citation covers several commitments. Cite the specific action's exact words.")
    return next(iter(matches.values()), None)


def _check_revision(db, item_id, expected):
    if item_id is None and expected is None:
        return None
    if type(item_id) is not int or item_id <= 0 or type(expected) is not int or expected <= 0:
        raise ValueError("Supply a commitment ID and its current revision to edit it.")
    saved = _current(db, item_id)
    if saved is None:
        raise KeyError(item_id)
    if saved["revision"] != expected:
        raise CommitmentConflict("This commitment changed. Read its current revision before editing.")
    return saved


_SOURCE = ("source_task_id", "source_turn_id", "source_file", "source_line", "source_page", "evidence_text")


def _write(db, item_id, expected, fields, author, source=None, key=None):
    if key and (seen := _seen(db, item_id, key)):
        return _current(db, seen["id"])
    current = _check_revision(db, item_id, expected)
    if current is None:
        item_id = db.execute("SELECT COALESCE(MAX(id),0)+1 FROM commitment_revisions").fetchone()[0]
        current = {**FIELDS, "source_task_id": None, "source_turn_id": None, "source_file": "",
                   "source_line": 0, "source_page": 0, "evidence_text": ""}
    elif author == "user" and all(current[k] == value for k, value in fields.items()):
        return current
    new = {**dict(current), **fields, **(source or {})}
    return db.execute("""INSERT INTO commitment_revisions
        (id,revision,title,owner,status,due_date,author,source_task_id,source_turn_id,source_file,
         source_line,source_page,evidence_text,source_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
        (item_id, (expected or 0) + 1, *(new[k] for k in FIELDS), author, *(new[k] for k in _SOURCE), key)).fetchone()


def _public(row):
    return {key: row[key] for key in row.keys() if key != "source_key"}


def _source(store, db, task_id, turn_id, filename, line, excerpt, title):
    if not isinstance(filename, str) or type(line) is not int or not isinstance(excerpt, str):
        raise ValueError("Supply a source filename, line number, and optional verbatim excerpt.")
    page = 0
    if filename:
        row = db.execute("SELECT position,content FROM uploads WHERE task_id=? AND name=?", (task_id, filename)).fetchone()
        if not row:
            raise ValueError("Choose an upload from this assignment.")
        raw = store._upload_bytes(task_id, row)
        text = store._projected_text(db, task_id, filename)
        lines = (text if text is not None else raw.decode("utf-8")).splitlines()
        if not 1 <= line <= len(lines) or not lines[line - 1].strip():
            raise ValueError("Choose a nonempty source line in the upload.")
        body = lines[line - 1]
        quote = excerpt.strip() or body.strip()
        start = body.find(quote)
        if start < 0 or body.find(quote, start + 1) >= 0:
            raise ValueError("The source excerpt must identify one passage on the cited line.")
        # A repeated upload can have a different filename or assignment. One line
        # can describe several commitments, each identified by its exact clause.
        key = f"{sha256(raw).hexdigest()}:{line}:{start}:{start + len(quote)}"
        physical = db.execute("""SELECT number FROM pdf_upload_pages WHERE task_id=? AND name=?
            AND start_line<=? AND end_line>=?""", (task_id, filename, line, line)).fetchone()
        page = physical[0] if physical else 0
    else:
        request = db.execute("SELECT request FROM turns WHERE task_id=? AND id=?", (task_id, turn_id)).fetchone()[0]
        if line or (excerpt and excerpt not in request):
            raise ValueError("For typed evidence quote the current request and use line zero.")
        quote = excerpt.strip() or request
        basis = (task_id, turn_id, excerpt.strip() or " ".join(title.casefold().split()))
        key = sha256(json.dumps(basis, ensure_ascii=False).encode()).hexdigest()
    evidence = quote if len(quote) <= 500 else quote[:499] + "…"
    return dict(source_task_id=task_id, source_turn_id=turn_id, source_file=filename,
                source_line=line, source_page=page, evidence_text=evidence), key


def review_kind(db, task_id, turn_id):
    row = db.execute("""SELECT kind FROM commitment_reviews WHERE task_id=? AND initial_turn=(
        SELECT MAX(id) FROM turns WHERE task_id=? AND id<=? AND kind IN ('initial','follow-up','correction'))""",
        (task_id, task_id, turn_id)).fetchone()
    return row["kind"] if row else None


def publish(db, turn_id):
    from .guidance import GuidanceConflict, context
    drafts = db.execute("SELECT * FROM staged_commitments WHERE turn_id=? ORDER BY rowid", (turn_id,)).fetchall()
    task_id = db.execute("SELECT task_id FROM turns WHERE id=?", (turn_id,)).fetchone()[0]
    reads = db.execute("""SELECT payload FROM run_steps WHERE task_id=? AND turn_id=?
                          AND json_extract(payload,'$.type')='commitment_context'""", (task_id, turn_id)).fetchall()
    if not drafts and not reads:
        return
    access = context(db, task_id, turn_id).get("commitments")
    if drafts and access != "maintain":
        raise CommitmentConflict("Choose commitment maintenance before updating the list.")
    # Conversation reads the current list. Formal reviews deliberately cover a
    # pinned window and leave later changes for the next review.
    latest = db.execute("""SELECT COALESCE(MAX(sequence),0),
        (SELECT COALESCE(MAX(completed_cursor),0) FROM commitment_reviews) FROM commitment_revisions""").fetchone()
    for row in reads:
        read = json.loads(row["payload"])
        window = read["cursor"], read["reviewed_cursor"]
        if read["access"] != access or (access != "review" and window != tuple(latest)):
            raise GuidanceConflict("Commitments changed during this turn. Retry with the current list.")
    for row in drafts:
        _write(db, row["item_id"] or None, row["expected_revision"], json.loads(row["fields"]),
               "agent", json.loads(row["source"]), row["source_key"])


def _context_window(text, excerpt):
    limit = 1000
    if not text:
        return excerpt
    if len(text) <= limit:
        return text
    # Stored quotes over 500 characters end in an ellipsis. If the shortened
    # prefix is ambiguous, keep the recorded quote instead of guessing a span.
    needle = excerpt.removesuffix("…") if len(excerpt) == 500 else excerpt
    start = text.find(needle)
    if start < 0 or text.find(needle, start + 1) >= 0:
        return excerpt
    left = max(0, min(start - 200, len(text) - (limit - 2)))
    right = left + limit - 2
    return ("…" if left else "") + text[left:right] + ("…" if right < len(text) else "")


def current_items(db, *, where="", order="id", limit=-1):
    rows = db.execute(f"""SELECT r.*, COUNT(*) OVER() AS total FROM commitment_revisions r WHERE revision=(
        SELECT MAX(revision) FROM commitment_revisions WHERE id=r.id) {where}
        ORDER BY {order} LIMIT ?""", (limit,))
    items = [_public(row) for row in rows]
    total = items[0]["total"] if items else 0
    for row in items:
        del row["total"]
    return items, total - len(items)


def _prior_open_evidence(db, rows):
    # A completion may cite a new confirmation that omits the original dependency.
    # Reopen the most recent preceding non-done revision of that same commitment.
    done_rows = {}
    for row in rows:
        if row["status"] == "done" and row["revision"] > 1:
            done_rows.setdefault((row["id"], row["revision"]), []).append(row)
    evidence = {}
    for (item_id, revision), copies in done_rows.items():
        prior = db.execute("""SELECT * FROM commitment_revisions WHERE id=? AND revision<? AND status!='done'
                              ORDER BY revision DESC LIMIT 1""", (item_id, revision)).fetchone()
        if not prior or not prior["source_task_id"] or all(prior[k] == copies[0][k] for k in _SOURCE):
            continue
        key = (item_id, prior["revision"])
        if key not in evidence:
            evidence[key] = {k: prior[k] for k in _SOURCE}
            evidence[key].update(revision=prior["revision"], item_url=f"/commitments/{item_id}#revision-{prior['revision']}")
        for row in copies:
            row["prior_open_evidence"] = evidence[key]
    return list(evidence.values())


class CommitmentStore:
    def check_commitment_access(self, task_id, turn_id, access, planning, *, page=None):
        """Recheck before dispatch and record the exact page just before release."""
        from .guidance import GuidanceConflict, check_release, context
        with self._connection() as db:
            db.execute("BEGIN" if page is None else "BEGIN IMMEDIATE")
            self._running_turn(db, task_id, turn_id)
            frame = context(db, task_id, turn_id)
            if (access not in ("read", "maintain", "review") or frame.get("commitments") != access
                    or (planning and not frame.get("planning"))):
                raise ValueError("Commitment access is unavailable for this turn.")
            if page is None:
                return
            # Never supplement an earlier planning request or formal review
            # with goal links from a newer revision than the one released.
            if planning or access == "review":
                releases = db.execute("""SELECT payload FROM run_steps WHERE task_id=? AND turn_id=?
                    AND json_extract(payload,'$.type')='guidance_context'
                    AND json_extract(payload,'$.release')='full'""", (task_id, turn_id)).fetchall()
                if planning and not releases:
                    raise ValueError("The planning context has not been released.")
                for row in releases:
                    check_release(frame, json.loads(row[0]))
                if "goals" in page:
                    active = [(i["id"], i["revision"]) for i in frame["items"] if i.get("horizon")]
                    if active != [(i["id"], i["revision"]) for i in page["goals"]]:
                        raise GuidanceConflict("Goals changed during planning. Review the current selection.")
            receipt = {"type": "commitment_context", "access": access, "planning": planning,
                       "cursor": page["cursor"], "reviewed_cursor": page["reviewed_cursor"],
                       **{key: [[row["id"], row["revision"]] for row in page[key]] for key in ("items", "changes")}}
            db.execute("INSERT INTO run_steps(task_id,turn_id,payload) VALUES(?,?,?)",
                       (task_id, turn_id, json.dumps(receipt)))

    def add_commitment_review_context(self, rows, *, morning_brief=False, expand_sources=True):
        """Enrich the model's current page from the cited immutable sources."""
        with self._connection() as db:
            _add_revision_context(db, rows)
            supporting = _prior_open_evidence(db, rows) if morning_brief else []
            by_source = {}
            for row in [*rows, *supporting]:
                row["source_context"] = row["evidence_text"]
                # Reading commitments does not grant access to the surrounding
                # conversation or upload, whose original scope can be unknown.
                if expand_sources and row["source_task_id"]:
                    # Upload filenames are unique per task. A typed request belongs to one turn.
                    source = (row["source_task_id"], row["source_file"],
                              None if row["source_file"] else row["source_turn_id"])
                    by_source.setdefault(source, []).append(row)

            for (task_id, filename, turn_id), entries in by_source.items():
                if filename:
                    raw = self.read_upload_text(task_id, filename)
                    if raw is None:
                        continue
                    lines = raw.decode("utf-8").splitlines()
                    first = lines[0][:240] if lines and morning_brief else ""
                    for entry in entries:
                        line = entry["source_line"]
                        if 1 <= line <= len(lines):
                            entry["source_context"] = _context_window(lines[line - 1], entry["evidence_text"])
                            if first.strip() and line > 1 and not entry["source_page"] and lines[0] != lines[line - 1]:
                                entry["source_first_line"] = first
                else:
                    request = db.execute("SELECT request FROM turns WHERE task_id=? AND id=?",
                                         (task_id, turn_id)).fetchone()
                    if request:
                        for entry in entries:
                            entry["source_context"] = _context_window(request[0], entry["evidence_text"])

    def commitments_snapshot(self, *, planning=False):
        return self._commitments_snapshot(limit=None, planning=planning)

    def commitment_review_snapshot(self, limit):
        if type(limit) is not int or limit < 1:
            raise ValueError("Use a positive review limit.")
        return self._commitments_snapshot(limit=limit)

    def morning_brief_snapshot(self, today, time_zone=PACIFIC):
        yesterday = date.fromisoformat(today) - timedelta(days=1)
        since = datetime.combine(yesterday, time.min, tzinfo=time_zone)
        return self._commitments_snapshot(limit=None, first_brief_since=since)

    def _commitments_snapshot(self, limit, *, first_brief_since=None, planning=False):
        # A review reads a single consistent snapshot, including its previous
        # watermark. Consume the oldest contiguous changes, even if newer edits
        # warrant a higher priority in the separate current-items list.
        with self._connection() as db:
            db.execute("BEGIN")
            morning = first_brief_since is not None
            omitted_done = 0
            if limit is None and not morning:
                items, omitted_open = current_items(db)
            else:
                items, omitted_open = current_items(
                    db, where="AND status!='done'", order="due_date='', due_date, status='waiting', id",
                    limit=BRIEF_OPEN_LIMIT if morning else limit)
            if morning:
                done, omitted_done = current_items(db, where="AND status='done'", order="sequence DESC",
                                                   limit=BRIEF_DONE_LIMIT)
                items.extend(done)
            bound = BRIEF_CHANGE_LIMIT if morning else (limit if limit is not None else -1)
            # Keep both history links, but only report an edit once. A smaller
            # batch finishing late must never move the shared position backwards.
            latest = {}
            for row in db.execute("""SELECT kind,task_id,completed_cursor,read_turn FROM (
                SELECT *, ROW_NUMBER() OVER(PARTITION BY kind ORDER BY completed_cursor DESC,read_turn DESC) AS rank
                FROM commitment_reviews WHERE completed_cursor IS NOT NULL) WHERE rank=1"""):
                latest[row["kind"]] = row
            baseline = max(latest.values(), key=lambda row: (row["completed_cursor"], row["read_turn"]), default=None)
            reviewed = baseline["completed_cursor"] if baseline else 0
            since = ""  # All stored timestamps compare after the empty string.
            if morning and baseline is None:
                since = first_brief_since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            rows = db.execute("""SELECT r.*, COUNT(*) OVER() AS total, p.title AS old_title,
                p.owner AS old_owner, p.status AS old_status, p.due_date AS old_due_date
                FROM commitment_revisions r LEFT JOIN commitment_revisions p ON p.id=r.id AND p.revision=r.revision-1
                WHERE r.sequence>? AND r.updated_at>=? ORDER BY r.sequence LIMIT ?""", (reviewed, since, bound))
            changes = []
            total_changes = 0
            for row in rows:
                change = _public(row)
                total_changes = change.pop("total")
                previous = {field: change.pop("old_" + field) for field in FIELDS}
                change["previous"] = previous if row["revision"] > 1 else None
                changes.append(change)
            cursor = changes[-1]["sequence"] if changes else reviewed
            if morning and not changes and not baseline:
                # Even an empty first brief covers all revisions before yesterday.
                # Later edits, including those during generation, have a higher sequence.
                cursor = db.execute("SELECT COALESCE(MAX(sequence),0) FROM commitment_revisions").fetchone()[0]
            previous_kind = baseline["kind"] if baseline else None
            result = dict(items=items, changes=changes, cursor=cursor, reviewed_cursor=reviewed,
                          previous_review_kind=previous_kind,
                          latest_review_task_id=latest["attention"]["task_id"] if "attention" in latest else None,
                          latest_morning_brief_task_id=latest["morning"]["task_id"] if "morning" in latest else None,
                          other_open_items=omitted_open, remaining_changes=total_changes - len(changes))
            if morning:
                result["other_done_items"] = omitted_done
            if morning or limit is not None:
                result["window"] = {
                    "since_date": first_brief_since.date().isoformat() if since else None,
                    "timezone": str(first_brief_since.tzinfo) if morning else None,
                    "previous_brief_task_id": baseline["task_id"] if previous_kind == "morning" else None,
                    "previous_attention_task_id": baseline["task_id"] if previous_kind == "attention" else None,
                }
            if morning or limit is not None or planning:
                from .guidance import active_goals
                goals = active_goals(db)
                if goals:
                    add_goal_completion_context(db, goals)
                    result["goals"] = goals
            return result

    def commitment_history(self, item_id):
        with self._connection() as db:
            rows = [_public(row) for row in db.execute(
                "SELECT * FROM commitment_revisions WHERE id=? ORDER BY revision", (item_id,))]
            _add_revision_context(db, [row for row in rows if row["status"] == "done"])
            return rows

    def save_commitment(self, fields, *, item_id=None, expected_revision=None):
        values = _fields(fields, item_id is None)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                return _public(_write(db, item_id, expected_revision, values, "user"))
            except CommitmentConflict as exc:
                from .storage import RevisionConflict
                raise RevisionConflict(str(exc)) from exc

    def stage_commitment(self, task_id, turn_id, fields, *, item_id=None, expected_revision=None,
                         source_file="", source_line=0, source_excerpt=""):
        values = _fields(fields, item_id is None)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._running_turn(db, task_id, turn_id)
            from .guidance import context
            if context(db, task_id, turn_id).get("commitments") != "maintain":
                raise ValueError("Commitments are read-only unless maintenance is selected.")
            current = _check_revision(db, item_id, expected_revision)
            title = current["title"] if current else values["title"]
            source, key = _source(self, db, task_id, turn_id, source_file, source_line, source_excerpt, title)
            if seen := _seen(db, item_id, key):
                return {"unchanged": _public(_current(db, seen["id"]))}
            if item_id and db.execute("SELECT 1 FROM staged_commitments WHERE turn_id=? AND item_id=? AND source_key!=?",
                                      (turn_id, item_id, key)).fetchone():
                raise ValueError("Combine this turn's changes to the same commitment in one edit.")
            db.execute("""INSERT INTO staged_commitments VALUES(?,?,?,?,?,?)
                        ON CONFLICT(turn_id,item_id,source_key) DO UPDATE SET fields=excluded.fields""",
                       (turn_id, item_id or 0, expected_revision, key, json.dumps(values), json.dumps(source)))
            return {"staged": True, "title": title, "id": item_id}

    def start_commitment_review(self, kind="attention"):
        if kind not in ("attention", "morning"):
            raise ValueError("Unknown commitment review kind.")
        request = (
            "What needs attention first today, even if unchanged? Lead with that and who owns it. "
            "Then summarize what changed and who I'm waiting on."
        ) if kind == "morning" else (
            "What needs my attention today? Explain the top priority and who owns it. Suggest a next step "
            "for me, identify what I am waiting on and summarize changes since my last review.")
        task_id = uuid.uuid4().hex
        with self._connection() as db:
            # Review answers can quote commitments even when there are no goals.
            turn = self._insert_task(db, task_id, request, personal_context="plan_all")
            db.execute("INSERT INTO commitment_reviews(task_id,initial_turn,kind) VALUES(?,?,?)", (task_id, turn, kind))
        return task_id

    def record_commitment_review_read(self, task_id, turn_id, cursor):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._running_turn(db, task_id, turn_id)
            if review_kind(db, task_id, turn_id):
                latest = db.execute("SELECT COALESCE(MAX(sequence),0) FROM commitment_revisions").fetchone()[0]
                if type(cursor) is not int or not 0 <= cursor <= latest:
                    raise ValueError("Unknown review cursor.")
                db.execute("UPDATE commitment_reviews SET read_turn=?, read_cursor=? WHERE task_id=?",
                           (turn_id, cursor, task_id))
