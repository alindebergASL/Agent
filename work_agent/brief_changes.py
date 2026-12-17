"""Read the exact change windows saved with published morning briefings."""

from datetime import date
from itertools import groupby
from operator import itemgetter


def _day(value):
    day = date.fromisoformat(value)
    return f"{day:%b} {day.day}, {day.year}"


def _highlight(row):
    previous = row["old_status"]
    status = row["status"]
    manual = status == "done" and status != previous and row["author"] == "user"
    if manual:
        summary = "Marked done · Unconfirmed"
    elif status == "done" and status != previous:
        summary = "Done · Source linked"
    elif status == "waiting" and status != previous:
        summary = f"Waiting on {row['owner']}" if row["owner"] else "Now waiting"
    elif previous is None:
        summary = "Added"
    elif status != previous:
        summary = "Reopened" if previous == "done" else "Now open"
    elif row["due_date"] != row["old_due"]:
        old, due = row["old_due"], row["due_date"]
        if old and due:
            summary = f"Deadline moved from {_day(old)} to {_day(due)}"
        elif due:
            summary = f"Deadline set for {_day(due)}"
        else:
            summary = f"Deadline cleared · Previously due {_day(old)}"
    elif row["owner"] != row["old_owner"]:
        summary = f"Assigned to {row['owner']}" if row["owner"] else "Owner cleared"
    else:
        summary = "Title changed" if row["title"] != row["old_title"] else "Source updated"
    return dict(id=row["id"], revision=row["revision"], title=row["title"], summary=summary, unconfirmed=manual)


def _changes(rows):
    # Walk backwards from the final state. If someone edited the owner or
    # title after closure, pin the actual status revision from this window.
    # Never reach across a reopen or bring back an already reviewed closure.
    latest = {}
    for row in rows:
        if row["id"] is None:
            continue
        last = latest.setdefault(row["id"], row)
        if last["status"] == last["old_status"] == row["status"] == "done" and row["old_status"] != "done":
            latest[row["id"]] = row
    ordered = sorted(latest.values(), key=itemgetter("sequence"), reverse=True)
    changes = [_highlight(row) for row in ordered]
    return sorted(changes, key=itemgetter("unconfirmed"), reverse=True)


def attach(db, tasks, current_id):
    # A first brief can advance the cursor over old work it did not report.
    # A preceding attention review can also consume edits. Only use revisions
    # actually returned in the saved pages, never regenerate a window at read time.
    # Drive the query from reviewed tasks so SQLite uses run_steps_task and
    # skips unrelated tool payloads, which can include very large file reads.
    rows = db.execute("""
        WITH pages AS (
            SELECT r.task_id, r.completed_cursor, s.payload->>'$.output' AS page
            FROM commitment_reviews r CROSS JOIN run_steps s
            ON s.task_id=r.task_id AND s.turn_id=r.read_turn
            WHERE r.kind='morning' AND r.completed_cursor IS NOT NULL
                AND s.payload->>'$.type'='function_call_output'
        )
        SELECT p.task_id, p.page->>'$.remaining_changes' AS remaining,
            c.sequence,c.id,c.revision,c.title,c.status,c.author,c.due_date,c.owner,
            old.status AS old_status,old.due_date AS old_due,old.owner AS old_owner,old.title AS old_title
        FROM pages p LEFT JOIN json_each(p.page, '$.changes') change
        LEFT JOIN commitment_revisions c ON c.sequence=CASE WHEN change.type='object'
                THEN change.value->>'$.sequence' END AND c.sequence<=p.completed_cursor
        LEFT JOIN commitment_revisions old ON old.id=c.id AND old.revision=c.revision-1
        WHERE json_valid(p.page) AND p.page->>'$.cursor'=p.completed_cursor
            AND json_type(p.page,'$.changes')='array'
            AND (change.key IS NULL OR c.id IS NOT NULL)
        ORDER BY p.task_id,c.sequence DESC""")
    summaries = {}
    current = []
    for task_id, window in groupby(rows, itemgetter("task_id")):
        records = list(window)
        changes = _changes(records)
        if task_id == current_id:
            current = changes
        if changes:
            first = changes[0]
            summary = f"{first['title']} · {first['summary']}"
            if records[0]["remaining"]:
                summary += " · Partial review"
            summaries[task_id] = summary
        else:
            summaries[task_id] = "No commitment changes"
    for task in tasks:
        task["brief_summary"] = summaries.get(task["id"])
    return current[:3], len(current) if current_id in summaries else None
