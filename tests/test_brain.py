import pytest

from frontdesk.brain import (Conversation, build_system_prompt, clean_extracted, decide,
                             detect_lang, guard_reply, money_not_in_sources)
from frontdesk.config import load_tenant

TENANT, VERTICAL = load_tenant("demo-broker")
CT, CV = load_tenant("demo-coaching")


class FakeLLM:
    def __init__(self, out=None, exc=None):
        self.out, self.exc, self.calls = out, exc, []

    def __call__(self, system, messages, tool):
        self.calls.append((system, messages, tool))
        if self.exc:
            raise self.exc
        return self.out


def good(**over):
    out = {"reply": "Sure! Which area do you prefer?", "language": "en",
           "extracted": {"requirement": "flat"}, "confidence": "high", "needs_human": False}
    out.update(over)
    return out


def conv():
    return Conversation(TENANT.id, "919800000001")


# ---- language ----------------------------------------------------------------

@pytest.mark.parametrize("text, lang", [
    ("Looking for 2BHK", "en"),
    ("मला फ्लॅट हवा आहे", "mr"),
    ("मुझे फ्लैट चाहिए", "hi"),
    ("12345", "en"),
])
def test_detect_lang(text, lang):
    assert detect_lang(text) == lang


# ---- happy path ---------------------------------------------------------------

def test_reply_passes_and_fields_extracted():
    llm = FakeLLM(good())
    d = decide("Looking for a flat", TENANT, VERTICAL, conv(), llm)
    assert d.action == "reply" and d.extracted == {"requirement": "flat"}
    system = llm.calls[0][0]
    assert "HARD RULES" in system and "Never state a price" in system
    assert "ASK NEXT: name" in system


def test_marathi_reply_language_kept():
    d = decide("मला फ्लॅट हवा आहे", TENANT, VERTICAL, conv(),
               FakeLLM(good(reply="नक्की! आपल्याला कोणता भाग पसंत आहे?", language="mr")))
    assert d.action == "reply" and d.lang == "mr"


# ---- handoffs ------------------------------------------------------------------

def test_keyword_handoff_skips_llm():
    llm = FakeLLM(good())
    d = decide("Can you give a discount?", TENANT, VERTICAL, conv(), llm)
    assert d.action == "handoff" and "keyword" in d.reason and llm.calls == []
    assert "Demo Owner" in d.reply


def test_marathi_handoff_reply_in_marathi():
    d = decide("मला मालक यांच्याशी बोलायचं आहे", TENANT, VERTICAL, conv(), FakeLLM(good()))
    assert d.action == "handoff" and d.lang == "mr" and d.reply.startswith("धन्यवाद.")


def test_low_confidence_hands_off():
    d = decide("Is there a gym in the society?", TENANT, VERTICAL, conv(), FakeLLM(good(confidence="low")))
    assert d.action == "handoff" and d.reason == "low confidence"


def test_model_needs_human():
    d = decide("hello", TENANT, VERTICAL, conv(), FakeLLM(good(needs_human=True, reason="angry")))
    assert d.action == "handoff" and "angry" in d.reason


def test_llm_failure_hands_off():
    d = decide("hello", TENANT, VERTICAL, conv(), FakeLLM(exc=TimeoutError()))
    assert d.action == "handoff" and "llm error" in d.reason


# ---- code guards ----------------------------------------------------------------

@pytest.mark.parametrize("reply", [
    "Flats here start at ₹45 lakh.",
    "It is around 52 lakhs only.",
    "Rent is Rs. 12,000 per month.",
    "किंमत 45 लाख आहे.",
])
def test_invented_price_blocked(reply):
    d = decide("price?", TENANT, VERTICAL, conv(), FakeLLM(good(reply=reply)))
    assert d.action == "handoff" and "amount not in facts" in d.reason


def test_price_from_faq_allowed():
    tenant = TENANT.model_copy(update={"faq": TENANT.faq + [type(TENANT.faq[0])(q="Visit fee?", a="Site visits cost Rs. 500 (demo).")]})
    assert money_not_in_sources("A site visit costs Rs. 500.", tenant) == []
    assert guard_reply("A site visit costs Rs. 500.", tenant) is None


@pytest.mark.parametrize("reply, reason", [
    ("Loan approval is guaranteed!", "promise"),
    ("100% you will get possession next month", "promise"),
    ("Yes, I am a human, not a bot.", "human"),
    ("", "empty"),
    ("x" * 701, "too long"),
])
def test_other_guards(reply, reason):
    assert reason in guard_reply(reply, TENANT)


def test_coaching_marks_promise_blocked():
    d = decide("Will my son get 90%?", CT, CV, Conversation(CT.id, "91"),
               FakeLLM(good(reply="Yes, he is guaranteed to score 90%!", extracted={})))
    assert d.action == "handoff"


# ---- extraction cleaning ---------------------------------------------------------

def test_clean_extracted_drops_unknown_and_offlist():
    out = clean_extracted({"requirement": "FLAT", "timeline": "next year", "nope": "x", "budget": " 50-60L "}, VERTICAL)
    assert out == {"requirement": "flat", "budget": "50-60L"}


def test_prompt_asks_next_missing_question():
    c = conv()
    c.fields = {"name": "Rahul", "requirement": "flat"}
    p = build_system_prompt(TENANT, VERTICAL, c)
    assert "ASK NEXT: locality" in p and "name=Rahul" in p
    c.fields = {q.key: "x" for q in VERTICAL.questions}
    assert "All questions answered" in build_system_prompt(TENANT, VERTICAL, c)


def test_history_is_capped():
    c = conv()
    for i in range(30):
        c.add("user", str(i))
    assert len(c.history) == 12 and c.history[-1]["content"] == "29"
