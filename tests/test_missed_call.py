import pytest
from fastapi.testclient import TestClient

from frontdesk.app import create_app
from frontdesk.missed_call import MissedCallHandler, normalize_in
from tests.test_desk import OWNER, SeqLLM

EXOPHONE = "02249123456"


@pytest.mark.parametrize("raw, out", [
    ("09822012345", "919822012345"),
    ("+91 98220 12345", "919822012345"),
    ("919822012345", "919822012345"),
    ("9822012345", "919822012345"),
    ("02249123456", None),          # landline
    ("12345", None),
    ("", None),
])
def test_normalize(raw, out):
    assert normalize_in(raw) == out


@pytest.fixture
def handler(make):
    desk, wa = make(SeqLLM())
    return MissedCallHandler(desk, {"02249123456": "demo-broker"}), wa


def test_sends_template_and_alerts_owner(handler):
    h, wa = handler
    assert h.handle({"CallSid": "c1", "CallFrom": "09822012345", "CallTo": EXOPHONE}) == "sent"
    tpl = [s for s in wa.sent if s[0] == "template"]
    assert tpl == [("template", "919822012345", "missed_call_reply")]
    assert "Missed call from +919822012345" in [s for s in wa.sent if s[1] == OWNER][-1][2]


def test_one_message_per_caller_per_6h(handler):
    h, wa = handler
    p = {"CallFrom": "09822012345", "CallTo": EXOPHONE}
    assert h.handle(p, now=1000) == "sent"
    assert h.handle(p, now=1000 + 3600).startswith("ignored")
    assert h.handle(p, now=1000 + 7 * 3600) == "sent"


@pytest.mark.parametrize("params", [
    {"CallFrom": "02240000000", "CallTo": EXOPHONE},     # landline caller
    {"CallFrom": "09822012345", "CallTo": "02200000000"}, # unknown ExoPhone
    {"CallFrom": "0" + OWNER[2:], "CallTo": EXOPHONE},     # owner testing their own line
    {},
])
def test_ignored(handler, params):
    h, wa = handler
    assert h.handle(params).startswith("ignored")
    assert wa.sent == []


def test_http_route_needs_key_and_accepts_exotel_get():
    got = []
    c = TestClient(create_app(verify_token="v", app_secret="s",
                              missed_call=lambda p: got.append(p) or "sent", missed_call_key="mk"))
    assert c.get("/missed-call", params={"CallFrom": "1"}).status_code == 403
    assert c.get("/missed-call", params={"key": "bad"}).status_code == 403
    r = c.get("/missed-call", params={"key": "mk", "CallSid": "x", "CallFrom": "09822012345", "CallTo": EXOPHONE})
    assert r.status_code == 200
    assert got == [{"CallSid": "x", "CallFrom": "09822012345", "CallTo": EXOPHONE}]   # key stripped
