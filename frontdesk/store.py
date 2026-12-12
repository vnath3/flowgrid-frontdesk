"""Conversation state (SQLite) plus an optional Google Sheets mirror for the owner.

SQLite is the source of truth for the bot (fast, local, survives restarts).
The Sheets mirror is what the owner looks at; it is fire-and-forget, so a slow
or broken sheet never blocks a customer reply.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx

from frontdesk.brain import Conversation

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  tenant_id TEXT NOT NULL, customer TEXT NOT NULL, lang TEXT NOT NULL,
  fields TEXT NOT NULL, history TEXT NOT NULL, handed_off INTEGER NOT NULL,
  last_inbound REAL, card_sent INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
  PRIMARY KEY (tenant_id, customer)
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT, customer TEXT,
  direction TEXT, body TEXT, meta TEXT, at REAL
);
CREATE TABLE IF NOT EXISTS pending (
  id TEXT PRIMARY KEY, tenant_id TEXT, customer TEXT, reply TEXT, lang TEXT,
  reply_to TEXT, status TEXT, created_at REAL, decided_at REAL,
  note TEXT NOT NULL DEFAULT '', owner_seen INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS opted_out (
  tenant_id TEXT, customer TEXT, at REAL,
  PRIMARY KEY (tenant_id, customer)
);
CREATE TABLE IF NOT EXISTS followups_sent (
  tenant_id TEXT, customer TEXT, key TEXT, at REAL,
  PRIMARY KEY (tenant_id, customer, key)
);
"""


@dataclass
class Pending:
    id: str
    tenant_id: str
    customer: str
    reply: str
    lang: str
    reply_to: str | None
    status: str          # waiting | sent | edited | rejected | failed
    note: str = ""       # what the owner sees above the draft (what the customer said, or "Follow-up")


class Store:
    def __init__(self, path: str | Path = os.environ.get("FRONTDESK_DB", "frontdesk.db")):
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for col, ddl in (("note", "TEXT NOT NULL DEFAULT ''"), ("owner_seen", "INTEGER NOT NULL DEFAULT 1")):
            try:   # databases created before these columns existed
                self.db.execute(f"ALTER TABLE pending ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError:
                pass

    # conversations
    def load(self, tenant_id: str, customer: str) -> tuple[Conversation, dict]:
        row = self.db.execute("SELECT * FROM conversations WHERE tenant_id=? AND customer=?",
                              (tenant_id, customer)).fetchone()
        if row is None:
            return Conversation(tenant_id, customer), {"card_sent": 0, "last_inbound": None}
        conv = Conversation(tenant_id, customer, lang=row["lang"], fields=json.loads(row["fields"]),
                            history=json.loads(row["history"]), handed_off=bool(row["handed_off"]))
        return conv, {"card_sent": row["card_sent"], "last_inbound": row["last_inbound"]}

    def save(self, conv: Conversation, card_sent: int | None = None, inbound: bool = False) -> None:
        now = time.time()
        with self._lock, self.db:
            self.db.execute(
                """INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(tenant_id, customer) DO UPDATE SET lang=excluded.lang, fields=excluded.fields,
                   history=excluded.history, handed_off=excluded.handed_off,
                   last_inbound=COALESCE(excluded.last_inbound, conversations.last_inbound),
                   card_sent=COALESCE(?, conversations.card_sent), updated_at=excluded.updated_at""",
                (conv.tenant_id, conv.customer, conv.lang, json.dumps(conv.fields, ensure_ascii=False),
                 json.dumps(conv.history, ensure_ascii=False), int(conv.handed_off),
                 now if inbound else None, card_sent or 0, now, card_sent),
            )

    def log(self, tenant_id: str, customer: str, direction: str, body: str, meta: dict | None = None) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT INTO messages (tenant_id, customer, direction, body, meta, at) VALUES (?,?,?,?,?,?)",
                            (tenant_id, customer, direction, body, json.dumps(meta or {}, ensure_ascii=False), time.time()))

    # shadow-mode queue
    def add_pending(self, tenant_id: str, customer: str, reply: str, lang: str, reply_to: str | None,
                    note: str = "") -> Pending:
        pid = uuid.uuid4().hex[:10]
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO pending (id, tenant_id, customer, reply, lang, reply_to, status, created_at, note)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (pid, tenant_id, customer, reply, lang, reply_to, "waiting", time.time(), note))
        return Pending(pid, tenant_id, customer, reply, lang, reply_to, "waiting", note)

    @staticmethod
    def _pending(r: sqlite3.Row) -> Pending:
        return Pending(r["id"], r["tenant_id"], r["customer"], r["reply"], r["lang"], r["reply_to"], r["status"],
                       r["note"])

    def get_pending(self, pid: str) -> Pending | None:
        r = self.db.execute("SELECT * FROM pending WHERE id=?", (pid,)).fetchone()
        return None if r is None else self._pending(r)

    def set_owner_seen(self, pid: str, seen: bool) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE pending SET owner_seen=? WHERE id=?", (int(seen), pid))

    def unseen_waiting(self, tenant_id: str, limit: int = 5) -> list[Pending]:
        """Drafts still waiting whose buttons never reached the owner (owner was outside the 24h window)."""
        rows = self.db.execute(
            "SELECT * FROM pending WHERE tenant_id=? AND status='waiting' AND owner_seen=0 ORDER BY created_at LIMIT ?",
            (tenant_id, limit)).fetchall()
        return [self._pending(r) for r in rows]

    def mark_failed(self, pid: str) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE pending SET status='failed' WHERE id=?", (pid,))

    def decide_pending(self, pid: str, status: str, reply: str | None = None) -> bool:
        """Atomically move waiting -> status. False if already decided (double tap)."""
        with self._lock, self.db:
            cur = self.db.execute(
                "UPDATE pending SET status=?, reply=COALESCE(?, reply), decided_at=? WHERE id=? AND status='waiting'",
                (status, reply, time.time(), pid))
            return cur.rowcount == 1

    def oldest_waiting(self, tenant_id: str) -> Pending | None:
        r = self.db.execute("SELECT * FROM pending WHERE tenant_id=? AND status='waiting' ORDER BY created_at LIMIT 1",
                            (tenant_id,)).fetchone()
        return self._pending(r) if r else None

    # follow-ups
    def followup_once(self, tenant_id: str, customer: str, key: str) -> bool:
        with self._lock, self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO followups_sent VALUES (?,?,?,?)",
                                  (tenant_id, customer, key, time.time()))
            return cur.rowcount == 1

    # privacy: delete, opt-out, retention
    CUSTOMER_TABLES = ("conversations", "messages", "pending", "followups_sent")

    def forget(self, tenant_id: str, customer: str) -> int:
        """Delete everything stored about one customer of one tenant. Returns rows deleted."""
        n = 0
        with self._lock, self.db:
            for table in self.CUSTOMER_TABLES:
                n += self.db.execute(f"DELETE FROM {table} WHERE tenant_id=? AND customer=?",
                                     (tenant_id, customer)).rowcount
        return n

    def opt_out(self, tenant_id: str, customer: str) -> None:
        """STOP: forget the customer, and remember only that this number asked not to be messaged."""
        self.forget(tenant_id, customer)
        with self._lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO opted_out VALUES (?,?,?)", (tenant_id, customer, time.time()))

    def opt_in(self, tenant_id: str, customer: str) -> bool:
        with self._lock, self.db:
            return self.db.execute("DELETE FROM opted_out WHERE tenant_id=? AND customer=?",
                                   (tenant_id, customer)).rowcount == 1

    def is_opted_out(self, tenant_id: str, customer: str) -> bool:
        return self.db.execute("SELECT 1 FROM opted_out WHERE tenant_id=? AND customer=?",
                               (tenant_id, customer)).fetchone() is not None

    def purge_older_than(self, days: float, now: float | None = None) -> dict[str, int]:
        """Retention: drop messages, decided drafts and idle conversations older than `days`."""
        cutoff = (time.time() if now is None else now) - days * 86400
        out = {}
        with self._lock, self.db:
            out["messages"] = self.db.execute("DELETE FROM messages WHERE at < ?", (cutoff,)).rowcount
            out["pending"] = self.db.execute(
                "DELETE FROM pending WHERE COALESCE(decided_at, created_at) < ?", (cutoff,)).rowcount
            idle = self.db.execute("SELECT tenant_id, customer FROM conversations WHERE updated_at < ?",
                                   (cutoff,)).fetchall()
            for r in idle:
                self.db.execute("DELETE FROM followups_sent WHERE tenant_id=? AND customer=?",
                                (r["tenant_id"], r["customer"]))
            out["conversations"] = self.db.execute(
                "DELETE FROM conversations WHERE updated_at < ?", (cutoff,)).rowcount
        return out

    def conversations(self, tenant_id: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM conversations WHERE tenant_id=?", (tenant_id,)).fetchall()


class SheetsMirror:
    """POSTs rows to a Google Apps Script web app (see apps-script/Code.gs)."""

    def __init__(self, url: str | None = None, token: str | None = None,
                 transport: httpx.BaseTransport | None = None):
        self.url = url if url is not None else os.environ.get("SHEETS_WEBAPP_URL", "")
        self.token = token if token is not None else os.environ.get("SHEETS_TOKEN", "")
        self._client = httpx.Client(timeout=8, transport=transport, follow_redirects=True)

    def push(self, tab: str, row: dict) -> bool:
        if not self.url:
            return False
        try:
            r = self._client.post(self.url, content=json.dumps({"token": self.token, "tab": tab, "row": row}, ensure_ascii=False),
                                  headers={"Content-Type": "text/plain"})
            return r.status_code < 400
        except httpx.HTTPError:
            return False
