import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

DB_PATH = Path.home() / ".corecoder" / "history.sqlite3"


class EpisodicMemory:
    def __init__(self, path=DB_PATH, session_id=None):
        self.path = path
        self.id = session_id or uuid4().hex
        self.version = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDONLY, 0o600))
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL,
                    saved_at TEXT NOT NULL, state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    session_id TEXT NOT NULL, seq INTEGER NOT NULL,
                    kind TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (session_id, seq)
                );
            """)

    def load(self):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT version, state FROM sessions WHERE id = ?", (self.id,)).fetchone()
        if row is None:
            return None
        self.version, state = row
        return json.loads(state)

    def append(self, state, kind, payload):
        version = self.version + 1
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute("""
                INSERT INTO sessions VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), ?)
                ON CONFLICT(id) DO UPDATE SET version = excluded.version,
                    saved_at = excluded.saved_at, state = excluded.state
                WHERE sessions.version = excluded.version - 1
            """, (self.id, version, json.dumps(state)))
            if changed.rowcount != 1:
                raise RuntimeError(f"Session {self.id} advanced in another process. Resume it again.")
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (self.id, version, kind, json.dumps(payload)))
        self.version = version

    def list_sessions(self):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT id, saved_at, state FROM sessions ORDER BY saved_at DESC, rowid DESC LIMIT 20")
            return [{"id": sid, "model": state["model"], "saved_at": saved, "preview": state.get("goal", "")[:80]}
                    for sid, saved, record in rows for state in [json.loads(record)]]

    def reset(self):
        self.id, self.version = uuid4().hex, 0
