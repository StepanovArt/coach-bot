"""SQLite: отметки рутины, фрагменты вечернего голосового, итоги дня, журнал LLM."""
import datetime
import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS marks (
    day TEXT NOT NULL,
    routine_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('done', 'skipped')),
    source TEXT NOT NULL,             -- button | voice
    at TEXT NOT NULL,
    PRIMARY KEY (day, routine_id)
);
CREATE TABLE IF NOT EXISTS fragments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,               -- voice | text
    text TEXT NOT NULL                -- расшифровка без мусора или текст как есть
);
CREATE TABLE IF NOT EXISTS summaries (
    day TEXT PRIMARY KEY,
    updated_at TEXT NOT NULL,
    data TEXT NOT NULL,               -- JSON итога
    status TEXT NOT NULL,             -- draft | confirmed
    corrections TEXT NOT NULL DEFAULT '[]',
    miro_item_id TEXT
);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    model TEXT NOT NULL,
    purpose TEXT NOT NULL,            -- transcribe | summarize
    prompt_version TEXT NOT NULL,
    input TEXT NOT NULL,
    output TEXT,
    latency_ms INTEGER,
    ok INTEGER NOT NULL,
    error TEXT
);
"""


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # --- рутина ---
    def mark(self, day: datetime.date, routine_id: str, status: str, source: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO marks VALUES (?, ?, ?, ?, ?) ON CONFLICT(day, routine_id) "
                "DO UPDATE SET status = excluded.status, source = excluded.source, at = excluded.at",
                (day.isoformat(), routine_id, status, source, _now()),
            )

    def unmark(self, day: datetime.date, routine_id: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM marks WHERE day = ? AND routine_id = ?", (day.isoformat(), routine_id))

    def marks_for(self, day: datetime.date) -> dict[str, str]:
        rows = self.conn.execute("SELECT routine_id, status FROM marks WHERE day = ?", (day.isoformat(),))
        return {r["routine_id"]: r["status"] for r in rows}

    def first_day(self) -> datetime.date | None:
        """День первой отметки — раньше бота не было, такие дни в статистику не идут."""
        row = self.conn.execute("SELECT MIN(day) FROM marks").fetchone()
        return datetime.date.fromisoformat(row[0]) if row and row[0] else None

    def done_count(self, routine_id: str, start: datetime.date, end: datetime.date) -> int:
        """Сколько раз сделано в [start, end] — для недельных целей."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM marks WHERE routine_id = ? AND status = 'done' AND day BETWEEN ? AND ?",
            (routine_id, start.isoformat(), end.isoformat()),
        ).fetchone()
        return row[0]

    # --- вечернее голосовое ---
    def add_fragment(self, day: datetime.date, kind: str, text: str) -> int:
        with self.conn:
            self.conn.execute(
                "INSERT INTO fragments (day, created_at, kind, text) VALUES (?, ?, ?, ?)",
                (day.isoformat(), _now(), kind, text),
            )
        return self.conn.execute("SELECT COUNT(*) FROM fragments WHERE day = ?", (day.isoformat(),)).fetchone()[0]

    def fragments(self, day: datetime.date) -> list[str]:
        rows = self.conn.execute("SELECT text FROM fragments WHERE day = ? ORDER BY id", (day.isoformat(),))
        return [r["text"] for r in rows]

    # --- итог дня ---
    def save_summary(self, day: datetime.date, data: dict, status: str, correction: str | None = None) -> None:
        old = self.summary(day)
        corrections = old["corrections"] if old else []
        if correction:
            corrections.append(correction)
        with self.conn:
            self.conn.execute(
                "INSERT INTO summaries (day, updated_at, data, status, corrections, miro_item_id) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET updated_at = excluded.updated_at, "
                "data = excluded.data, status = excluded.status, corrections = excluded.corrections",
                (day.isoformat(), _now(), json.dumps(data, ensure_ascii=False), status,
                 json.dumps(corrections, ensure_ascii=False), old["miro_item_id"] if old else None),
            )

    def set_summary_status(self, day: datetime.date, status: str, miro_item_id: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE summaries SET status = ?, miro_item_id = COALESCE(?, miro_item_id), updated_at = ? "
                "WHERE day = ?",
                (status, miro_item_id, _now(), day.isoformat()),
            )

    def summary(self, day: datetime.date) -> dict | None:
        row = self.conn.execute("SELECT * FROM summaries WHERE day = ?", (day.isoformat(),)).fetchone()
        if not row:
            return None
        return {"data": json.loads(row["data"]), "status": row["status"],
                "corrections": json.loads(row["corrections"]), "miro_item_id": row["miro_item_id"]}

    # --- журнал LLM: для улучшения промптов ---
    def log_llm(self, model: str, purpose: str, version: str, input_: str, output: str | None,
                latency_ms: int, ok: bool, error: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO llm_calls (created_at, model, purpose, prompt_version, input, output, latency_ms, ok, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_now(), model, purpose, version, input_, output, latency_ms, int(ok), error),
            )
