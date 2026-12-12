import pytest

from frontdesk.desk import FrontDesk
from frontdesk.inbound import InboundMessage
from frontdesk.leads import lead_card, score
from frontdesk.config import load_tenant
from frontdesk.store import Store
from frontdesk.whatsapp import SendResult

OWNER = "910000000000"
CUST = "919800000001"
PNID = "PNID1"
T, V = load_tenant("demo-broker")


class FakeWA:
    def __init__(self, fail_owner_with=None):
        self.sent, self.fail = [], fail_owner_with

    def _res(self, to):
        if self.fail and to == OWNER:
            return SendResult(ok=False, error=self.fail)
        return SendResult(ok=True, message_id="wamid.out")

    def send_text(self, to, body, reply_to=None):
        self.sent.append(("text", to, body)); return self._res(to)

    def send_buttons(self, to, body, buttons):
        self.sent.append(("buttons", to, body, buttons)); return self._res(to)

    def send_template(self, to, name, language="en", body_params=None):
        self.sent.append(("template", to, name)); return SendResult(ok=True)

    def mark_read(self, mid):
        return SendResult(ok=True)

    def to(self, number):
        return [s for s in self.sent if s[1] == number]


class SeqLLM:
    def __init__(self, *outs):
        self.outs = list(outs)

    def __call__(self, system, messages, tool):
        return self.outs.pop(0)


def out(reply="Which area do you prefer?", **extracted):
    return {"reply": reply, "language": "en", "extracted": extracted, "confidence": "high", "needs_human": False}


_n = [0]


def msg(text, frm=CUST, kind="text", button_id=None):
    _n[0] += 1
    return InboundMessage(PNID, frm, f"wamid.{_n[0]}", 0, kind, text, button_id, "Rahul")


def button_id(wa, label):
    for s in reversed(wa.sent):
        if s[0] == "buttons":
            return next(b for b, title in s[3] if title == label)


# ---- scoring / card --------------------------------------------------------------

def test_score_heat():
    assert score({}, V)[1] == "cold"
    assert score({"budget": "50L", "requirement": "flat"}, V)[1] == "warm"
    assert score({"budget": "50L", "timeline": "this month", "visit_when": "Sunday"}, V)[1] == "hot"


def test_card_marks_missing_required():
    card = lead_card({"name": "Rahul", "budget": "50-60L"}, CUST, V)
    assert "Rahul" in card and "Budget: 50-60L" in card and "Locality: (not yet asked)" in card
    assert "+91 98000 00001" in card


# ---- shadow mode -------------------------------------------------------------------

def test_shadow_nothing_reaches_customer_until_owner_taps_send(make):
    desk, wa = make(SeqLLM(out(requirement="flat")))
    desk.handle(msg("Looking for a flat"))
    assert wa.to(CUST) == []                                    # nothing sent yet
    assert any(s[0] == "buttons" for s in wa.to(OWNER))         # draft with buttons
    assert any("lead: Rahul" in s[2] for s in wa.to(OWNER) if s[0] == "text")   # first-message card
    desk.handle(msg("Send", frm=OWNER, kind="button", button_id=button_id(wa, "Send")))
    assert wa.to(CUST)[-1][2] == "Which area do you prefer?"


def test_double_tap_sends_once(make):
    desk, wa = make(SeqLLM(out()))
    desk.handle(msg("hi"))
    bid = button_id(wa, "Send")
    desk.handle(msg("Send", frm=OWNER, kind="button", button_id=bid))
    desk.handle(msg("Send", frm=OWNER, kind="button", button_id=bid))
    assert len(wa.to(CUST)) == 1


def test_edit_sends_owner_text(make):
    desk, wa = make(SeqLLM(out()))
    desk.handle(msg("hi"))
    desk.handle(msg("Edit", frm=OWNER, kind="button", button_id=button_id(wa, "Edit")))
    desk.handle(msg("Namaste! Which area?", frm=OWNER))
    assert wa.to(CUST)[-1][2] == "Namaste! Which area?"
    assert desk.store.get_pending(button_id(wa, "Edit").split(":")[1]).status == "edited"


def test_skip_sends_nothing(make):
    desk, wa = make(SeqLLM(out()))
    desk.handle(msg("hi"))
    desk.handle(msg("Skip", frm=OWNER, kind="button", button_id=button_id(wa, "Skip")))
    assert wa.to(CUST) == []


# ---- auto mode -----------------------------------------------------------------------

def test_auto_replies_directly(make):
    desk, wa = make(SeqLLM(out()), mode="auto")
    desk.handle(msg("hi"))
    assert wa.to(CUST)[-1][2] == "Which area do you prefer?"
    assert not any(s[0] == "buttons" for s in wa.sent)


# ---- handoff and memory -----------------------------------------------------------------

def test_handoff_replies_safely_and_alerts_owner(make):
    desk, wa = make(SeqLLM())
    desk.handle(msg("Can I get a discount?"))
    assert "will call you" in wa.to(CUST)[-1][2]
    assert any("Needs you" in s[2] for s in wa.to(OWNER) if s[0] == "buttons")
    desk.handle(msg("hello?"))                       # after handoff: forwarded, no AI
    assert "hello?" in wa.to(OWNER)[-1][2]
    assert len(wa.to(CUST)) == 1


def test_voice_note_forwarded_not_answered(make):
    desk, wa = make(SeqLLM())
    desk.handle(msg("", kind="other"))
    assert wa.to(CUST) == [] and "voice note" in wa.to(OWNER)[-1][2]


def test_fields_accumulate_and_hot_card_resent(make):
    desk, wa = make(SeqLLM(out(requirement="flat", budget="50L"),
                           out(timeline="this month"),
                           out(visit_when="Sunday")), mode="auto")
    desk.handle(msg("flat, 50L"))
    desk.handle(msg("this month"))
    desk.handle(msg("Sunday"))
    conv, meta = desk.store.load(T.id, CUST)
    assert conv.fields == {"requirement": "flat", "budget": "50L", "timeline": "this month", "visit_when": "Sunday"}
    cards = [s[2] for s in wa.to(OWNER) if s[0] == "text" and "lead:" in s[2]]
    assert len(cards) == 2 and cards[-1].startswith("🔥 Hot")
    assert meta["card_sent"] == 2


def test_owner_outside_24h_falls_back_to_template(make):
    desk, wa = make(SeqLLM(out()), wa=FakeWA(fail_owner_with="131047: Re-engagement message"))
    desk.handle(msg("hi"))
    assert any(s[0] == "template" for s in wa.sent)


def test_unknown_number_id_ignored(make):
    desk, wa = make(SeqLLM())
    desk.handle(InboundMessage("OTHER", CUST, "w1", 0, "text", "hi"))
    assert wa.sent == []


def test_state_survives_restart(make, tmp_path):
    desk, wa = make(SeqLLM(out(requirement="plot")), mode="auto")
    desk.handle(msg("plot"))
    fresh = Store(tmp_path / "t.db")
    conv, _ = fresh.load(T.id, CUST)
    assert conv.fields["requirement"] == "plot" and len(conv.history) == 2


# ---- owner loop fixes ----------------------------------------------------------------------

class CustFailWA(FakeWA):
    """Customer sends fail with WhatsApp's 24-hour-window error."""
    def _res(self, to):
        if to == CUST:
            return SendResult(ok=False, error="131047: Re-engagement message")
        return super()._res(to)


def test_failed_send_is_reported_not_confirmed(make):
    desk, wa = make(SeqLLM(out()), wa=CustFailWA())
    desk.handle(msg("hi"))
    bid = button_id(wa, "Send")
    desk.handle(msg("Send", frm=OWNER, kind="button", button_id=bid))
    last = wa.to(OWNER)[-1][2]
    assert last.startswith("❌ Not sent") and "24 hours" in last
    assert not any(s[2] == "✅ Sent." for s in wa.to(OWNER) if s[0] == "text")
    assert desk.store.get_pending(bid.split(":")[1]).status == "failed"
    conv, _ = desk.store.load(T.id, CUST)
    assert [h["role"] for h in conv.history] == ["user"]        # failed reply not recorded as said


def test_drafts_resent_when_owner_returns(make):
    wa = FakeWA(fail_owner_with="131047: Re-engagement message")
    desk, _ = make(SeqLLM(out()), wa=wa)
    desk.handle(msg("hi"))                                     # owner outside window: template only
    assert any(s[0] == "template" for s in wa.sent)
    wa.fail = None                                             # owner opens WhatsApp and writes
    desk.handle(msg("ok", frm=OWNER))
    assert button_id(wa, "Send") is not None
    desk.handle(msg("Send", frm=OWNER, kind="button", button_id=button_id(wa, "Send")))
    assert wa.to(CUST)[-1][2] == "Which area do you prefer?"
    n = len(wa.sent)
    desk.handle(msg("thanks", frm=OWNER))                      # nothing left to re-send
    assert len(wa.sent) == n


def test_owner_hands_lead_back_to_ai(make):
    desk, wa = make(SeqLLM(out("Sure, which area?")), mode="auto")
    desk.handle(msg("Can I get a discount?"))
    assert desk.store.load(T.id, CUST)[0].handed_off
    desk.handle(msg("Hand back to AI", frm=OWNER, kind="button", button_id=button_id(wa, "Hand back to AI")))
    assert not desk.store.load(T.id, CUST)[0].handed_off
    assert "answering" in wa.to(OWNER)[-1][2]
    desk.handle(msg("ok, show me flats"))
    assert wa.to(CUST)[-1][2] == "Sure, which area?"


def test_edit_expires(make):
    desk, wa = make(SeqLLM(out()))
    now = [1000.0]
    desk.clock = lambda: now[0]
    desk.handle(msg("hi"))
    desk.handle(msg("Edit", frm=OWNER, kind="button", button_id=button_id(wa, "Edit")))
    now[0] += 11 * 60
    desk.handle(msg("note to self: call Rahul", frm=OWNER))
    assert wa.to(CUST) == []
    assert desk.store.get_pending(button_id(wa, "Edit").split(":")[1]).status == "waiting"


def test_edit_only_catches_one_message(make):
    desk, wa = make(SeqLLM(out()))
    desk.handle(msg("hi"))
    desk.handle(msg("Edit", frm=OWNER, kind="button", button_id=button_id(wa, "Edit")))
    desk.handle(msg("Namaste!", frm=OWNER))
    desk.handle(msg("unrelated", frm=OWNER))
    assert [s[2] for s in wa.to(CUST)] == ["Namaste!"]


def test_owner_override(make):
    import os
    os.environ["FRONTDESK_AUTOSTART"] = "0"
    from frontdesk.main import apply_owner_overrides
    desk, wa = make(SeqLLM(out()))
    apply_owner_overrides(desk, "demo-broker:919999911111")
    assert desk.tenants[PNID].tenant.owner_whatsapp == "919999911111"
    desk.handle(msg("hi"))
    assert any(s[1] == "919999911111" for s in wa.sent) and not wa.to(OWNER)
    with pytest.raises(ValueError):
        apply_owner_overrides(desk, "nobody:919999911111")
    with pytest.raises(ValueError):                       # must be 91 + 10 digits
        apply_owner_overrides(desk, "demo-broker:12345")


def test_mode_override(make):
    import os
    os.environ["FRONTDESK_AUTOSTART"] = "0"
    from frontdesk.main import apply_mode_overrides
    desk, wa = make(SeqLLM(out()))
    apply_mode_overrides(desk, "demo-broker:auto")
    assert desk.tenants[PNID].tenant.mode == "auto"
    desk.handle(msg("hi"))
    assert wa.to(CUST)[-1][2] == "Which area do you prefer?"     # straight to the customer
    with pytest.raises(ValueError):
        apply_mode_overrides(desk, "demo-broker:yolo")
    with pytest.raises(ValueError):
        apply_mode_overrides(desk, "nobody:auto")
