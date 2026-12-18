import json
import re
import sqlite3
import unicodedata
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .methods import initialize_method_search, ranked_methods
from .delivery_requests import ARTIFACT_NAME
from . import commitments, guidance, memory_context, method_scripts, project_notes
from . import deliveries, evidence_changes, evidence_links, evidence_waits, repair_proposals
from . import office_documents, passages, pdf_documents, watch_history, watch_subjects, watches, today
from .scheduling import latest_occurrence, next_occurrence, parse_schedule_time, scheduled_request


MAX_ARTIFACT_BYTES = 1024 * 1024
MAX_FILES = 8
MAX_SCHEDULE_REQUEST_CHARS = 8_000
METHOD_FIELD_LIMITS = {"title": 120, "scope": 500, "procedure": 4000, "evidence": 1000}
INTERRUPTED = "The worker restarted before this assignment finished."
SCHEMA_VERSION = 2
STATUSES = "'queued','running','completed','failed','interrupted','stopped','superseded','waiting'"

TASKS_TABLE = f"""
CREATE TABLE IF NOT EXISTS {{table}} (
    id TEXT PRIMARY KEY,
    request TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ({STATUSES})),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    response TEXT,
    error TEXT
);
"""

TURNS_TABLE = f"""
CREATE TABLE IF NOT EXISTS {{table}} (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    request TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ({STATUSES})),
    kind TEXT NOT NULL CHECK (kind IN ('initial','follow-up','correction','continuation','answer')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    response TEXT,
    error TEXT
);
"""

SCHEDULE_OCCURRENCES_TABLE = """
CREATE TABLE IF NOT EXISTS schedule_occurrences (
    schedule_id INTEGER NOT NULL REFERENCES weekly_schedules(id),
    due_at INTEGER NOT NULL,
    task_id TEXT NOT NULL PRIMARY KEY REFERENCES tasks(id),
    manual INTEGER NOT NULL DEFAULT 0 CHECK (manual IN (0, 1)),
    prior_resolved INTEGER NOT NULL DEFAULT 0 CHECK (prior_resolved IN (0, 1))
)
"""

# Exactly one foreign key applies: a published revision, or the immutable upload
# in the original task. Both share the existing citation ID namespace.
PRIOR_ARTIFACTS_TABLE = """
CREATE TABLE IF NOT EXISTS prior_artifacts (
    reference_id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    source_task_id TEXT NOT NULL,
    name TEXT NOT NULL,
    revision INTEGER,
    upload_task_id TEXT GENERATED ALWAYS AS (CASE WHEN revision IS NULL THEN source_task_id END) VIRTUAL,
    FOREIGN KEY (source_task_id, name, revision) REFERENCES artifact_revisions(task_id, name, revision),
    FOREIGN KEY (upload_task_id, name) REFERENCES uploads(task_id, name),
    UNIQUE (task_id, source_task_id, name, revision),
    UNIQUE (task_id, upload_task_id, name)
)
"""

SCHEMA = TASKS_TABLE.format(table="tasks") + TURNS_TABLE.format(table="turns") + """
CREATE TABLE IF NOT EXISTS uploads (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    position INTEGER NOT NULL,
    name TEXT NOT NULL,
    content BLOB,
    turn_id INTEGER REFERENCES turns(id),
    PRIMARY KEY (task_id, position),
    UNIQUE (task_id, name)
);
CREATE TABLE IF NOT EXISTS office_upload_text (
    task_id TEXT NOT NULL, name TEXT NOT NULL, text TEXT NOT NULL,
    PRIMARY KEY(task_id,name), FOREIGN KEY(task_id,name) REFERENCES uploads(task_id,name)
);
CREATE TABLE IF NOT EXISTS pdf_upload_pages (
    task_id TEXT NOT NULL, name TEXT NOT NULL,
    number INTEGER NOT NULL CHECK(number > 0),
    start_line INTEGER NOT NULL CHECK(start_line > 0), end_line INTEGER NOT NULL CHECK(end_line >= start_line),
    text TEXT NOT NULL,
    PRIMARY KEY(task_id, name, number),
    FOREIGN KEY(task_id, name) REFERENCES uploads(task_id, name)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS turns_task ON turns(task_id, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    message TEXT NOT NULL,
    turn_id INTEGER REFERENCES turns(id)
);
CREATE TABLE IF NOT EXISTS run_steps (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    payload TEXT NOT NULL,
    turn_id INTEGER REFERENCES turns(id)
);
CREATE INDEX IF NOT EXISTS run_steps_task ON run_steps(task_id, id);
CREATE TABLE IF NOT EXISTS artifact_revisions (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    name TEXT NOT NULL,
    revision INTEGER NOT NULL,
    author TEXT NOT NULL CHECK (author IN ('agent', 'user')),
    content BLOB NOT NULL,
    original BLOB,
    turn_id INTEGER REFERENCES turns(id),
    PRIMARY KEY (task_id, name, revision)
);
CREATE TABLE IF NOT EXISTS turn_artifacts (
    turn_id INTEGER NOT NULL REFERENCES turns(id),
    name TEXT NOT NULL,
    revision INTEGER NOT NULL,
    PRIMARY KEY (turn_id, name)
);
CREATE TABLE IF NOT EXISTS staged_artifacts (
    turn_id INTEGER NOT NULL REFERENCES turns(id),
    name TEXT NOT NULL,
    content BLOB NOT NULL,
    original BLOB,
    PRIMARY KEY (turn_id, name)
);
CREATE TABLE IF NOT EXISTS staged_methods (
    turn_id INTEGER PRIMARY KEY REFERENCES turns(id),
    title TEXT NOT NULL,
    scope TEXT NOT NULL,
    procedure TEXT NOT NULL,
    evidence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saved_methods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_task_id TEXT NOT NULL REFERENCES tasks(id),
    title TEXT NOT NULL,
    scope TEXT NOT NULL,
    procedure TEXT NOT NULL,
    evidence TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS saved_python_methods (
    method_id INTEGER PRIMARY KEY REFERENCES saved_methods(id) ON DELETE CASCADE,
    script TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS saved_methods_recent ON saved_methods(updated_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS weekly_schedules (
    id INTEGER PRIMARY KEY,
    request TEXT NOT NULL,
    weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    local_time TEXT NOT NULL,
    next_run_at INTEGER NOT NULL,
    stopped_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_schedule ON weekly_schedules(1) WHERE stopped_at IS NULL;
""" + SCHEDULE_OCCURRENCES_TABLE + ";" + PRIOR_ARTIFACTS_TABLE + ";"


class RevisionConflict(RuntimeError):
    """A saved artifact changed after the caller read it."""


class InactiveTurn(RuntimeError):
    """The worker's turn is no longer the active running turn."""


class Store(guidance.GuidanceStore, commitments.CommitmentStore, project_notes.ProjectNoteStore,
            evidence_changes.EvidenceChangeStore, watches.WatchStore, repair_proposals.RepairProposalStore):
    def __init__(self, root: Path):
        self.root = Path(root)

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.root / "agent.sqlite3")) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                yield connection

    def _workspace(self, task_id: str) -> Path:
        return self.root / "runs" / task_id

    def initialize(self) -> None:
        (self.root / "runs").mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            # Rebuilding parent tables must leave the existing child table references intact.
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version < SCHEMA_VERSION:
                self._upgrade_turn_schema(connection)
            schema = SCHEMA + project_notes.SCHEMA + evidence_changes.SCHEMA + watches.SCHEMA + evidence_waits.SCHEMA + repair_proposals.SCHEMA
            schema += deliveries.SCHEMA + commitments.SCHEMA + guidance.SCHEMA
            for statement in schema.split(";"):
                if statement.strip():
                    connection.execute(statement)
            if version < SCHEMA_VERSION:
                columns = {column["name"] for column in connection.execute("PRAGMA table_info(uploads)")}
                if "content" not in columns:
                    connection.execute("ALTER TABLE uploads ADD COLUMN content BLOB")
                if "turn_id" not in columns:
                    connection.execute("ALTER TABLE uploads ADD COLUMN turn_id INTEGER REFERENCES turns(id)")
            columns = connection.execute("PRAGMA table_info(commitment_reviews)")
            if "kind" not in {column["name"] for column in columns}:
                connection.execute("""ALTER TABLE commitment_reviews ADD COLUMN kind TEXT NOT NULL
                                   DEFAULT 'attention' CHECK(kind IN ('attention','morning'))""")
            # Old conversational drafts have no approval. Never promote them on upgrade.
            if connection.execute("PRAGMA table_info(staged_guidance)").fetchone():
                connection.execute("DELETE FROM staged_guidance")
            for table in ("artifact_revisions", "staged_artifacts"):
                columns = connection.execute(f"PRAGMA table_info({table})")
                if "original" not in {column["name"] for column in columns}:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN original BLOB")
            columns = connection.execute("PRAGMA table_info(saved_methods)")
            if "revision" not in {column["name"] for column in columns}:
                connection.execute("ALTER TABLE saved_methods ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            for table in ("events", "run_steps"):
                columns = connection.execute(f"PRAGMA table_info({table})")
                if "turn_id" not in {column["name"] for column in columns}:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN turn_id INTEGER REFERENCES turns(id)")
            connection.execute("CREATE INDEX IF NOT EXISTS events_turn ON events(turn_id, id)")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(schedule_occurrences)")}
            if "manual" not in columns:
                connection.execute("ALTER TABLE schedule_occurrences RENAME TO schedule_occurrences_legacy")
                connection.execute(SCHEDULE_OCCURRENCES_TABLE)
                connection.execute(
                    """INSERT INTO schedule_occurrences (schedule_id, due_at, task_id)
                    SELECT schedule_id, due_at, task_id FROM schedule_occurrences_legacy"""
                )
                connection.execute("DROP TABLE schedule_occurrences_legacy")
            elif "prior_resolved" not in columns:
                connection.execute(
                    "ALTER TABLE schedule_occurrences ADD COLUMN prior_resolved INTEGER NOT NULL DEFAULT 0 "
                    "CHECK (prior_resolved IN (0, 1))"
                )
            if "prior_resolved" not in columns:
                # Preserve what already-started assignments actually saw on older deployments.
                connection.execute(
                    """UPDATE schedule_occurrences SET prior_resolved = 1
                    WHERE task_id NOT IN (SELECT task_id FROM turns WHERE kind = 'initial' AND status = 'queued')"""
                )
            connection.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS one_scheduled_occurrence
                ON schedule_occurrences (schedule_id, due_at) WHERE manual = 0"""
            )
            self._migrate_tasks(connection)
            prior_columns = connection.execute("PRAGMA table_info(prior_artifacts)")
            if any(col["name"] == "revision" and col["notnull"] for col in prior_columns):
                connection.execute("ALTER TABLE prior_artifacts RENAME TO prior_artifacts_legacy")
                connection.execute(PRIOR_ARTIFACTS_TABLE)
                connection.execute(
                    """INSERT INTO prior_artifacts (reference_id, task_id, source_task_id, name, revision)
                       SELECT reference_id, task_id, source_task_id, name, revision FROM prior_artifacts_legacy"""
                )
                connection.execute("DROP TABLE prior_artifacts_legacy")
            watch_history.initialize(connection)
            watch_subjects.initialize(connection)
            initialize_method_search(connection)
            memory_context.initialize(connection)
            evidence_links.initialize(connection, self._upload_bytes)
            self._initialize_saved_work_search(connection)
            passages.initialize(connection)
            passages.refresh(connection, self._upload_bytes)
            interrupted_deliveries = connection.execute("""SELECT t.id,t.task_id,t.request FROM turns t
                JOIN delivery_recoveries r ON r.turn_id=t.id WHERE t.status='running' AND r.restart_attempt=0""").fetchall()
            connection.execute(
                "UPDATE turns SET status = 'interrupted', error = ? WHERE status = 'running'",
                (INTERRUPTED,),
            )
            connection.execute(
                "UPDATE tasks SET status = 'interrupted', error = ? WHERE status = 'running'",
                (INTERRUPTED,),
            )
            connection.execute("""DELETE FROM evidence_changes WHERE published=0 AND turn_id IN
                               (SELECT id FROM turns WHERE status='interrupted')""")
            connection.execute("""DELETE FROM repair_proposals WHERE published=0 AND turn_id IN
                               (SELECT id FROM turns WHERE status='interrupted')""")
            for table in ("staged_artifacts", "staged_methods", "staged_project_notes",
                          "staged_watch_assessments", "staged_commitments", "guidance_proposals"):
                connection.execute(
                    f"DELETE FROM {table} WHERE turn_id IN (SELECT id FROM turns WHERE status = 'interrupted')"
                )
            for turn in interrupted_deliveries:
                retry = self._queue_turn(connection, turn["task_id"], turn["request"], "continuation")
                connection.execute("UPDATE delivery_recoveries SET restart_attempt=1 WHERE turn_id=?", (retry,))
            if version < SCHEMA_VERSION:
                if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RuntimeError("Assignment database migration found a broken reference.")
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _initialize_saved_work_search(self, connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(saved_work_search)")}
        if "kind" in columns:
            return
        connection.execute("DROP TRIGGER IF EXISTS index_published_artifact")
        connection.execute("DROP TRIGGER IF EXISTS index_original_upload")
        connection.execute("DROP TABLE IF EXISTS saved_work_search")
        connection.execute(
            """CREATE VIRTUAL TABLE saved_work_search USING fts5(
                source_task_id UNINDEXED, name, request, kind UNINDEXED, tokenize='unicode61 remove_diacritics 2')"""
        )
        # Backfill once, then index new files in the same transaction as submission
        # or publication. Contents and later edits never enter this metadata index.
        for table, kind, trigger, predicate in (
            ("artifact_revisions", "artifact", "index_published_artifact", "saved.revision = 1"),
            ("uploads", "upload", "index_original_upload", "1"),
        ):
            insert = f"""INSERT INTO saved_work_search (source_task_id, name, request, kind)
                SELECT saved.task_id, saved.name,
                    CASE WHEN turn.request IS NOT NULL AND turn.request != task.request
                         THEN task.request || char(10) || turn.request ELSE task.request END, '{kind}'
                FROM {table} AS saved JOIN tasks AS task ON task.id = saved.task_id
                LEFT JOIN turns AS turn ON turn.id = saved.turn_id WHERE {predicate}"""
            connection.execute(insert)
            when = "WHEN NEW.revision = 1" if kind == "artifact" else ""
            connection.execute(
                f"CREATE TRIGGER {trigger} AFTER INSERT ON {table} {when} BEGIN "
                + insert + " AND saved.task_id = NEW.task_id AND saved.name = NEW.name; END"
            )

    def _upgrade_turn_schema(self, connection: sqlite3.Connection) -> None:
        existing = {row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name IN ('tasks', 'turns')"
        )}
        if "tasks" in existing:
            connection.execute(TASKS_TABLE.format(table="tasks_upgrade"))
            connection.execute(
                """
                INSERT INTO tasks_upgrade (rowid, id, request, status, created_at, response, error)
                SELECT rowid, id, request, status, created_at, response, error FROM tasks
                """
            )
            connection.execute("DROP TABLE tasks")
            connection.execute("ALTER TABLE tasks_upgrade RENAME TO tasks")
        if "turns" in existing:
            columns = connection.execute("PRAGMA table_info(turns)")
            kind = "kind" if "kind" in {column["name"] for column in columns} else """
                CASE WHEN id = (
                    SELECT MIN(first.id) FROM turns AS first WHERE first.task_id = turns.task_id
                ) THEN 'initial' ELSE 'follow-up' END
            """
            connection.execute(TURNS_TABLE.format(table="turns_upgrade"))
            connection.execute(
                f"""
                INSERT INTO turns_upgrade (id, task_id, request, status, created_at, response, error, kind)
                SELECT id, task_id, request, status, created_at, response, error, {kind}
                FROM turns
                """
            )
            connection.execute("DROP TABLE turns")
            connection.execute("ALTER TABLE turns_upgrade RENAME TO turns")

    def _migrate_tasks(self, connection: sqlite3.Connection) -> None:
        legacy = connection.execute(
            """
            SELECT * FROM tasks WHERE NOT EXISTS (SELECT 1 FROM turns WHERE task_id = tasks.id)
            ORDER BY tasks.rowid
            """
        )
        for task in legacy:
            task_id = task["id"]
            turn_id = connection.execute(
                """
                INSERT INTO turns (task_id, request, status, created_at, response, error, kind)
                VALUES (?, ?, ?, ?, ?, ?, 'initial') RETURNING id
                """,
                (task_id, task["request"], task["status"], task["created_at"], task["response"], task["error"]),
            ).fetchone()["id"]
            for table in ("events", "run_steps"):
                connection.execute(f"UPDATE {table} SET turn_id = ? WHERE task_id = ?", (turn_id, task_id))
            outputs = self._workspace(task_id) / "outputs"
            if task["status"] == "completed" and outputs.is_dir():
                for path in outputs.iterdir():
                    if (path.suffix in (".md", ".csv") and ARTIFACT_NAME.fullmatch(path.name)
                            and path.is_file() and not path.is_symlink()):
                        connection.execute(
                            """
                            INSERT INTO artifact_revisions (task_id, name, revision, author, content, turn_id)
                            VALUES (?, ?, 1, 'agent', ?, ?)
                            """,
                            (task_id, path.name, path.read_bytes(), turn_id),
                        )

    def submit(
        self, request: str, uploads: dict[str, bytes], *, prior_revision: tuple[str, str, int | None] | None = None,
        personal_context: str | None = None,
    ) -> str:
        task_id = uuid.uuid4().hex
        sources = self._prepare_uploads(uploads)
        with self._connection() as connection:
            turn_id = self._insert_task(connection, task_id, request, personal_context)
            if prior_revision is not None:
                self._pin_saved_work(connection, task_id, *prior_revision)
            self._add_uploads(connection, task_id, turn_id, sources)
        return task_id

    def _insert_task(self, connection, task_id, request, personal_context=None):
        connection.execute(
            "INSERT INTO tasks (id, request, status) VALUES (?, ?, 'queued')",
            (task_id, request),
        )
        turn_id = connection.execute(
            "INSERT INTO turns (task_id, request, status, kind) VALUES (?, ?, 'queued', 'initial') RETURNING id",
            (task_id, request),
        ).fetchone()["id"]
        guidance.choose(connection, turn_id, personal_context)
        return turn_id

    def create_schedule(self, request: str, weekday: int, local_time: str, *, now: datetime) -> int:
        request = request.strip() if isinstance(request, str) else ""
        if not 0 < len(request) <= MAX_SCHEDULE_REQUEST_CHARS or "\x00" in request:
            raise ValueError(f"Enter a weekly request of up to {MAX_SCHEDULE_REQUEST_CHARS:,} characters.")
        if type(weekday) is not int or not 0 <= weekday <= 6:
            raise ValueError("Choose a day of the week.")
        at = parse_schedule_time(local_time)
        self._schedule_epoch(now)
        next_run_at = next_occurrence(weekday, at, now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = connection.execute("SELECT 1 FROM weekly_schedules WHERE stopped_at IS NULL").fetchone()
            if active is not None:
                raise ValueError("Stop the current weekly responsibility before starting another.")
            row = connection.execute(
                """
                INSERT INTO weekly_schedules (request, weekday, local_time, next_run_at)
                VALUES (?, ?, ?, ?) RETURNING id
                """,
                (request, weekday, at.isoformat(timespec="minutes"), next_run_at),
            ).fetchone()
            return row["id"]

    def get_schedule(self) -> dict | None:
        with self._connection() as connection:
            connection.execute("BEGIN")
            schedule = connection.execute(
                "SELECT * FROM weekly_schedules ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if schedule is None:
                return None
            latest_run = connection.execute(
                """
                SELECT occurrence.task_id, occurrence.due_at, occurrence.manual, task.status
                FROM schedule_occurrences AS occurrence
                JOIN tasks AS task ON task.id = occurrence.task_id
                WHERE occurrence.schedule_id = ?
                ORDER BY task.rowid DESC LIMIT 1
                """,
                (schedule["id"],),
            ).fetchone()
            brief_files = self._latest_brief_files(connection, schedule["id"])
            latest_brief = None
            if brief_files:
                latest_brief = {
                    "task_id": brief_files[0]["task_id"],
                    "due_at": brief_files[0]["due_at"],
                    "manual": brief_files[0]["manual"],
                    "names": [row["name"] for row in brief_files],
                }
            return {
                **dict(schedule),
                "guidance": guidance.for_schedule(connection, schedule["id"]),
                "latest_run": dict(latest_run) if latest_run else None,
                "latest_brief": latest_brief,
            }

    def _latest_brief_files(self, connection, schedule_id: int, *, before_task_id: str | None = None):
        # The first completed turn that published Markdown defines this occurrence's brief files.
        # Later user edits and follow-ups can revise those files without adding unrelated ones.
        return connection.execute(
            """
            WITH brief_turn AS (
                SELECT occurrence.task_id, occurrence.due_at, occurrence.manual, turn.id AS turn_id
                FROM schedule_occurrences AS occurrence
                JOIN tasks AS task ON task.id = occurrence.task_id
                JOIN turns AS turn ON turn.task_id = task.id AND turn.status = 'completed'
                JOIN artifact_revisions AS artifact ON artifact.turn_id = turn.id
                WHERE occurrence.schedule_id = ? AND artifact.name LIKE '%.md'
                    AND (? IS NULL OR task.rowid < (SELECT rowid FROM tasks WHERE id = ?))
                ORDER BY task.rowid DESC, turn.id ASC LIMIT 1
            )
            SELECT brief_turn.task_id, brief_turn.due_at, brief_turn.manual, artifact.name,
                (SELECT MAX(revision) FROM artifact_revisions
                 WHERE task_id = brief_turn.task_id AND name = artifact.name) AS revision
            FROM brief_turn JOIN artifact_revisions AS artifact USING (task_id, turn_id)
            WHERE artifact.name LIKE '%.md' ORDER BY artifact.name
            """,
            (schedule_id, before_task_id, before_task_id),
        ).fetchall()

    @staticmethod
    def _shareable_revision(db, task_id, name, revision, frame=None):
        # A manual edit inherits its document's provenance. Stop before the
        # first revision made with broader access, including legacy unknowns.
        private = db.execute("""
            SELECT r.revision, r.turn_id, c.choice FROM artifact_revisions r
            LEFT JOIN turn_context c ON c.turn_id=r.turn_id
            WHERE r.task_id=? AND r.name=? AND r.revision<=? AND r.author='agent'
              AND c.private IS NOT 0 ORDER BY r.revision""", (task_id, name, revision))
        for row in private:
            if not frame or not row["choice"] or not guidance.same_access(db, row["turn_id"], row["choice"], frame):
                return row["revision"] - 1
        return revision

    @classmethod
    def _shareable_file(cls, db, task_id, name, revision):
        if revision is not None:
            return cls._shareable_revision(db, task_id, name, revision) == revision
        # Keep the original reusable even if a later answer was private.
        row = db.execute("SELECT turn_id FROM uploads WHERE task_id=? AND name=?", (task_id, name)).fetchone()
        return row is not None and not guidance.restricted(db, task_id, row["turn_id"])

    def _pin_previous_brief(self, connection, task_id: str) -> None:
        # Freeze the selection (including no previous brief) as part of the first claim.
        occurrence = connection.execute(
            """UPDATE schedule_occurrences SET prior_resolved = 1
            WHERE task_id = ? AND prior_resolved = 0 RETURNING schedule_id""",
            (task_id,),
        ).fetchone()
        if occurrence:
            files = self._latest_brief_files(connection, occurrence["schedule_id"], before_task_id=task_id)
            for row in files:
                source, name = row["task_id"], row["name"]
                revision = self._shareable_revision(connection, source, name, row["revision"])
                if revision:
                    connection.execute("""INSERT INTO prior_artifacts (task_id, source_task_id, name, revision)
                                          VALUES (?, ?, ?, ?)""", (task_id, source, name, revision))

    def _prior_artifacts(self, connection, task_id: str, reference_id: int | None = None) -> list[dict]:
        query = """SELECT pin.reference_id, pin.source_task_id, pin.name, pin.revision,
                   CASE WHEN pin.revision IS NULL THEN 'upload' ELSE 'artifact' END AS kind,
                   COALESCE(saved.author, 'user') AS author
            FROM prior_artifacts AS pin LEFT JOIN artifact_revisions AS saved
                ON saved.task_id = pin.source_task_id AND saved.name = pin.name AND saved.revision = pin.revision
            WHERE pin.task_id = ?"""
        if reference_id is None:
            rows = connection.execute(query + " ORDER BY pin.reference_id", (task_id,))
        else:
            rows = connection.execute(query + " AND pin.reference_id = ?", (task_id, reference_id))
        references = [dict(row) for row in rows]
        for source in references:
            if source["kind"] == "upload":
                layout = self._pdf_layout(connection, source["source_task_id"], source["name"])
                if layout:
                    source["pdf_pages"] = layout
        return references

    def _model_prior_artifacts(self, db, task_id):
        # Leave old pins in the user history even when provenance is unknown.
        return [r for r in self._prior_artifacts(db, task_id)
                if self._shareable_file(db, r["source_task_id"], r["name"], r["revision"])]

    def prior_artifact(self, task_id: str, reference_id: int) -> dict | None:
        if type(reference_id) is not int or not 0 < reference_id <= 2**63 - 1:
            return None
        with self._connection() as connection:
            rows = self._prior_artifacts(connection, task_id, reference_id)
            return rows[0] if rows else None

    def search_saved_work(self, task_id: str, query: str, kind: str = "any", paraphrases=()) -> list[dict]:
        if kind not in ("any", "upload", "artifact"):
            raise ValueError("Choose upload, artifact, or any as the file kind.")
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError("Search with up to 200 characters of keywords or a filename.")
        if not isinstance(paraphrases, (list, tuple)) or len(paraphrases) > 3 or any(
            not isinstance(phrase, str) or not 1 <= len(phrase.strip()) <= 200 for phrase in paraphrases
        ):
            raise ValueError("Supply up to three short alternative search phrases.")
        terms = re.findall(r"[^\W_]+", unicodedata.normalize("NFC", query))
        if not terms:
            # Valid upload names may consist entirely of symbols, which FTS does not tokenize.
            with self._connection() as connection:
                rows = connection.execute(
                    """SELECT hit.source_task_id, hit.name, hit.kind, NULL AS revision,
                           substr(hit.request, 1, 240) AS request, task.created_at
                       FROM saved_work_search AS hit JOIN tasks AS task ON task.id = hit.source_task_id
                       WHERE hit.name = ? AND hit.source_task_id != ? AND hit.kind = 'upload'
                           AND ? IN ('any', 'upload')
                           AND NOT EXISTS (SELECT 1 FROM private_turns p WHERE p.task_id=hit.source_task_id)
                       ORDER BY task.created_at DESC, task.rowid DESC LIMIT 8""",
                    (query, task_id, kind),
                ).fetchall()
            if rows:
                return [dict(row) for row in rows]
            raise ValueError("Search with a keyword or exact filename.")
        # Treat punctuation and FTS operators as user input. Every term must match.
        match = passages.match_expression(terms)
        with self._connection() as connection:
            # Pending writes are indexed once, under a writer lock. Each search
            # sees metadata and passages from one consistent source snapshot.
            connection.execute("BEGIN")
            if connection.execute("SELECT 1 FROM passage_files WHERE dirty=1 LIMIT 1").fetchone():
                connection.rollback()
                connection.execute("BEGIN IMMEDIATE")
                passages.refresh(connection, self._upload_bytes)
            rows = connection.execute(
                """SELECT hit.source_task_id, hit.name, hit.kind,
                       CASE WHEN hit.kind = 'artifact' THEN (SELECT MAX(revision) FROM artifact_revisions
                        WHERE task_id = hit.source_task_id AND name = hit.name) END AS revision,
                       substr(snippet(saved_work_search, 2, '', '', ' … ', 28), 1, 240) AS request,
                       task.created_at
                   FROM saved_work_search AS hit JOIN tasks AS task ON task.id = hit.source_task_id
                   WHERE saved_work_search MATCH ? AND hit.source_task_id != ?
                         AND (? = 'any' OR hit.kind = ?)
                         AND NOT EXISTS (SELECT 1 FROM private_turns p WHERE p.task_id=hit.source_task_id)
                   ORDER BY (hit.name = ? COLLATE NOCASE) DESC, bm25(saved_work_search, 0, 4, 1),
                            task.created_at DESC, task.rowid DESC, hit.name, hit.kind LIMIT 8""",
                (match, task_id, kind, kind, query.strip()),
            )
            return list(passages.search(connection, task_id, kind, terms, rows, query, paraphrases))

    def search_pdf_pages(self, task_id, name, query, offset=0):
        if not isinstance(query, str) or len(query) > 200 or not (terms := passages.WORDS.findall(query)):
            raise ValueError("Search with up to 200 characters of keywords.")
        if type(offset) is not int or not 0 <= offset < 2**63:
            raise ValueError("Supply a nonnegative search offset.")
        with self._connection() as db:
            db.execute("BEGIN")
            source = db.execute("""SELECT id,dirty FROM passage_files f
                WHERE (task_id,name,kind)=(?,?,'upload') AND EXISTS (
                    SELECT 1 FROM pdf_upload_pages p WHERE p.task_id=f.task_id AND p.name=f.name)
                """, (task_id, name)).fetchone()
            if source is None:
                raise ValueError("Choose a current or pinned PDF upload.")
            if source["dirty"]:
                db.rollback()
                db.execute("BEGIN IMMEDIATE")
                passages.refresh(db, self._upload_bytes, file_id=source["id"])
            return passages.search_pdf(db, source["id"], terms, offset)

    def _pin_saved_work(self, connection, task_id: str, source_task_id: str, name: str, revision: int | None) -> dict:
        if not isinstance(source_task_id, str) or task_id == source_task_id or not isinstance(name, str):
            raise ValueError("Choose a file from another assignment.")
        if revision is None:
            source = "SELECT task_id, name, NULL FROM uploads WHERE task_id = ? AND name = ?"
            source_args = (source_task_id, name)
        elif type(revision) is int and 0 < revision <= 2**63 - 1 and ARTIFACT_NAME.fullmatch(name):
            source = "SELECT task_id, name, revision FROM artifact_revisions WHERE task_id = ? AND name = ? AND revision = ?"
            source_args = (source_task_id, name, revision)
        else:
            raise ValueError("Choose a published revision from another assignment.")
        if not self._shareable_file(connection, source_task_id, name, revision):
            raise ValueError("This source was created with private or unknown context. Attach a copy to share it.")
        connection.execute(
            f"""INSERT INTO prior_artifacts (task_id, source_task_id, name, revision)
                SELECT consumer.id, source.* FROM ({source}) AS source
                JOIN tasks AS consumer ON consumer.id = ? WHERE TRUE ON CONFLICT DO NOTHING""",
            (*source_args, task_id),
        )
        pin = connection.execute(
            """SELECT reference_id FROM prior_artifacts
               WHERE task_id = ? AND source_task_id = ? AND name = ? AND revision IS ?""",
            (task_id, source_task_id, name, revision),
        ).fetchone()
        if pin is None:
            raise ValueError("Choose a published revision from another assignment.")
        return self._prior_artifacts(connection, task_id, pin["reference_id"])[0]

    def pin_saved_work(self, task_id: str, source_task_id: str, name: str, revision: int | None) -> dict:
        with self._connection() as connection:
            return self._pin_saved_work(connection, task_id, source_task_id, name, revision)

    def read_workbench_input(self, task_id: str, turn_id: int, source: str, key) -> bytes | None:
        if source == "upload":
            return self.read_upload(task_id, key)
        if source == "saved":
            return self.read_run_artifact(task_id, turn_id, key, original=True)
        if source == "prior":
            return self.read_prior_artifact(task_id, key)
        return None

    def read_prior_artifact(self, task_id: str, reference_id: int) -> bytes | None:
        return self._read_prior(task_id, reference_id, original=True)

    def read_prior_text(self, task_id: str, reference_id: int) -> bytes | None:
        return self._read_prior(task_id, reference_id, original=False)

    def _read_prior(self, task_id, reference_id, *, original):
        pin = self.prior_artifact(task_id, reference_id)
        if pin is None:
            return None
        if pin["kind"] == "upload":
            reader = self.read_upload if original else self.read_upload_text
            return reader(pin["source_task_id"], pin["name"])
        saved = self.artifact_revision(pin["source_task_id"], pin["name"], pin["revision"], original=original)
        return saved["content"] if saved else None

    def stop_schedule(self, schedule_id: int, *, now: datetime) -> None:
        stopped_at = self._schedule_epoch(now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT stopped_at FROM weekly_schedules WHERE id = ?", (schedule_id,)).fetchone()
            if row is None:
                raise KeyError(schedule_id)
            if row["stopped_at"] is not None:
                raise ValueError("This weekly responsibility was already stopped.")
            connection.execute("UPDATE weekly_schedules SET stopped_at = ? WHERE id = ?", (stopped_at, schedule_id))

    def enqueue_due_schedule(self, *, now: datetime) -> str | None:
        now_epoch = self._schedule_epoch(now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            schedule = connection.execute(
                "SELECT * FROM weekly_schedules WHERE stopped_at IS NULL AND next_run_at <= ?",
                (now_epoch,),
            ).fetchone()
            if schedule is None:
                return None
            at = parse_schedule_time(schedule["local_time"])
            due_at = latest_occurrence(schedule["weekday"], at, now)
            next_run_at = next_occurrence(schedule["weekday"], at, now)
            task_id = self._enqueue_occurrence(connection, schedule, due_at, now, manual=False)
            connection.execute(
                "UPDATE weekly_schedules SET next_run_at = ? WHERE id = ?",
                (next_run_at, schedule["id"]),
            )
            return task_id

    def enqueue_schedule_now(self, schedule_id: int, *, now: datetime) -> str:
        due_at = self._schedule_epoch(now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            schedule = connection.execute("SELECT * FROM weekly_schedules WHERE id = ?", (schedule_id,)).fetchone()
            if schedule is None:
                raise KeyError(schedule_id)
            if schedule["stopped_at"] is not None:
                raise ValueError("This weekly responsibility was already stopped.")
            active = connection.execute(
                """
                SELECT task.id FROM schedule_occurrences AS occurrence
                JOIN tasks AS task ON task.id = occurrence.task_id
                WHERE occurrence.schedule_id = ? AND occurrence.manual = 1
                    AND task.status IN ('queued', 'running', 'waiting')
                ORDER BY task.rowid DESC LIMIT 1
                """,
                (schedule_id,),
            ).fetchone()
            if active is not None:
                return active["id"]
            return self._enqueue_occurrence(connection, schedule, due_at, now, manual=True)

    def _enqueue_occurrence(self, connection, schedule, due_at: int, now: datetime, *, manual: bool) -> str:
        task_id = uuid.uuid4().hex
        self._insert_task(connection, task_id, scheduled_request(schedule["request"], due_at, now, manual=manual))
        connection.execute(
            """INSERT INTO schedule_occurrences (schedule_id, due_at, task_id, manual)
            VALUES (?, ?, ?, ?)""",
            (schedule["id"], due_at, task_id, manual),
        )
        return task_id

    def _schedule_epoch(self, now: datetime) -> int:
        if now.utcoffset() is None:
            raise ValueError("Schedule time must include a time zone.")
        return int(now.timestamp())

    def _task_list(self, connection):
        manifest = deliveries.dashboard(connection)
        rows = connection.execute("SELECT * FROM tasks ORDER BY rowid DESC")
        return [{**dict(row), "deliveries": manifest.get(row["id"], [])} for row in rows]

    def list_tasks(self) -> list[dict]:
        with self._connection() as connection:
            connection.execute("BEGIN")
            return self._task_list(connection)

    def home_version(self, now: datetime) -> str:
        with self._connection() as db:
            db.execute("BEGIN")
            return today.version(db, now)

    def home(self, now: datetime) -> dict:
        with self._connection() as db:
            db.execute("BEGIN")
            tasks = self._task_list(db)
            view = today.snapshot(db, tasks, now)
            view["version"] = today.version(db, now)
        visible = ([view["focus_item"]] if view["focus_item"] else []) + view["undated"]
        sourced = [item for item in visible if item["author"] == "agent" and item["source_task_id"]]
        if sourced:
            self.add_commitment_review_context(sourced)
        return {"tasks": tasks, **view}

    def get_task(self, task_id: str) -> dict | None:
        with self._connection() as connection:
            connection.execute("BEGIN")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            task = dict(row)
            watch = connection.execute("SELECT watch_id FROM watch_checks WHERE task_id=?", (task_id,)).fetchone()
            task["watch_id"] = watch["watch_id"] if watch else None
            task["uploads"] = [upload["name"] for upload in self._uploads(connection, task_id)]
            task["turns"] = self._turns(connection, task_id)
            task["guidance_proposals"] = guidance.proposals(connection, task_id)
            task["guidance_changes"] = [dict(row) for row in connection.execute(
                "SELECT * FROM guidance_revisions WHERE source_task_id=? ORDER BY rowid", (task_id,))]
            by_turn = {turn["id"]: turn for turn in task["turns"]}
            for saved in connection.execute("""
                    SELECT turn_id,name,revision FROM artifact_revisions
                    WHERE task_id=? AND author='agent' AND turn_id IS NOT NULL
                    GROUP BY turn_id,name HAVING COUNT(*)=1""", (task_id,)):
                if saved["turn_id"] in by_turn:
                    turn = by_turn[saved["turn_id"]]
                    turn.setdefault("published_revisions", {})[saved["name"]] = saved["revision"]
            for step in connection.execute("""
                    SELECT turn_id,json_extract(payload,'$.items') FROM run_steps
                    WHERE task_id=? AND json_extract(payload,'$.type')='guidance_context' ORDER BY id
                    """, (task_id,)):
                by_turn[step["turn_id"]].setdefault("guidance_context", []).extend(json.loads(step[1]))
            latest = task["turns"][-1]
            task.update(guidance.controls(connection, latest["id"]))
            task["deliveries"] = deliveries.files(connection, latest["id"])
            task["evidence_wait"] = evidence_waits.for_turn(connection, latest["id"])
            task["can_retry_guidance"] = self._retry_guidance(connection, latest)
            task["can_retry_evidence_answer"] = evidence_waits.can_retry(connection, task_id, latest)
            task["events"] = [
                event["message"]
                for event in connection.execute(
                    "SELECT message FROM events WHERE turn_id = ? ORDER BY id", (task["turns"][-1]["id"],)
                )
            ]
            task["artifacts"] = [
                row["name"]
                for row in connection.execute(
                    "SELECT DISTINCT name FROM artifact_revisions WHERE task_id = ? ORDER BY name", (task_id,)
                )
            ]
            task["prior_artifacts"] = self._prior_artifacts(connection, task_id)
            evidence_links.add_csv_calculations(connection, task_id, by_turn, task["prior_artifacts"])
            task["can_follow_up"] = self._can_follow_up(connection, task_id, task["status"])
            return task

    def _turns(self, connection: sqlite3.Connection, task_id: str) -> list[dict]:
        turns = [
            dict(row)
            for row in connection.execute(
                """
                SELECT t.id,t.request,t.status,t.kind,t.created_at,t.response,t.error,e.watch_id AS evidence_watch_id
                FROM turns t LEFT JOIN evidence_waits e ON e.answer_turn_id=t.id WHERE t.task_id=? ORDER BY t.id
                """,
                (task_id,),
            )
        ]
        if turns:
            by_id = {turn["id"]: turn for turn in turns}
            for source in self._uploads(connection, task_id):
                # All uploads on pre-clarification volumes arrived with the initial turn.
                owner = turns[0] if source["turn_id"] is None else by_id[source["turn_id"]]
                owner.setdefault("attached_files", []).append(source["name"])
        return turns

    def _can_follow_up(self, connection: sqlite3.Connection, task_id: str, status: str) -> bool:
        if status in ("completed", "stopped"):
            return True
        return status == "failed" and connection.execute(
            "SELECT 1 FROM turns WHERE task_id = ? AND status = 'completed' LIMIT 1", (task_id,)
        ).fetchone() is not None

    def follow_up(self, task_id, request, uploads=None, *, personal_context=None, expected_turn_id=None) -> int:
        request = request.strip()
        if not request:
            raise ValueError("Enter a follow-up request.")
        sources = self._prepare_uploads(uploads)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            if not self._can_follow_up(connection, task_id, row["status"]):
                raise ValueError("This assignment is not ready for a follow-up.")
            if expected_turn_id is not None:
                self._expected_turn(connection, task_id, expected_turn_id)
            return self._queue_turn(connection, task_id, request, "follow-up", sources, choice=personal_context)

    def wait_for_input(self, task_id, question, *, turn_id, input_type="text") -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._wait(connection, task_id, turn_id, question)
            connection.execute("UPDATE turn_context SET question_kind=? WHERE turn_id=?", (input_type, turn_id))

    def _wait(self, connection, task_id, turn_id, question):
        question = question.strip()
        if not question:
            raise ValueError("Enter a question for the user.")
        active = self._running_turn(connection, task_id, turn_id)
        self._discard_drafts(connection, active)
        connection.execute("UPDATE turns SET status='waiting',response=? WHERE id=?", (question, active))
        connection.execute("UPDATE tasks SET status='waiting',response=? WHERE id=?", (question, task_id))

    def wait_for_evidence(self, task_id, question, *, turn_id, source_tool, condition, now):
        if not isinstance(source_tool, str) or not 1 <= len(source_tool) <= 64:
            raise ValueError("Choose a connected source tool.")
        if not all(isinstance(value, str) and 0 < len(value.strip()) <= 1000 and "\x00" not in value
                   for value in (condition, question)):
            raise ValueError("Describe the question and condition in up to 1,000 characters each.")
        epoch = self._schedule_epoch(now)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM watch_checks WHERE task_id=?", (task_id,)).fetchone():
                raise ValueError("A watch check cannot start another evidence wait.")
            self._wait(connection, task_id, turn_id, question)
            watch_id = connection.execute(
                """INSERT INTO watches(request,cadence,local_time,next_run_at)
                   VALUES(?,'daily','00:00',?) RETURNING id""", (condition.strip(), epoch)
            ).fetchone()["id"]
            connection.execute("INSERT INTO evidence_waits(watch_id,waiting_turn_id,source_tool) VALUES(?,?,?)",
                               (watch_id, turn_id, source_tool))
            return watch_id

    def answer(
        self, task_id: str, expected_turn_id: int, request: str, uploads: dict[str, bytes] | None = None,
        *, workbench_enabled=False, personal_context=None, quantity="", file_only=False,
    ) -> int:
        request = request.strip()
        sources = self._prepare_uploads(uploads)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            turn = self._expected_turn(connection, task_id, expected_turn_id)
            if turn["status"] != "waiting":
                raise ValueError("This assignment is no longer waiting for an answer.")
            controls = guidance.controls(connection, expected_turn_id)
            kind = "text"
            if quantity:
                if (not controls["quantity_request"] or not isinstance(quantity, str) or len(quantity) > 24
                        or not quantity.isascii() or not all(n.isdecimal() for n in quantity.split(".", 1))):
                    raise ValueError("Enter the requested numeric quantity.")
                if not request:
                    kind = "quantity"
                request = f"Quantity: {quantity}" + (f"\n{request}" if request else "")
            elif file_only and sources and not request:
                kind, request = "file", guidance.FILE_ANSWER
            elif controls["context_request"] and personal_context is not None and not request:
                kind, request = "selection", "Continue with the selected context."
            if not request:
                raise ValueError("Enter an answer.")
            if controls["context_request"] and personal_context in (None, "default", "without_goals", "none"):
                kind = "selection"
            evidence_waits.cancel(connection, turn["id"])
            answer = self._queue_turn(connection, task_id, request, "answer", sources,
                                      choice=personal_context, input_kind=kind)
            if deliveries.files(connection, turn["id"]) and not deliveries.is_recovery(connection, answer):
                uploaded = {entry["name"] for entry in self._uploads(connection, task_id)}
                deliveries.add_requested_outputs(connection, answer, request, uploaded, workbench_enabled)
            return answer

    def _queue_turn(
        self, connection: sqlite3.Connection, task_id: str, request: str,
        kind: str, sources=(), *, delivery_recovery=False, choice=None, input_kind="text",
    ) -> int:
        previous = self._latest_turn(connection, task_id)
        turn_id = connection.execute(
            "INSERT INTO turns (task_id, request, status, kind) VALUES (?, ?, 'queued', ?) RETURNING id",
            (task_id, request, kind),
        ).fetchone()["id"]
        self._add_uploads(connection, task_id, turn_id, sources)
        guidance.choose(connection, turn_id, choice, previous["id"],
                        input_kind="retry" if kind == "continuation" else input_kind)
        if kind in ("answer", "continuation"):
            deliveries.inherit(connection, previous["id"], turn_id, delivery_recovery)
        connection.execute(
            "UPDATE tasks SET status = 'queued', response = NULL, error = NULL WHERE id = ?", (task_id,)
        )
        return turn_id

    def _latest_turn(self, connection: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT id, status, request FROM turns WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
        ).fetchone()

    def _expected_turn(
        self, connection: sqlite3.Connection, task_id: str, expected_turn_id: int,
    ) -> sqlite3.Row:
        turn = self._latest_turn(connection, task_id)
        if turn is None:
            raise KeyError(task_id)
        if turn["id"] != expected_turn_id:
            raise ValueError("This page shows an older turn. Reload the assignment and try again.")
        return turn

    def stop_turn(self, task_id: str, expected_turn_id: int) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            turn = self._expected_turn(connection, task_id, expected_turn_id)
            if turn["status"] not in ("queued", "running", "waiting"):
                raise ValueError("Only a queued, running, or waiting turn can be stopped.")
            evidence_waits.cancel(connection, turn["id"])
            connection.execute("UPDATE turns SET status = 'stopped' WHERE id = ?", (turn["id"],))
            connection.execute("UPDATE tasks SET status = 'stopped', response = NULL WHERE id = ?", (task_id,))
            self._discard_drafts(connection, turn["id"])

    def correct_turn(self, task_id, expected_turn_id, request, personal_context=None) -> int:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            turn = self._expected_turn(connection, task_id, expected_turn_id)
            if turn["status"] != "running":
                raise ValueError("Only a running turn can be corrected.")
            request = request.strip()
            if not request:
                raise ValueError("Enter a correction.")
            connection.execute("UPDATE turns SET status = 'superseded' WHERE id = ?", (turn["id"],))
            self._discard_drafts(connection, turn["id"])
            return self._queue_turn(connection, task_id, request, "correction", choice=personal_context)

    @staticmethod
    def _retry_guidance(db, turn):
        return turn["status"] == "failed" and db.execute("""
            SELECT 1 FROM run_steps WHERE turn_id=? AND json_extract(payload,'$.type')='guidance_conflict'
            """, (turn["id"],)).fetchone() is not None

    def continue_turn(self, task_id: str, expected_turn_id: int) -> int:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            turn = self._expected_turn(connection, task_id, expected_turn_id)
            if (turn["status"] != "interrupted" and not self._retry_guidance(connection, turn)
                    and not evidence_waits.can_retry(connection, task_id, turn)):
                raise ValueError("Only an interrupted turn or failed evidence answer can be continued.")
            return self._queue_turn(connection, task_id, turn["request"], "continuation")

    def claim(self) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                UPDATE tasks SET status = 'running'
                WHERE id = (
                    SELECT tasks.id FROM tasks JOIN turns ON turns.task_id = tasks.id
                    WHERE tasks.status = 'queued' AND turns.status = 'queued'
                    ORDER BY turns.id LIMIT 1
                ) AND NOT EXISTS (SELECT 1 FROM tasks WHERE status = 'running')
                RETURNING id
                """
            ).fetchone()
            if row is None:
                return None
            task_id = row["id"]
            self._pin_previous_brief(connection, task_id)
            turn_id = connection.execute(
                "UPDATE turns SET status = 'running' WHERE task_id = ? AND status = 'queued' RETURNING id",
                (task_id,),
            ).fetchone()["id"]
            connection.execute(
                """
                INSERT INTO turn_artifacts (turn_id, name, revision)
                SELECT ?, name, MAX(revision) FROM artifact_revisions WHERE task_id = ? GROUP BY name
                """,
                (turn_id, task_id),
            )
            return task_id

    def get_run(self, task_id: str) -> dict | None:
        with self._connection() as connection:
            # Pin eligibility and the input together. A preference can change
            # after claim(), including while a recovery was interrupted.
            connection.execute("BEGIN IMMEDIATE")
            turns = self._turns(connection, task_id)
            if not turns or turns[-1]["status"] != "running":
                return None
            active = turns[-1]
            if deliveries.recheck_inherited(connection, task_id, active["id"]):
                self._wait(connection, task_id, active["id"], "Personal context changed. Which files should I finish?")
                return None
            frame = guidance.context(connection, task_id, active["id"])
            if frame.get("private"):
                connection.execute("UPDATE turn_context SET private=1 WHERE turn_id=?", (active["id"],))
            provenance = {r["turn_id"]: r for r in connection.execute("""
                SELECT c.* FROM turn_context c JOIN turns t ON t.id=c.turn_id WHERE t.task_id=?""", (task_id,))}
            prior_private = False
            messages = []
            request_start = 0
            source_turn = turns[0]
            for previous, following in zip(turns, turns[1:]):
                # A continuation retries the same request with its original attachments.
                if previous["kind"] != "continuation":
                    source_turn = previous
                if previous["kind"] in ("initial", "follow-up"):
                    request_start = len(messages)
                if previous["status"] == "stopped":
                    # Drop this request and its corrections from model context. The
                    # complete sequence stays visible in the assignment history.
                    del messages[request_start:]
                    continue
                if following["kind"] == "continuation":
                    continue
                # The browser keeps the complete transcript. Rebuild model history
                # from inputs with known provenance, never an opaque previous response.
                source = provenance.get(previous["id"])
                broader = not source or source["private"] and not guidance.same_access(
                    connection, previous["id"], source["choice"], frame)
                if broader:
                    prior_private = True
                    # Freshly typed task instructions precede the first release.
                    # Later private free text may itself quote a result. Only a
                    # trusted quantity or the original permitted task can cross.
                    if source and (source["input_kind"] == "quantity"
                                   or previous["kind"] == "initial" and source["choice"] in ("default", "without_goals")
                                   or previous["status"] == "waiting" and source["choice"] == frame.get("choice")
                                   and following["id"] == active["id"]):
                        messages.append({"role": "user", "content": previous["request"]})
                    continue
                content = previous["request"]
                if source_turn.get("evidence_watch_id"):
                    source = evidence_waits.answer_context(connection, source_turn["id"])
                    content = json.dumps({"request": content, "evidence_answer": source})
                if source_turn["kind"] != "initial" and source_turn.get("attached_files"):
                    content = json.dumps({"request": content, "attached_files": source_turn["attached_files"]})
                messages.append({"role": "user", "content": content})
                if previous["status"] in ("completed", "waiting") and previous["response"]:
                    messages.append({"role": "assistant", "content": previous["response"]})
            artifacts = connection.execute(
                """
                SELECT pins.name, pins.revision, saved.author FROM turn_artifacts AS pins
                JOIN artifact_revisions AS saved ON saved.task_id = ? AND saved.name = pins.name
                    AND saved.revision = pins.revision
                WHERE pins.turn_id = ? ORDER BY pins.name
                """,
                (task_id, active["id"]),
            )
            # An artifact can quote a prior answer. Keep its source pinned in
            # history, but never offer a revision derived from broader access.
            visible = {}
            for row in artifacts:
                if self._shareable_revision(connection, task_id, row["name"], row["revision"], frame) == row["revision"]:
                    visible[row["name"]] = {"revision": row["revision"], "author": row["author"]}
            if active["kind"] != "continuation":
                source_turn = active
            request_turn_id = next(t["id"] for t in reversed(turns) if t["kind"] in ("initial", "follow-up"))
            evidence_answer = None
            for turn in reversed(turns):
                if turn["id"] < request_turn_id:
                    break
                if turn.get("evidence_watch_id"):
                    evidence_answer = evidence_waits.answer_context(connection, turn["id"])
                    if turn["id"] != source_turn["id"]:
                        evidence_answer["historical"] = True
                    break
            review_kind = commitments.review_kind(connection, task_id, active["id"])
            return {
                "turn_id": active["id"],
                "request": active["request"],
                "kind": active["kind"],
                "attached_files": source_turn.get("attached_files", []),
                "prior_messages": messages,
                "guidance": frame,
                "narrowed": prior_private or frame.get("choice") in ("none", "research"),
                "commitment_review": review_kind is not None,
                "morning_brief": review_kind == "morning",
                "watch": watches.context(self, connection, task_id),
                "evidence_answer": evidence_answer,
                "delivery_recovery": deliveries.recovery_context(connection, active["id"]),
                "answer_deliveries": deliveries.answer_context(connection, active["id"]),
                "watch_finding": watches.reassessment_context(connection, request_turn_id),
                "prior_artifacts": self._model_prior_artifacts(connection, task_id),
                "artifacts": visible,
            }

    def _uploads(self, connection: sqlite3.Connection, task_id: str) -> list[sqlite3.Row]:
        return connection.execute(
            "SELECT name, position, turn_id FROM uploads WHERE task_id = ? ORDER BY position", (task_id,)
        ).fetchall()

    @staticmethod
    def _prepare_uploads(uploads):
        # Parsing can take seconds. Finish before claiming the SQLite writer lock.
        if len(uploads or {}) > MAX_FILES:
            raise ValueError(f"An assignment can have up to {MAX_FILES} uploaded files.")
        sources = []
        for name, data in (uploads or {}).items():
            document = None
            if pdf_documents.is_pdf(data) or name.lower().endswith(".pdf"):
                document = pdf_documents.extract_pdf(data)
            elif ext := office_documents.kind(name):
                document = office_documents.extract(data, ext)
            sources.append((name, data, document))
        return sources

    def _add_uploads(self, connection: sqlite3.Connection, task_id: str, turn_id: int, sources) -> None:
        if not sources:
            return
        existing = self._uploads(connection, task_id)
        names = {name for name, _, _ in sources}
        if any(row["name"] in names for row in existing):
            raise ValueError("An upload already uses that filename. Choose a new filename.")
        if len(existing) + len(sources) > MAX_FILES:
            raise ValueError(f"An assignment can have up to {MAX_FILES} uploaded files.")
        start = existing[-1]["position"] + 1 if existing else 0
        for position, (name, data, document) in enumerate(sources, start):
            connection.execute("INSERT INTO uploads(task_id, position, name, content, turn_id) VALUES (?,?,?,?,?)",
                               (task_id, position, name, data, turn_id))
            if isinstance(document, str):
                connection.execute("INSERT INTO office_upload_text VALUES(?,?,?)", (task_id,name,document))
            elif document is not None:
                connection.executemany(
                    "INSERT INTO pdf_upload_pages(task_id,name,number,start_line,end_line,text) VALUES(?,?,?,?,?,?)",
                    ((task_id, name, page.number, page.start_line, page.end_line, page.text) for page in document.pages),
                )

    @staticmethod
    def _pdf_layout(connection, task_id, name):
        rows = connection.execute("""SELECT number,start_line,end_line,text != '' AS has_text
            FROM pdf_upload_pages WHERE task_id=? AND name=? ORDER BY number""", (task_id, name))
        return [{**dict(row), "has_text": bool(row["has_text"])} for row in rows]

    def pdf_layouts(self, task_id):
        with self._connection() as db:
            names = db.execute("SELECT DISTINCT name FROM pdf_upload_pages WHERE task_id=?", (task_id,))
            return {name: self._pdf_layout(db, task_id, name) for (name,) in names}

    @staticmethod
    def _projected_text(connection, task_id, name):
        rows = connection.execute("SELECT text FROM pdf_upload_pages WHERE task_id=? AND name=? ORDER BY number",
                                  (task_id, name)).fetchall()
        if rows:
            return "\n".join(row["text"] for row in rows) + "\n"
        office = connection.execute("SELECT text FROM office_upload_text WHERE task_id=? AND name=?", (task_id,name)).fetchone()
        return office[0] if office else None

    def read_pdf_view(self, task_id, name, page, overview_line_limit):
        """Load line ranges for navigation and only the text shown in the current view."""
        with self._connection() as db:
            layout = self._pdf_layout(db, task_id, name)
            if not layout or (page is None and layout[-1]["end_line"] > overview_line_limit):
                return layout, {}
            sql = "SELECT number,text FROM pdf_upload_pages WHERE task_id=? AND name=?"
            args = [task_id, name]
            if page is not None:
                sql += " AND number=?"
                args.append(page)
            return layout, {number: text.split("\n") for number, text in db.execute(sql, args)}

    def read_upload_projection(self, task_id, name):
        """Access the immutable extracted text and its original physical page boundaries."""
        with self._connection() as db:
            layout = self._pdf_layout(db, task_id, name)
            if layout:
                return self._projected_text(db, task_id, name), layout
        return None

    def read_upload_text(self, task_id, name):
        with self._connection() as db:
            text = self._projected_text(db, task_id, name)
        return text.encode("utf-8") if text is not None else self.read_upload(task_id, name)

    def _upload_bytes(self, task_id: str, entry: sqlite3.Row) -> bytes:
        if entry["content"] is not None:
            return entry["content"]
        # Version 1 stored source bytes on disk under their immutable position.
        return (self._workspace(task_id) / "inputs" / str(entry["position"])).read_bytes()

    def read_uploads(self, task_id: str) -> dict[str, str]:
        with self._connection() as connection:
            result = {}
            for entry in self._uploads(connection, task_id):
                name = entry["name"]
                text = self._projected_text(connection, task_id, name)
                if text is None:
                    original = connection.execute("SELECT position,content FROM uploads WHERE task_id=? AND name=?",
                                                  (task_id, name)).fetchone()
                    text = self._upload_bytes(task_id, original).decode("utf-8")
                result[name] = text
            return result

    def read_upload(self, task_id: str, name: str) -> bytes | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT position, content FROM uploads WHERE task_id = ? AND name = ?", (task_id, name)
            ).fetchone()
        if row is None:
            return None
        try:
            return self._upload_bytes(task_id, row)
        except FileNotFoundError:
            return None

    def _running_turn(self, connection: sqlite3.Connection, task_id: str, turn_id: int | None) -> int:
        row = self._latest_turn(connection, task_id)
        if row is None or row["status"] != "running" or (turn_id is not None and row["id"] != turn_id):
            raise InactiveTurn("This assignment turn is no longer running.")
        return row["id"]

    def require_running(self, task_id: str, turn_id: int) -> None:
        with self._connection() as connection:
            self._running_turn(connection, task_id, turn_id)

    def _artifact_bytes(self, name: str, content: str) -> bytes:
        if not ARTIFACT_NAME.fullmatch(name) or not name.endswith((".csv", ".md")):
            raise ValueError("Use a simple filename ending in .csv or .md.")
        data = content.encode("utf-8")
        if len(data) > MAX_ARTIFACT_BYTES:
            raise ValueError("An artifact cannot exceed 1 MiB.")
        return data

    def expect_files(self, task_id: str, names: list[str], *, turn_id: int) -> dict:
        if not isinstance(names, list) or not names or any(
            not isinstance(name, str) or not ARTIFACT_NAME.fullmatch(name) for name in names
        ):
            raise ValueError("Declare one or more output filenames ending in .md, .csv or .xlsx.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = self._running_turn(connection, task_id, turn_id)
            if deliveries.is_recovery(connection, active):
                raise ValueError("Finish the outstanding files already declared for this assignment.")
            if connection.execute("SELECT 1 FROM watch_checks WHERE task_id=?", (task_id,)).fetchone():
                raise ValueError("A watch check cannot declare file deliverables.")
            inherited = deliveries.answer_context(connection, active)
            if inherited and not set(names).issubset(inherited["outstanding"] + inherited["saved"]):
                raise ValueError(f"Use the filenames already declared for this answer: {inherited['outstanding']}.")
            connection.executemany("INSERT OR IGNORE INTO delivery_files(turn_id,name) VALUES(?,?)",
                                   ((active, name) for name in names))
            return {"expected_files": [entry["name"] for entry in deliveries.files(connection, active)]}

    def stage(self, task_id: str, name: str, content: str, *, turn_id: int | None = None) -> None:
        self._stage_artifact(task_id, turn_id, name, self._artifact_bytes(name, content))

    def stage_workbench_output(self, task_id: str, name: str, raw: bytes, *, turn_id: int) -> None:
        """Validate a file before atomically staging its bytes and any frozen cell text."""
        if not isinstance(name, str) or not ARTIFACT_NAME.fullmatch(name):
            raise ValueError("Use a simple filename ending in .md, .csv or .xlsx.")
        if not isinstance(raw, bytes) or len(raw) > MAX_ARTIFACT_BYTES:
            raise ValueError("An artifact must contain at most 1 MiB of file data.")
        if name.endswith(".xlsx"):
            projection = office_documents.extract(raw, ".xlsx", generated=True).encode("utf-8")
            self._stage_artifact(task_id, turn_id, name, projection, original=raw)
        else:
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError("Markdown and CSV output must contain UTF-8 text.") from None
            if "\x00" in content:
                raise ValueError("Markdown and CSV output cannot contain null bytes.")
            self._stage_artifact(task_id, turn_id, name, raw)

    def _stage_artifact(self, task_id, turn_id, name, data, *, original=None):
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = self._running_turn(connection, task_id, turn_id)
            deliveries.validate_writes(connection, active, [name])
            # Hidden names never count as new files, even when guessed by a tool.
            pin = connection.execute("SELECT revision FROM turn_artifacts WHERE turn_id=? AND name=?",
                                     (active, name)).fetchone()
            if pin:
                frame = guidance.context(connection, task_id, active)
                if self._shareable_revision(connection, task_id, name, pin[0], frame) != pin[0]:
                    raise ValueError("Choose a different output name for this context.")
            connection.execute(
                """
                INSERT INTO staged_artifacts (turn_id, name, content, original) VALUES (?, ?, ?, ?)
                ON CONFLICT(turn_id, name) DO UPDATE SET content = excluded.content, original = excluded.original
                """,
                (active, name, data, original),
            )

    def stage_method(
        self, task_id: str, title: str, scope: str, procedure: str, evidence: str, *, turn_id: int,
    ) -> None:
        values = self._method_values(title, scope, procedure, evidence)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = self._running_turn(connection, task_id, turn_id)
            connection.execute(
                """
                INSERT INTO staged_methods (turn_id, title, scope, procedure, evidence) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(turn_id) DO UPDATE SET title = excluded.title, scope = excluded.scope,
                    procedure = excluded.procedure, evidence = excluded.evidence
                """,
                (active, *values),
            )

    def _discard_drafts(self, connection: sqlite3.Connection, turn_id: int, *, keep_proposal=False) -> None:
        connection.execute("DELETE FROM staged_artifacts WHERE turn_id = ?", (turn_id,))
        connection.execute("DELETE FROM staged_commitments WHERE turn_id=?", (turn_id,))
        if not keep_proposal:
            connection.execute("DELETE FROM guidance_proposals WHERE turn_id=? AND state='staged'", (turn_id,))
        connection.execute("DELETE FROM staged_methods WHERE turn_id = ?", (turn_id,))
        connection.execute("DELETE FROM staged_watch_assessments WHERE turn_id = ?", (turn_id,))
        connection.execute("DELETE FROM staged_project_notes WHERE turn_id = ?", (turn_id,))
        connection.execute("DELETE FROM evidence_changes WHERE turn_id=? AND published=0", (turn_id,))
        connection.execute("DELETE FROM repair_proposals WHERE turn_id=? AND published=0", (turn_id,))

    def progress(self, task_id: str, message: str, *, turn_id: int | None = None) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = self._running_turn(connection, task_id, turn_id)
            connection.execute(
                "INSERT INTO events (task_id, message, turn_id) VALUES (?, ?, ?)", (task_id, message, active)
            )

    def record_step(self, task_id: str, step: dict, *, turn_id: int | None = None) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = self._running_turn(connection, task_id, turn_id)
            if step.get("type") == "guidance_context":
                frame = guidance.context(connection, task_id, active)
                if step.get("release"):
                    try:
                        guidance.check_release(frame, step)
                    except guidance.GuidanceConflict as exc:
                        raise RevisionConflict(str(exc)) from exc
                if frame.get("private"):
                    connection.execute("UPDATE turn_context SET private=1 WHERE turn_id=?", (active,))
            cursor = connection.execute(
                "INSERT INTO run_steps (task_id, payload, turn_id) VALUES (?, ?, ?)",
                (task_id, json.dumps(step), active),
            )
            evidence_links.record_read(connection, task_id, active, step, cursor.lastrowid)

    def evidence_uses(self, source_task_id: str, name: str, revision: int | None, offset: int = 0, *,
                      for_model=False) -> dict:
        with self._connection() as connection:
            pending = revision is None and connection.execute("""SELECT 1 FROM pending_upload_citations
                WHERE source_task_id=? AND source_name=? LIMIT 1""", (source_task_id, name)).fetchone()
            if pending:
                connection.execute("BEGIN IMMEDIATE")
                evidence_links.resolve_pending(connection, self._upload_bytes, source_task_id, name)
            else:
                connection.execute("BEGIN")
            result = evidence_links.uses(connection, source_task_id, name, revision, offset)
        changes = self.evidence_changes(source_task_id, name, revision, offset, for_model=for_model)
        result["evidence_changes"] = changes["changes"]
        result["next_offset"] = result["next_offset"] or changes["next_offset"]
        return result

    def find_evidence_uses(self, task_id: str, source: int | dict, offset: int = 0) -> dict:
        if type(source) is int:
            pin = self.prior_artifact(task_id, source)
            if pin is None:
                raise ValueError("Choose an earlier file pinned to this assignment.")
            target = pin["source_task_id"], pin["name"], pin["revision"]
        elif isinstance(source, dict) and source.keys() == {"upload"} and isinstance(source["upload"], str):
            target = task_id, source["upload"], None
        elif (isinstance(source, dict) and source.keys() == {"artifact", "revision"}
              and isinstance(source["artifact"], str) and type(source["revision"]) is int
              and 0 < source["revision"] < 2**63):
            target = task_id, source["artifact"], source["revision"]
        else:
            raise ValueError("Choose an original upload, an exact saved revision, or a pinned file.")
        result = self.evidence_uses(*target, offset, for_model=True)
        # A returned evidence path is also a handle for reopening the file or claim.
        with self._connection() as db:
            def visible(row):
                if "note_id" in row:
                    return not db.execute("SELECT 1 FROM private_notes WHERE note_id=?", (row["note_id"],)).fetchone()
                row["same_assignment"] = row["source_task_id"] == task_id
                return self._shareable_file(db, row["source_task_id"], row["name"], row["revision"])

            for key in ("citing_revisions", "indirect_review_candidates", "note_claims"):
                result[key] = [r for r in result[key] if visible(r) and ("via" not in r or visible(r["via"]))]
            result["related_assignments"] = [r for r in result["related_assignments"]
                                             if not guidance.restricted(db, r["task_id"])]
        return result

    def source_evidence(self, task_id: str, source_ref: str) -> dict | None:
        if not re.fullmatch(r"[a-f0-9]{32}", source_ref):
            return None
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT json_extract(payload, '$.output') FROM run_steps
                WHERE task_id = ? AND json_extract(payload, '$.source_ref') = ?
                    AND json_extract(payload, '$.type') = 'function_call_output'
                """,
                (task_id, source_ref),
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def run_history(self, task_id: str) -> dict | None:
        with self._connection() as connection:
            connection.execute("BEGIN")
            task = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task is None:
                return None
            turns = self._turns(connection, task_id)
            by_id = {turn["id"]: turn for turn in turns}
            for turn in turns:
                turn["steps"] = []
            steps = []
            for row in connection.execute(
                "SELECT turn_id, payload FROM run_steps WHERE task_id = ? ORDER BY id", (task_id,)
            ):
                step = json.loads(row["payload"])
                by_id[row["turn_id"]]["steps"].append(step)
                steps.append(step)
            return {
                **dict(task),
                "deliveries": deliveries.files(connection, turns[-1]["id"]),
                "uploads": [entry["name"] for entry in self._uploads(connection, task_id)],
                "steps": steps,
                "turns": turns,
                "prior_artifacts": self._prior_artifacts(connection, task_id),
            }

    def edit_guidance(self, *, item_id, expected_revision, text, retire=False, horizon=None,
                      commitment_ids=None, scope=None):
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if scope != ("personal" if item_id is None else None):
                    raise ValueError("Choose personal scope for a new entry. Edits keep the existing scope.")
                return guidance.write(connection, item_id, expected_revision, text, retire, scope=scope,
                                      horizon=horizon, commitment_ids=commitment_ids)
            except guidance.GuidanceConflict as exc:
                raise RevisionConflict(str(exc)) from exc

    def complete(self, task_id: str, response: str, *, turn_id: int | None = None,
                 guidance_snapshot: dict | None = None) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = self._running_turn(connection, task_id, turn_id)
            try:
                watch_outcome = watches.publish(self, connection, task_id, active)
            except watches.WatchError as exc:
                raise RevisionConflict(str(exc)) from exc
            # Partial observations can explain an outage, but cannot justify
            # publishing staged decisions or procedures based on incomplete evidence.
            if watch_outcome == "unavailable":
                self._discard_drafts(connection, active)
            # A contingent action gets no implicit publication or delivery retry.
            # Drop the drafts now. After Save the user can continue with fresh inputs.
            held = connection.execute("""SELECT 1 FROM guidance_proposals WHERE turn_id=?
                                       AND state='staged' AND json_extract(payload, '$.requires_save')""",
                                      (active,)).fetchone()
            if held:
                self._discard_drafts(connection, active, keep_proposal=True)
            drafts = connection.execute(
                """
                SELECT draft.name, draft.content, draft.original, COALESCE(pins.revision, 0) AS expected,
                      (SELECT COALESCE(MAX(revision), 0) FROM artifact_revisions
                         WHERE task_id = ? AND name = draft.name) AS current
                FROM staged_artifacts AS draft
                LEFT JOIN turn_artifacts AS pins ON pins.turn_id = draft.turn_id AND pins.name = draft.name
                WHERE draft.turn_id = ? ORDER BY draft.name
                """,
                (task_id, active),
            ).fetchall()
            try:
                deliveries.validate_writes(connection, active, (draft["name"] for draft in drafts))
            except ValueError as exc:
                raise RevisionConflict(str(exc)) from exc
            for draft in drafts:
                if draft["expected"] != draft["current"]:
                    raise RevisionConflict(
                        f'{draft["name"]} was edited while this turn was running. Open the saved revision and retry.'
                    )
            connection.executemany(
                """
                INSERT INTO artifact_revisions (task_id, name, revision, author, content, original, turn_id)
                VALUES (?, ?, ?, 'agent', ?, ?, ?)
                """,
                ((task_id, draft["name"], draft["current"] + 1, draft["content"], draft["original"], active)
                 for draft in drafts),
            )
            connection.execute(
                """
                INSERT INTO saved_methods (source_task_id, title, scope, procedure, evidence, updated_at)
                SELECT ?, title, scope, procedure, evidence, ? FROM staged_methods WHERE turn_id = ?
                """,
                (task_id, self._method_timestamp(), active),
            )
            try:
                guidance.publish(connection, task_id, active, guidance_snapshot)
                commitments.publish(connection, active)
                project_notes.publish_notes(connection, task_id, active)
                connection.execute("UPDATE evidence_changes SET published=1 WHERE turn_id=?", (active,))
            except (project_notes.NoteConflict, commitments.CommitmentConflict, guidance.GuidanceConflict) as exc:
                raise RevisionConflict(str(exc)) from exc
            for draft in drafts:
                evidence_links.index_report(
                    connection, self._upload_bytes, task_id, draft["name"], draft["current"] + 1, draft["content"]
                )
            connection.execute("UPDATE repair_proposals SET published=1 WHERE turn_id=?", (active,))
            self._discard_drafts(connection, active)
            connection.execute(
                "UPDATE turns SET status = 'completed', response = ? WHERE id = ?", (response, active)
            )
            outstanding = deliveries.record_publication(connection, task_id, active)
            if outstanding and not held:
                if deliveries.is_recovery(connection, active) and not drafts:
                    reason = "The recovery produced no outstanding files. Still needed: " + ", ".join(outstanding)
                    connection.execute("UPDATE turns SET status='interrupted',error=? WHERE id=?", (reason, active))
                    connection.execute("UPDATE tasks SET status='interrupted',error=?,response=? WHERE id=?",
                                       (reason, response, task_id))
                else:
                    request = self._latest_turn(connection, task_id)["request"]
                    self._queue_turn(connection, task_id, request, "continuation", delivery_recovery=True)
                return
            connection.execute("UPDATE commitment_reviews SET completed_cursor=read_cursor WHERE task_id=? AND read_turn=?",
                               (task_id, active))
            connection.execute(
                "UPDATE tasks SET status = 'completed', response = ? WHERE id = ?", (response, task_id)
            )

    def fail(self, task_id: str, message: str, *, turn_id: int | None = None,
             guidance_conflict: bool = False) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                active = self._running_turn(connection, task_id, turn_id)
            except InactiveTurn:
                return
            self._discard_drafts(connection, active)
            if guidance_conflict:
                connection.execute("INSERT INTO run_steps(task_id,turn_id,payload) VALUES(?,?,?)",
                                   (task_id, active, json.dumps({"type": "guidance_conflict"})))
            # Recovery errors keep the outstanding manifest available to Continue.
            status = "interrupted" if deliveries.is_recovery(connection, active) else "failed"
            connection.execute("UPDATE turns SET status=?, error=? WHERE id=?", (status, message, active))
            connection.execute("UPDATE tasks SET status=?, error=? WHERE id=?", (status, message, task_id))

    def artifact_revision(
        self, task_id: str, name: str, revision: int | None = None, *, original: bool = False,
    ) -> dict | None:
        """Load frozen text for readers, or exact original bytes for downloads."""
        if not ARTIFACT_NAME.fullmatch(name):
            return None
        content = "COALESCE(original, content)" if original else "content"
        query = f"SELECT revision, author, {content} AS content FROM artifact_revisions WHERE task_id = ? AND name = ?"
        with self._connection() as connection:
            if revision is None:
                row = connection.execute(query + " ORDER BY revision DESC LIMIT 1", (task_id, name)).fetchone()
            else:
                row = connection.execute(query + " AND revision = ?", (task_id, name, revision)).fetchone()
            return dict(row) if row else None

    def artifact_revisions(self, task_id: str, name: str) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT revision, author FROM artifact_revisions
                WHERE task_id = ? AND name = ? ORDER BY revision
                """,
                (task_id, name),
            )
            return [dict(row) for row in rows]

    def read_run_artifact(self, task_id: str, turn_id: int, name: str, *, original: bool = False) -> bytes | None:
        content = "COALESCE(saved.original, saved.content)" if original else "saved.content"
        with self._connection() as connection:
            row = connection.execute(
                f"""
                SELECT {content} AS content FROM turn_artifacts AS pins
                JOIN turns ON turns.id = pins.turn_id
                JOIN artifact_revisions AS saved ON saved.task_id = turns.task_id AND saved.name = pins.name
                    AND saved.revision = pins.revision
                WHERE turns.task_id = ? AND pins.turn_id = ? AND pins.name = ?
                """,
                (task_id, turn_id, name),
            ).fetchone()
            return row["content"] if row else None

    def save_markdown(self, task_id: str, name: str, content: str, expected_revision: int) -> int:
        if not name.endswith(".md"):
            raise ValueError("Only Markdown artifacts can be edited.")
        data = self._artifact_bytes(name, content)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT MAX(revision) FROM artifact_revisions WHERE task_id = ? AND name = ?",
                (task_id, name),
            ).fetchone()[0]
            if current is None:
                raise KeyError(name)
            if current != expected_revision:
                raise RevisionConflict("The artifact changed while you were editing it. Reopen its current revision.")
            revision = current + 1
            connection.execute(
                """
                INSERT INTO artifact_revisions (task_id, name, revision, author, content)
                VALUES (?, ?, ?, 'user', ?)
                """,
                (task_id, name, revision, data),
            )
            evidence_links.index_report(connection, self._upload_bytes, task_id, name, revision, data)
            return revision

    def read_artifact(self, task_id: str, name: str) -> bytes | None:
        artifact = self.artifact_revision(task_id, name, original=True)
        return artifact["content"] if artifact else None

    def _method_values(self, title: str, scope: str, procedure: str, evidence: str) -> tuple[str, ...]:
        fields = []
        for name, value in (("title", title), ("scope", scope), ("procedure", procedure), ("evidence", evidence)):
            text = value.strip() if isinstance(value, str) else ""
            limit = METHOD_FIELD_LIMITS[name]
            if not text or len(text) > limit or "\x00" in text:
                raise ValueError(f"Enter valid {name} text of up to {limit:,} characters.")
            fields.append(text)
        return tuple(fields)

    def _method_timestamp(self) -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")

    def python_method_candidates(self, source_task_id: str) -> list[dict]:
        with self._connection() as connection:
            connection.execute("BEGIN")
            return method_scripts.candidates(connection, self, source_task_id)

    def save_method(
        self, source_task_id: str, title: str, scope: str, procedure: str, evidence: str, *,
        python_step_id: int | None = None,
    ) -> int:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            source = connection.execute("SELECT status FROM tasks WHERE id = ?", (source_task_id,)).fetchone()
            if source is None:
                raise KeyError(source_task_id)
            if source["status"] != "completed":
                raise ValueError("Save a method from a completed assignment.")
            values = self._method_values(title, scope, procedure, evidence)
            method_id = connection.execute(
                """
                INSERT INTO saved_methods (source_task_id, title, scope, procedure, evidence, updated_at)
                VALUES (?, ?, ?, ?, ?, ?) RETURNING id
                """,
                (source_task_id, *values, self._method_timestamp()),
            ).fetchone()["id"]
            if python_step_id is not None:
                scripts = (method_scripts.candidates(connection, self, source_task_id, step_id=python_step_id)
                           if type(python_step_id) is int else [])
                if not scripts:
                    raise ValueError("Choose a Python call that produced a published file in this assignment.")
                connection.execute("INSERT INTO saved_python_methods(method_id,script) VALUES(?,?)",
                                   (method_id, json.dumps(scripts[0])))
            return method_id

    def list_methods(self, *, limit: int | None = None) -> list[dict]:
        if limit is not None and (type(limit) is not int or not 0 <= limit < 2**63):
            raise ValueError("A saved method limit must be a nonnegative integer.")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM saved_methods ORDER BY updated_at DESC, id DESC LIMIT ?",
                (limit if limit is not None else -1,),
            )
            return [dict(row) for row in rows]

    def relevant_project_memory(self, request: str, context: list[str]) -> dict:
        with self._connection() as connection:
            return memory_context.select(connection, request, context, self.changes_for_note_claims)

    def relevant_methods(self, request: str, context: list[str]) -> list[dict]:
        with self._connection() as connection:
            matches = ranked_methods(connection, request)
            if context:
                current_ids = {method["id"] for method in matches}
                matches.extend(method for method in ranked_methods(connection, " ".join(context))
                               if method["id"] not in current_ids)
            return matches

    def get_method(self, method_id: int) -> dict | None:
        with self._connection() as connection:
            row = connection.execute("""
                SELECT m.*, p.script FROM saved_methods m
                LEFT JOIN saved_python_methods p ON p.method_id=m.id WHERE m.id=?
            """, (method_id,)).fetchone()
            if row is None:
                return None
            method = dict(row)
            script = method.pop("script")
            if script is not None:
                method["python"] = json.loads(script)
            return method

    def _require_method_revision(self, connection, method_id: int, expected_revision: int) -> None:
        row = connection.execute("SELECT revision FROM saved_methods WHERE id = ?", (method_id,)).fetchone()
        if row is None:
            raise KeyError(method_id)
        if row["revision"] != expected_revision:
            raise RevisionConflict("This method has changed.")

    def update_method(
        self, method_id: int, title: str, scope: str, procedure: str, evidence: str, *, expected_revision: int,
    ) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_method_revision(connection, method_id, expected_revision)
            values = self._method_values(title, scope, procedure, evidence)
            connection.execute(
                """
                UPDATE saved_methods SET title = ?, scope = ?, procedure = ?, evidence = ?, updated_at = ?,
                    revision = revision + 1
                WHERE id = ?
                """,
                (*values, self._method_timestamp(), method_id),
            )

    def remove_method(self, method_id: int, *, expected_revision: int) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_method_revision(connection, method_id, expected_revision)
            connection.execute("DELETE FROM saved_methods WHERE id = ?", (method_id,))
