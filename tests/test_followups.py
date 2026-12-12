import json
from datetime import datetime

import pytest
from pydantic import ValidationError

from frontdesk.config import VERTICALS_DIR, Vertical
from frontdesk.followups import IST, quiet, run_followups
from tests.test_desk import CUST, PNID, SeqLLM, msg, out

T0 = datetime(2026, 12, 14, 11, 0, tzinfo=IST).timestamp()     # Monday 11am IST


def at(hours):
    return T0 + hours * 3600


@pytest.fixture
def desk(make, monkeypatch):
    d, wa = make(SeqLLM(out(name="Rahul")), mode="auto")
    monkeypatch.setattr("frontdesk.store.time.time", lambda: T0)
    d.handle(msg("hi, I'm Rahul"))              # we replied; customer then goes quiet
    return d, wa


def test_quiet_hours():
    assert quiet(datetime(2026, 12, 14, 22, 0, tzinfo=IST).timestamp())
    assert quiet(datetime(2026, 12, 14, 8, 59, tzinfo=IST).timestamp())
    assert not quiet(datetime(2026, 12, 14, 9, 0, tzinfo=IST).timestamp())


def test_nudge_after_20h_once(desk):
    d, wa = desk
    assert run_followups(d, now=at(10)) == []                    # too early
    # 20h after 11am = 7am next day -> quiet hours, nothing yet
    assert run_followups(d, now=at(20)) == []
    sent = run_followups(d, now=at(22.5))                        # 9:30am next day
    assert sent == [("demo-broker", CUST, "no_reply_nudge")]
    assert "Rahul" in wa.to(CUST)[-1][2]
    assert run_followups(d, now=at(23)) == []                    # never twice


def test_no_nudge_outside_24h_window(desk):
    d, wa = desk
    assert run_followups(d, now=at(48)) == []


def test_no_nudge_when_customer_spoke_last(make, monkeypatch):
    d, wa = make(SeqLLM(), mode="auto")
    monkeypatch.setattr("frontdesk.store.time.time", lambda: T0)
    d.handle(msg("discount please"))             # handoff -> owner handles
    assert run_followups(d, now=at(22.5)) == []


def test_window_rule_enforced_in_config():
    data = json.loads((VERTICALS_DIR / "real_estate.json").read_text(encoding="utf-8"))
    data["followups"][0]["after_hours"] = 30
    with pytest.raises(ValidationError, match="24-hour window"):
        Vertical.model_validate(data)


def test_shadow_nudge_goes_to_owner_first(make, monkeypatch):
    from tests.test_desk import OWNER, button_id
    d, wa = make(SeqLLM(out(name="Rahul")))
    monkeypatch.setattr("frontdesk.store.time.time", lambda: T0)
    d.handle(msg("hi, I'm Rahul"))
    d.handle(msg("Send", frm=OWNER, kind="button", button_id=button_id(wa, "Send")))
    before = len(wa.to(CUST))
    assert run_followups(d, now=at(22.5)) == [("demo-broker", CUST, "no_reply_nudge")]
    assert len(wa.to(CUST)) == before                           # not sent yet
    assert "Follow-up for Rahul" in wa.to(OWNER)[-1][2]
    d.handle(msg("Send", frm=OWNER, kind="button", button_id=button_id(wa, "Send")))
    assert "Rahul" in wa.to(CUST)[-1][2]
    assert run_followups(d, now=at(23)) == []                   # never twice
