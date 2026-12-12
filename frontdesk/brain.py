"""Customer-facing brain.

One LLM call per customer message, forced into a structured `respond` tool, then
hard rules are checked again in code. The brain only *decides*; it never sends.
Sending (shadow vs auto) is the orchestrator's job.

Safety layers, in order:
  1. Handoff keywords (discount, loan, complaint...) -> a human, no LLM call.
  2. System prompt: facts + FAQ only, the vertical's hard rules, one question at a time.
  3. Code guards on the reply: money not found in the facts/FAQ, promises,
     claiming to be human, low confidence -> a human instead of the AI reply.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Literal, Protocol

from frontdesk.config import Tenant, Vertical

MODEL = os.environ.get("FRONTDESK_MODEL", "claude-haiku-5-5")
MAX_TOKENS = 600
HISTORY_TURNS = 12
REPLY_MAX_CHARS = 700

Lang = Literal["en", "hi", "mr"]

HANDOFF_REPLY = {
    "en": "Thank you. {owner} will call you shortly.",
    "hi": "धन्यवाद। {owner} जल्द ही आपको कॉल करेंगे।",
    "mr": "धन्यवाद. {owner} लवकरच आपल्याला फोन करतील.",
}


# ---- conversation state ----------------------------------------------------

@dataclass
class Conversation:
    tenant_id: str
    customer: str
    lang: Lang = "en"
    fields: dict[str, str] = field(default_factory=dict)
    history: list[dict] = field(default_factory=list)   # [{"role": "user"|"assistant", "content": str}]
    handed_off: bool = False

    def add(self, role: str, content: str) -> None:
        self.history.append({"role": role, "content": content})
        self.history = self.history[-HISTORY_TURNS:]


@dataclass(frozen=True)
class Decision:
    action: Literal["reply", "handoff"]
    reply: str
    lang: Lang
    extracted: dict[str, str]
    reason: str = ""


# ---- LLM adapter -----------------------------------------------------------

class LLM(Protocol):
    def __call__(self, system: str, messages: list[dict], tool: dict) -> dict: ...


RESPOND_TOOL = {
    "name": "respond",
    "description": "Send the reply to the customer and record what you learned.",
    "input_schema": {
        "type": "object",
        "properties": {
            "reply": {"type": "string", "description": "Message to send, in the customer's language. Short, friendly, WhatsApp style."},
            "language": {"type": "string", "enum": ["en", "hi", "mr"]},
            "extracted": {"type": "object", "description": "Answers the customer gave, keyed by question key. Only keys from the list. Only what they actually said.", "additionalProperties": {"type": "string"}},
            "confidence": {"type": "string", "enum": ["high", "low"], "description": "low if the answer is not clearly in the facts/FAQ."},
            "needs_human": {"type": "boolean", "description": "true if the owner must handle this."},
            "reason": {"type": "string"},
        },
        "required": ["reply", "language", "extracted", "confidence", "needs_human"],
    },
}


def anthropic_llm(model: str = MODEL) -> LLM:
    from anthropic import Anthropic
    client = Anthropic()

    def call(system: str, messages: list[dict], tool: dict) -> dict:
        resp = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=system, messages=messages,
            tools=[tool], tool_choice={"type": "tool", "name": tool["name"]},
        )
        for block in resp.content:
            if block.type == "tool_use" and block.name == tool["name"]:
                return dict(block.input)
        raise RuntimeError("model did not call the respond tool")

    return call


# ---- helpers ---------------------------------------------------------------

_MR_MARKERS = ("आहे", "आहात", "नाही", "मला", "आपण", "कधी", "काय", "हवा", "हवी", "पाहिजे", "आम्ही")
_HI_MARKERS = ("है", "हैं", "नहीं", "मुझे", "चाहिए", "कब", "क्या", "हम", "कितना")


def detect_lang(text: str, default: Lang = "en") -> Lang:
    if not re.search(r"[ऀ-ॿ]", text):
        return "en" if re.search(r"[A-Za-z]", text) else default
    mr = sum(text.count(w) for w in _MR_MARKERS)
    hi = sum(text.count(w) for w in _HI_MARKERS)
    if mr > hi:
        return "mr"
    if hi > mr:
        return "hi"
    return default if default in ("hi", "mr") else "hi"


def handoff_keyword(text: str, vertical: Vertical) -> str | None:
    low = text.lower()
    for kw in vertical.handoff_keywords:
        if kw.lower() in low:
            return kw
    return None


_MONEY = re.compile(
    r"(₹\s?[\d,.]+|rs\.?\s?[\d,.]+|inr\s?[\d,.]+|[\d,.]+\s?(?:/-|lakh|lakhs|lac|lacs|crore|cr\b|k\b)"
    r"|[\d,.]+\s?(?:लाख|करोड|रुपये|रुपए))",
    re.IGNORECASE,
)
_PROMISE = re.compile(
    r"\b(guarantee[ds]?|assured|sure ?shot|definitely get|pakka)\b|\b100\s?%|गॅरंटी|गारंटी|खात्री",
    re.IGNORECASE,
)
_HUMAN_CLAIM = re.compile(r"\bi(?:'m| am) (?:a )?(?:human|real person)\b|मैं इंसान|मी माणूस", re.IGNORECASE)


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def money_not_in_sources(reply: str, tenant: Tenant) -> list[str]:
    """Amounts in the reply whose digits never appear in the tenant's facts/FAQ."""
    source = " ".join(tenant.facts + [f.q + " " + f.a for f in tenant.faq])
    source_numbers = {_digits(m.group()) for m in _MONEY.finditer(source)}
    bad = []
    for m in _MONEY.finditer(reply):
        if _digits(m.group()) and _digits(m.group()) not in source_numbers:
            bad.append(m.group().strip())
    return bad


def guard_reply(reply: str, tenant: Tenant) -> str | None:
    """Return a reason to block the reply, or None if it may go out."""
    if not reply.strip():
        return "empty reply"
    if len(reply) > REPLY_MAX_CHARS:
        return "reply too long"
    bad = money_not_in_sources(reply, tenant)
    if bad:
        return f"amount not in facts/FAQ: {', '.join(bad)}"
    if _PROMISE.search(reply):
        return "contains a promise/guarantee"
    if _HUMAN_CLAIM.search(reply):
        return "claims to be human"
    return None


def clean_extracted(raw: dict, vertical: Vertical) -> dict[str, str]:
    out: dict[str, str] = {}
    questions = {q.key: q for q in vertical.questions}
    for key, val in (raw or {}).items():
        q = questions.get(key)
        if q is None or val is None or not str(val).strip():
            continue
        val = str(val).strip()[:200]
        if q.choices:
            match = next((c for c in q.choices if c.lower() == val.lower()), None)
            if match is None:
                continue          # off-list answer: let the model ask again
            val = match
        out[key] = val
    return out


def build_system_prompt(tenant: Tenant, vertical: Vertical, conv: Conversation) -> str:
    missing = [q for q in vertical.questions if q.key not in conv.fields]
    next_q = missing[0] if missing else None
    lines = [
        f"You are the WhatsApp assistant for {tenant.business_name}, a {vertical.name.lower()} in {tenant.city}.",
        f"You reply to a {vertical.lead_noun} on behalf of {tenant.owner_name}. Be warm, brief and clear (2-4 short sentences).",
        "Reply in the customer's language: English, Hindi or Marathi. If they mix languages, use the one they mostly use.",
        "",
        "FACTS (the only things you may state about the business):",
        *[f"- {f}" for f in tenant.facts],
        "",
        "FAQ (answer only from here, in your own words):",
        *[f"- Q: {f.q}\n  A: {f.a}" for f in tenant.faq],
    ]
    if tenant.not_offered:
        lines += ["", "NOT OFFERED (never claim these): " + ", ".join(tenant.not_offered)]
    lines += ["", "HARD RULES (never break):", *[f"- {r}" for r in vertical.hard_rules]]
    lines += [
        "",
        "QUESTIONS to collect, one per message, after answering what they asked:",
        *[f"- {q.key}: {q.ask['en']}" + (f" (choices: {', '.join(q.choices)})" if q.choices else "")
          for q in vertical.questions],
        "",
        "ALREADY KNOWN: " + (", ".join(f"{k}={v}" for k, v in conv.fields.items()) or "nothing yet"),
        f"ASK NEXT: {next_q.key}" if next_q else "All questions answered: thank them and say the owner will contact them.",
        "",
        "If the answer is not in FACTS/FAQ, set confidence=low and say the owner will call back.",
        "Put in `extracted` only answers the customer actually gave, using the question keys above.",
    ]
    return "\n".join(lines)


# ---- main entry --------------------------------------------------------------

def decide(text: str, tenant: Tenant, vertical: Vertical, conv: Conversation, llm: LLM) -> Decision:
    lang = detect_lang(text, default=conv.lang)
    if lang not in tenant.languages:
        lang = tenant.languages[0]

    def handoff(reason: str, extracted: dict | None = None) -> Decision:
        return Decision("handoff", HANDOFF_REPLY[lang].format(owner=tenant.owner_name), lang, extracted or {}, reason)

    kw = handoff_keyword(text, vertical)
    if kw:
        return handoff(f"keyword: {kw}")

    messages = conv.history + [{"role": "user", "content": text}]
    try:
        out = llm(build_system_prompt(tenant, vertical, conv), messages, RESPOND_TOOL)
    except Exception as exc:
        return handoff(f"llm error: {exc.__class__.__name__}")

    extracted = clean_extracted(out.get("extracted") or {}, vertical)
    out_lang = out.get("language")
    if out_lang in tenant.languages:
        lang = out_lang

    if out.get("needs_human"):
        return handoff(f"model asked for human: {out.get('reason', '')}".strip(), extracted)
    if out.get("confidence") != "high":
        return handoff("low confidence", extracted)
    reply = str(out.get("reply") or "").strip()
    blocked = guard_reply(reply, tenant)
    if blocked:
        return handoff(f"guard: {blocked}", extracted)
    return Decision("reply", reply, lang, extracted, out.get("reason", ""))
