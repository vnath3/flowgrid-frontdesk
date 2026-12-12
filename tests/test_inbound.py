import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from frontdesk.app import create_app
from frontdesk.inbound import Deduper, parse_messages, verify_signature, verify_subscription

SECRET = "app-secret"


def sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def payload(messages, contacts=None, pnid="PNID1"):
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "910000000000", "phone_number_id": pnid},
            "contacts": contacts or [{"wa_id": "919800000001", "profile": {"name": "Rahul"}}],
            "messages": messages,
        }}]}],
    }


TEXT = {"from": "919800000001", "id": "wamid.T1", "timestamp": "1765500000",
        "type": "text", "text": {"body": "2BHK near Beed Bypass?"}}
BUTTON = {"from": "919800000002", "id": "wamid.B1", "timestamp": "1765500001", "type": "interactive",
          "interactive": {"type": "button_reply", "button_reply": {"id": "approve:abc", "title": "Send"}}}
TEMPLATE_BTN = {"from": "919800000003", "id": "wamid.Q1", "timestamp": "1765500002", "type": "button",
                "button": {"text": "Yes, book", "payload": "book_visit"}}
IMAGE = {"from": "919800000004", "id": "wamid.I1", "timestamp": "1765500003", "type": "image", "image": {"id": "m1"}}


# ---- pure parsing ---------------------------------------------------------

def test_parse_text_with_profile_name():
    [m] = parse_messages(payload([TEXT]))
    assert (m.kind, m.text, m.from_number, m.phone_number_id) == ("text", "2BHK near Beed Bypass?", "919800000001", "PNID1")
    assert m.profile_name == "Rahul" and m.timestamp == 1765500000


def test_parse_button_reply_and_template_button():
    b, q = parse_messages(payload([BUTTON, TEMPLATE_BTN]))
    assert (b.kind, b.button_id, b.text) == ("button", "approve:abc", "Send")
    assert (q.kind, q.button_id, q.text) == ("button", "book_visit", "Yes, book")


def test_unsupported_types_are_kept_as_other():
    [m] = parse_messages(payload([IMAGE]))
    assert m.kind == "other" and m.text == ""


def test_status_callbacks_and_junk_ignored():
    status_only = payload([])
    status_only["entry"][0]["changes"][0]["value"]["statuses"] = [{"id": "wamid.X", "status": "read"}]
    assert parse_messages(status_only) == []
    assert parse_messages({"object": "page"}) == []
    assert parse_messages([]) == []
    assert parse_messages(payload([{"type": "text"}])) == []   # no from / id


def test_signature():
    body = b'{"a":1}'
    assert verify_signature(body, sign(body), SECRET)
    assert not verify_signature(body, sign(b'{"a":2}'), SECRET)
    assert not verify_signature(body, None, SECRET)
    assert not verify_signature(body, "md5=abc", SECRET)
    assert not verify_signature(body, sign(body), "")          # unconfigured secret never passes


def test_subscription():
    ok = {"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "42"}
    assert verify_subscription(ok, "vt") == "42"
    assert verify_subscription({**ok, "hub.verify_token": "no"}, "vt") is None
    assert verify_subscription(ok, "") is None


def test_deduper_ttl():
    d = Deduper(ttl_seconds=10)
    assert d.first_time("a", now=0)
    assert not d.first_time("a", now=5)
    assert d.first_time("a", now=20)        # expired, Meta can resend later


# ---- HTTP app -------------------------------------------------------------

def make(received):
    return TestClient(create_app(handler=received.append, verify_token="vt", app_secret=SECRET))


def test_get_handshake():
    c = make([])
    r = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "777"})
    assert r.status_code == 200 and r.text == "777"
    assert c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "bad", "hub.challenge": "1"}).status_code == 403


def test_post_signed_message_is_handled_once():
    got = []
    c = make(got)
    body = json.dumps(payload([TEXT])).encode()
    for _ in range(3):                       # Meta retries
        r = c.post("/webhook", content=body, headers={"X-Hub-Signature-256": sign(body)})
        assert r.status_code == 200
    assert [m.message_id for m in got] == ["wamid.T1"]


def test_post_unsigned_rejected():
    got = []
    body = json.dumps(payload([TEXT])).encode()
    r = make(got).post("/webhook", content=body)
    assert r.status_code == 401 and got == []


def test_post_bad_json():
    body = b"not json"
    assert make([]).post("/webhook", content=body, headers={"X-Hub-Signature-256": sign(body)}).status_code == 400


def test_handler_crash_still_acks():
    def boom(msg):
        raise RuntimeError("brain down")
    c = TestClient(create_app(handler=boom, verify_token="vt", app_secret=SECRET))
    body = json.dumps(payload([TEXT])).encode()
    assert c.post("/webhook", content=body, headers={"X-Hub-Signature-256": sign(body)}).status_code == 200


def test_health():
    assert make([]).get("/health").json() == {"ok": True}


def test_cron_requires_token():
    calls = []
    c = TestClient(create_app(verify_token="vt", app_secret=SECRET, cron=lambda: calls.append(1) or [1, 2], cron_token="ct"))
    assert c.post("/cron/followups").status_code == 403
    assert c.post("/cron/followups", headers={"X-Cron-Token": "no"}).status_code == 403
    r = c.post("/cron/followups", headers={"X-Cron-Token": "ct"})
    assert r.status_code == 200 and r.json() == {"sent": 2} and calls == [1]


def test_tenant_map_parsing():
    import os
    os.environ["FRONTDESK_AUTOSTART"] = "0"
    from frontdesk.main import parse_tenant_map
    assert parse_tenant_map("111:demo-broker, 222:demo-coaching") == {"111": "demo-broker", "222": "demo-coaching"}
    import pytest
    with pytest.raises(ValueError):
        parse_tenant_map("111")
