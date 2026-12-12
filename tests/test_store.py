import json

import httpx

from frontdesk.store import SheetsMirror, Store


def test_mirror_posts_text_plain_with_token():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"ok": True})
    m = SheetsMirror("https://script.example/exec", "tok", transport=httpx.MockTransport(handler))
    assert m.push("leads", {"customer": "9198", "budget": "50L"})
    body = json.loads(seen[0].content)
    assert body == {"token": "tok", "tab": "leads", "row": {"customer": "9198", "budget": "50L"}}
    assert seen[0].headers["content-type"] == "text/plain"


def test_mirror_off_or_failing_never_raises():
    assert SheetsMirror("", "").push("leads", {}) is False

    def boom(req):
        raise httpx.ConnectError("down")
    assert SheetsMirror("https://x", "t", transport=httpx.MockTransport(boom)).push("leads", {}) is False


def test_followup_once(tmp_path):
    s = Store(tmp_path / "s.db")
    assert s.followup_once("t", "c", "no_reply_nudge")
    assert not s.followup_once("t", "c", "no_reply_nudge")


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE pending (id TEXT PRIMARY KEY, tenant_id TEXT, customer TEXT, reply TEXT,
        lang TEXT, reply_to TEXT, status TEXT, created_at REAL, decided_at REAL);
        INSERT INTO pending VALUES ('p1','t','c','hi','en',NULL,'waiting',1,NULL);""")
    db.commit(); db.close()
    s = Store(path)
    assert s.get_pending("p1").note == ""
    assert s.unseen_waiting("t") == []          # old drafts count as seen
