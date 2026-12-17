"""Read-only home view. Only the existing review workflow ranks commitments."""

from datetime import date, datetime
from hashlib import sha256
import re

from . import brief_changes, commitments, guidance
from .scheduling import PACIFIC


def _current_brief(db, brief, today):
    if not brief or datetime.fromisoformat(brief["created_at"]).astimezone(PACIFIC).date() != today:
        return False
    if db.execute("SELECT 1 FROM commitment_revisions WHERE sequence>? LIMIT 1",
                  (brief["completed_cursor"],)).fetchone():
        return False

    # A changed preference can reverse a recommendation without editing a single commitment.
    supplied = db.execute("""
        SELECT json_extract(item.value,'$.id'),json_extract(item.value,'$.revision')
        FROM run_steps s, json_each(s.payload,'$.items') item
        WHERE s.turn_id=? AND json_extract(s.payload,'$.type')='guidance_context'""", (brief["read_turn"],))
    current = guidance.context(db, brief["task_id"], brief["read_turn"])
    return set(map(tuple, supplied)) == {(item["id"], item["revision"]) for item in current["items"]}


def version(db, now):
    """Validate a cached Today without loading file contents or starting a review."""
    # Append-only revision counters also catch edits made in the same second.
    state = db.execute("""SELECT
        (SELECT MAX(sequence) FROM commitment_revisions),
        (SELECT MAX(rowid) FROM guidance_revisions),
        (SELECT MAX(rowid) FROM artifact_revisions),
        (SELECT MAX(id) FROM turns),
        (SELECT MAX(read_turn) FROM commitment_reviews WHERE completed_cursor IS NOT NULL),
        (SELECT next_run_at FROM weekly_schedules WHERE stopped_at IS NULL),
        (SELECT COUNT(*) FROM watches WHERE stopped_at IS NULL),
        (SELECT MAX(id) FROM watch_findings),
        (SELECT COUNT(*) FROM watch_findings WHERE acknowledged=1)""").fetchone()
    digest = sha256(str((now.astimezone(PACIFIC).date(), *state)).encode())
    # A question can be answered, stopped or resumed without a new assignment.
    for task_id, status in db.execute("SELECT id, status FROM tasks ORDER BY rowid"):
        digest.update(f"{task_id}:{status}\n".encode())
    return digest.hexdigest()


def _focus(db, opened):
    """Surface a deadline, leaving the choice between tied commitments to the review."""
    if not opened:
        return None, [], None
    deadline = min((item["due_date"] for item in opened if item["due_date"]), default="")
    day = date.fromisoformat(deadline) if deadline else None
    candidates = [item for item in opened if item["due_date"] == deadline]
    if len(candidates) > 1:
        return None, candidates, day

    item, = candidates
    return dict(item, previous_due_day=_previous_due(db, item)), [], day


def _previous_due(db, item):
    deadline = item["due_date"]
    if deadline and item["revision"] > 1:
        # Skip unrelated edits, but don't bridge a gap when the date was cleared.
        previous = db.execute("""SELECT due_date FROM commitment_revisions
            WHERE id=? AND revision<? AND due_date!=?
            ORDER BY revision DESC LIMIT 1""", (item["id"], item["revision"], deadline)).fetchone()
        if previous and previous["due_date"]:
            return date.fromisoformat(previous["due_date"])
    return None


def snapshot(db, tasks, now):
    local = now.astimezone(PACIFIC)
    today = local.date()
    greeting = "morning" if local.hour < 12 else "afternoon" if local.hour < 18 else "evening"

    # Repeated requests need distinct links. Keep historic recommendations
    # inside their assignments even after the current brief has expired.
    briefs = dict(db.execute("""SELECT task_id, ROW_NUMBER() OVER (ORDER BY initial_turn)
                                FROM commitment_reviews WHERE kind='morning'"""))
    first_files = dict(db.execute("SELECT task_id, name FROM uploads WHERE position=0"))

    # A stopped evidence watch leaves the question open for a manual answer.
    waiting_turns = {row[0]: row for row in db.execute("""
        SELECT t.task_id, t.id, w.id AS watch_id FROM tasks a
        JOIN turns t ON t.id=(SELECT MAX(id) FROM turns WHERE task_id=a.id)
        LEFT JOIN evidence_waits e ON e.waiting_turn_id=t.id
        LEFT JOIN watches w ON w.id=e.watch_id AND w.stopped_at IS NULL
        WHERE a.status='waiting' AND t.status='waiting'""")}
    for task in tasks:
        task["started"] = datetime.fromisoformat(task["created_at"]).astimezone(PACIFIC)
        task["brief_number"] = briefs.get(task["id"])
        task["first_file"] = first_files.get(task["id"])
        turn = waiting_turns.get(task["id"])
        task["watching"] = bool(turn and turn["watch_id"] is not None)
        task["waiting_turn_id"] = turn["id"] if turn else None
    questions = [task for task in tasks if task["status"] == "waiting" and not task["watching"]]
    active = [task for task in tasks if task["status"] in ("running", "queued") or task["watching"]]

    items, _ = commitments.current_items(db, where="AND status!='done'", order="sequence DESC")
    waiting = [item for item in items if item["status"] == "waiting"]
    opened = [item for item in items if item["status"] == "open"]
    focus_item, focus_choices, focus_day = _focus(db, [] if questions else opened)
    undated = [item for item in opened if not item["due_date"]
               and (not focus_item or item["id"] != focus_item["id"])][:2]
    # A waiting item or a new question must never displace open work due today.
    # Apply the three-row preview limit only to future dates.
    dated = sorted((item for item in opened if item["due_date"]
                    and (not focus_item or item["id"] != focus_item["id"])),
                   key=lambda item: item["due_date"])
    due_today = [item for item in dated if item["due_date"] == today.isoformat()]
    for item in due_today[:2]:
        item["previous_due_day"] = _previous_due(db, item)
    overdue = [item for item in dated if item["due_date"] < today.isoformat()]
    upcoming = [{"day": date.fromisoformat(item["due_date"]), "item": item}
                for item in dated if item["due_date"] > today.isoformat()][:3]
    waiting.sort(key=lambda item: (not item["due_date"], item["due_date"]))
    schedule = db.execute("SELECT next_run_at FROM weekly_schedules WHERE stopped_at IS NULL").fetchone()
    if schedule:
        at = datetime.fromtimestamp(schedule["next_run_at"], PACIFIC)
        upcoming.append({"day": at.date(), "at": at, "epoch": schedule["next_run_at"]})
    upcoming.sort(key=lambda entry: entry["day"])

    # Pin the exact published answer. A later follow-up can replace tasks.response.
    brief = db.execute("""
        SELECT r.task_id, r.read_turn, t.response, t.created_at, r.completed_cursor FROM commitment_reviews r
        JOIN turns t ON t.id=r.read_turn WHERE r.kind='morning' AND r.completed_cursor IS NOT NULL
        AND t.status='completed' ORDER BY r.completed_cursor DESC,r.read_turn DESC LIMIT 1""").fetchone()
    fresh = _current_brief(db, brief, today)
    highlights, change_count = brief_changes.attach(db, tasks, brief["task_id"] if fresh else None)

    # File names can repeat across assignments. Never load file bytes for the dashboard.
    files = db.execute("""
        SELECT a.task_id,a.name,a.revision,a.author FROM artifact_revisions a
        WHERE a.revision=(SELECT MAX(revision) FROM artifact_revisions
                          WHERE task_id=a.task_id AND name=a.name)
        ORDER BY a.rowid DESC LIMIT 4""").fetchall()
    has_commitments = db.execute("SELECT 1 FROM commitment_revisions LIMIT 1").fetchone() is not None
    goals = guidance.active_goals(db)
    commitments.add_goal_completion_context(db, goals)
    for goal in goals:
        goal["coverage"] = guidance.goal_coverage(goal)
        goal["label"] = _goal_label(goal["text"], goal["horizon"])
    return dict(day=today, greeting=greeting, has_commitments=has_commitments, goals=goals,
                brief_changes=highlights, brief_change_count=change_count,
                questions=questions, active=active, waiting=waiting, due_today=due_today, overdue=overdue,
                focus_item=focus_item, focus_choices=focus_choices, focus_day=focus_day,
                opened=opened, undated=undated, upcoming=upcoming, brief=brief, fresh=fresh, files=files)


def _goal_label(text, horizon):
    """Shorten a single explicit goal statement for the card only."""
    match = re.fullmatch(
        rf"(?:Remember (?:that )?)?my {horizon}[- ]term goal is to ([a-z][^.!?\n]*)\.?", text, re.I
    )
    if not match:
        return text
    action = match[1]
    return action[0].upper() + action[1:]
