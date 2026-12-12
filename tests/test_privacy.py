"""Customer data controls: owner 'forget', customer STOP/START, retention purge."""
import time

from frontdesk.missed_call import MissedCallHandler
from frontdesk.store import Store
from tests.test_desk import CUST, OWNER, SeqLLM, msg, out

TID = "demo-broker"


def rows(store, customer=CUST):
    return sum(store.db.execute(f"SELECT COUNT(*) FROM {t} WHERE tenant_id=? AND customer=?",
                                (TID, customer)).fetchone()[0] for t in Store.CUSTOMER_TABLES)


def test_owner_forget_deletes_customer(make):
    desk, wa = make(SeqLLM(out(requirement="flat")))
    desk.handle(msg("Looking for a flat"))
    assert rows(desk.store) > 0
    desk.handle(msg("forget +91 98000 00001", frm=OWNER))
    assert rows(desk.store) == 0
    assert "Deleted everything stored about +919800000001" in wa.to(OWNER)[-1][2]
    desk.handle(msg("Forget 9800000001", frm=OWNER))
    assert "Nothing was stored" in wa.to(OWNER)[-1][2]


def test_owner_forget_bad_number(make):
    desk, wa = make(SeqLLM())
    desk.handle(msg("forget 02249123456", frm=OWNER))      # landline, not a mobile
    assert "Couldn't read that number" in wa.to(OWNER)[-1][2]


def test_stop_deletes_confirms_and_alerts_owner(make):
    desk, wa = make(SeqLLM(out()), mode="auto")
    desk.handle(msg("hi"))
    desk.handle(msg("STOP"))
    assert rows(desk.store) == 0
    assert desk.store.is_opted_out(TID, CUST)
    assert "won't get any more messages" in wa.to(CUST)[-1][2]
    assert "sent STOP" in wa.to(OWNER)[-1][2]


def test_stop_in_hindi(make):
    desk, wa = make(SeqLLM())
    desk.handle(msg("बंद करो"))
    assert desk.store.is_opted_out(TID, CUST)
    assert "START" in wa.to(CUST)[-1][2]


def test_start_opts_back_in(make):
    desk, wa = make(SeqLLM())
    desk.handle(msg("stop"))
    desk.handle(msg("Start"))
    assert not desk.store.is_opted_out(TID, CUST)
    assert "Welcome back" in wa.to(CUST)[-1][2]


def test_any_later_message_opts_back_in_and_is_answered(make):
    desk, wa = make(SeqLLM(out()), mode="auto")
    desk.handle(msg("stop"))
    desk.handle(msg("Actually I want a 2BHK"))
    assert not desk.store.is_opted_out(TID, CUST)
    assert wa.to(CUST)[-1][2] == "Which area do you prefer?"


def test_missed_call_skips_opted_out_caller(make):
    desk, wa = make(SeqLLM())
    desk.store.opt_out(TID, "919822012345")
    h = MissedCallHandler(desk, {"02249123456": TID})
    assert h.handle({"CallFrom": "09822012345", "CallTo": "02249123456"}).startswith("ignored")
    assert not [s for s in wa.sent if s[0] == "template"]


def test_purge_older_than(tmp_path):
    s = Store(tmp_path / "p.db")
    s.log(TID, CUST, "in", "old message")
    s.db.execute("UPDATE messages SET at=?", (time.time() - 100 * 86400,))
    s.log(TID, CUST, "in", "new message")
    conv, _ = s.load(TID, "919800000002")
    s.save(conv)
    s.followup_once(TID, "919800000002", "k1")
    s.db.execute("UPDATE conversations SET updated_at=?", (time.time() - 100 * 86400,))
    s.db.commit()
    counts = s.purge_older_than(90)
    assert counts["messages"] == 1 and counts["conversations"] == 1
    assert s.db.execute("SELECT COUNT(*) FROM followups_sent").fetchone()[0] == 0
    left = [r["body"] for r in s.db.execute("SELECT body FROM messages")]
    assert left == ["new message"]


def test_opt_out_table_survives_reopen(tmp_path):
    Store(tmp_path / "r.db").opt_out(TID, CUST)
    assert Store(tmp_path / "r.db").is_opted_out(TID, CUST)
