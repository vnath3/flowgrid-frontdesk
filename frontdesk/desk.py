"""The front desk: wires inbound messages -> brain -> shadow/auto -> WhatsApp.

Customer message flow
  1. log + read receipt
  2. media/voice note, or already handed off -> forward to owner, no AI reply
  3. brain.decide -> merge answers into the lead
  4. handoff -> fixed safe reply to customer + lead card to owner ("please call")
  5. reply  -> shadow: owner gets the draft with [Send] [Edit] [Skip]
               auto:   reply goes straight to the customer
  6. lead card to owner on the first message, and again when the lead turns hot

Owner flow (messages from tenant.owner_whatsapp)
  [Send] -> the draft goes to the customer; if WhatsApp refuses it, the owner is told
  [Edit] -> the owner's next text message (within EDIT_TTL_SECONDS) replaces the draft and is sent
  [Skip] -> nothing is sent; the owner handles it
  [Hand back to AI] (on a handoff card) -> the AI answers that customer again
  "forget <number>" -> everything stored about that customer is deleted
  any other message -> drafts that never reached the owner are sent again

Customers who send STOP (or बंद) have their data deleted and get one confirmation;
missed-call templates are not sent to them. START, or any later message, opts them back in.

Owner alerts are business-initiated messages: outside WhatsApp's 24-hour window
they fail (error 131047). Then the desk falls back to the approved utility
template OWNER_ALERT_TEMPLATE, which brings the owner back into the window.
Drafts whose buttons failed are kept (owner_seen=0) and re-sent as soon as the
owner writes anything.
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field

from frontdesk import brain
from frontdesk.config import Tenant, Vertical, load_tenant
from frontdesk.inbound import InboundMessage
from frontdesk.leads import lead_card, score
from frontdesk.phone import normalize_in
from frontdesk.store import SheetsMirror, Store
from frontdesk.whatsapp import SendResult

log = logging.getLogger("frontdesk.desk")

OWNER_ALERT_TEMPLATE = os.environ.get("OWNER_ALERT_TEMPLATE", "owner_lead_alert")
PREVIEW_MAX = 700
HEAT_RANK = {"cold": 1, "warm": 1, "hot": 2}
EDIT_TTL_SECONDS = 10 * 60
WINDOW_ERROR = "131047"

STOP_WORDS = {"stop", "unsubscribe", "stop messages", "बंद", "बंद करो", "बंद करा"}
START_WORDS = {"start", "subscribe"}
STOP_REPLY = {
    "en": "You won't get any more messages from {biz}, and your details have been deleted. Reply START to chat again.",
    "hi": "{biz} से अब आपको कोई संदेश नहीं आएगा, और आपकी जानकारी हटा दी गई है। फिर से बात करने के लिए START लिखें।",
    "mr": "{biz} कडून आता आपल्याला कोणताही संदेश येणार नाही, आणि आपली माहिती हटवली आहे. पुन्हा बोलण्यासाठी START लिहा.",
}
FORGET_RE = re.compile(r"^\s*(forget|delete)\s+(\+?[\d\s-]{10,16})\s*$", re.IGNORECASE)

MEDIA_NOTE = "Sent a voice note / photo / file. Please listen and reply yourself."


@dataclass
class TenantCtx:
    tenant: Tenant
    vertical: Vertical


@dataclass
class FrontDesk:
    wa: object                         # WhatsAppClient-like: send_text, send_buttons, send_template, mark_read
    store: Store
    llm: brain.LLM
    tenants: dict[str, TenantCtx]      # phone_number_id -> tenant
    mirror: SheetsMirror | None = None
    editing: dict[str, tuple[str, float]] = field(default_factory=dict)   # tenant_id -> (pending id, started at)
    clock: object = time.time

    @classmethod
    def from_map(cls, wa, store, llm, pnid_to_tenant: dict[str, str], mirror=None) -> "FrontDesk":
        ctx = {}
        for pnid, tid in pnid_to_tenant.items():
            t, v = load_tenant(tid)
            ctx[pnid] = TenantCtx(t, v)
        return cls(wa=wa, store=store, llm=llm, tenants=ctx, mirror=mirror)

    # ---- entry point --------------------------------------------------------

    def handle(self, msg: InboundMessage) -> None:
        log.info("inbound %s from ...%s to number id %s", msg.kind, msg.from_number[-4:], msg.phone_number_id)
        ctx = self.tenants.get(msg.phone_number_id)
        if ctx is None:
            log.warning("message for unknown number id %s", msg.phone_number_id)
            return
        if msg.from_number == ctx.tenant.owner_whatsapp:
            self._owner(ctx, msg)
        else:
            self._customer(ctx, msg)

    # ---- customer -------------------------------------------------------------

    def _customer(self, ctx: TenantCtx, msg: InboundMessage) -> None:
        t, v = ctx.tenant, ctx.vertical
        word = msg.text.strip().lower().strip(".!")
        if msg.kind == "text" and word in STOP_WORDS:
            self._stop(t, msg)
            return
        if self.store.opt_in(t.id, msg.from_number):
            log.info("...%s opted back in", msg.from_number[-4:])
            if word in START_WORDS:
                self._send_customer(t, msg.from_number, f"Welcome back to {t.business_name}! How can we help?", None)
                return
        self.store.log(t.id, msg.from_number, "in", msg.text, {"kind": msg.kind, "id": msg.message_id})
        self.wa.mark_read(msg.message_id)
        conv, meta = self.store.load(t.id, msg.from_number)
        is_new = not conv.history

        if msg.kind == "other" or conv.handed_off:
            text = msg.text or MEDIA_NOTE
            conv.add("user", text)
            self.store.save(conv, inbound=True)
            who = conv.fields.get("name") or conv.fields.get("parent_name") or msg.profile_name or "Customer"
            body = f"💬 {who} (+{msg.from_number}): {text[:PREVIEW_MAX]}"
            if conv.handed_off:
                self._owner_buttons(t, body, [self._resume_button(msg.from_number)])
            else:
                self._alert_owner(t, body)
            return

        decision = brain.decide(msg.text, t, v, conv, self.llm)
        # The reason text can quote what the customer said, so only its category is logged.
        log.info("decision for ...%s: %s %s", msg.from_number[-4:], decision.action,
                 decision.reason.split(":", 1)[0] if decision.action == "handoff" else "")
        conv.fields.update(decision.extracted)
        conv.lang = decision.lang
        conv.add("user", msg.text)

        if decision.action == "handoff":
            conv.handed_off = True
            conv.add("assistant", decision.reply)
            self._send_customer(t, msg.from_number, decision.reply, msg.message_id)
            card = lead_card(conv.fields, msg.from_number, v, msg.profile_name,
                             note=f"Needs you: {decision.reason}. Please call. "
                                  "Tap the button when the AI may answer them again.")
            self._owner_buttons(t, card[:1024], [self._resume_button(msg.from_number)])
            self.store.save(conv, card_sent=2, inbound=True)
            self._mirror(t, conv, decision.reason)
            return

        if t.mode == "auto":
            conv.add("assistant", decision.reply)
            self._send_customer(t, msg.from_number, decision.reply, msg.message_id)
        else:
            who = conv.fields.get("name") or conv.fields.get("parent_name") or msg.profile_name or f"+{msg.from_number}"
            self.propose(t, msg.from_number, decision.reply, decision.lang, msg.message_id,
                         note=f"✍️ Draft reply to {who}\nThey said: {msg.text[:200]}")

        _, heat = score(conv.fields, v)
        rank = HEAT_RANK[heat]
        card_sent = meta["card_sent"]
        if is_new or rank > card_sent:
            self._alert_owner(t, lead_card(conv.fields, msg.from_number, v, msg.profile_name))
            card_sent = max(card_sent, rank)
        self.store.save(conv, card_sent=card_sent, inbound=True)
        self._mirror(t, conv, "")

    # ---- owner ----------------------------------------------------------------

    def _owner(self, ctx: TenantCtx, msg: InboundMessage) -> None:
        t = ctx.tenant
        if msg.kind == "button" and msg.button_id and ":" in msg.button_id:
            action, arg = msg.button_id.split(":", 1)
            if action == "resume":
                self._resume(t, arg)
                return
            p = self.store.get_pending(arg)
            if p is None or p.tenant_id != t.id:
                return
            if action == "send":
                if self.store.decide_pending(arg, "sent"):
                    self._deliver_for_owner(t, p, p.reply)
            elif action == "skip":
                if self.store.decide_pending(arg, "rejected"):
                    self._owner_text(t, "⏭️ Skipped. Nothing was sent; please reply yourself.")
            elif action == "edit":
                if p.status == "waiting":
                    self.editing[t.id] = (arg, self.clock())
                    mins = EDIT_TTL_SECONDS // 60
                    self._owner_text(t, f"✏️ Type the reply you want to send, within {mins} minutes. "
                                        "Your next message goes to the customer as is.")
            return

        m = FORGET_RE.match(msg.text or "") if msg.kind == "text" else None
        if m:
            self._forget(t, m.group(2))
            return

        pending_edit = self.editing.pop(t.id, None)
        if msg.kind == "text" and pending_edit and self.clock() - pending_edit[1] <= EDIT_TTL_SECONDS:
            p = self.store.get_pending(pending_edit[0])
            if p and self.store.decide_pending(p.id, "edited", msg.text):
                self._deliver_for_owner(t, p, msg.text)
            return
        # Any other owner message opens the 24-hour window: re-send drafts that never reached them.
        self._resend_unseen(t)

    def _stop(self, t: Tenant, msg: InboundMessage) -> None:
        conv, _ = self.store.load(t.id, msg.from_number)
        lang = conv.lang if conv.lang in STOP_REPLY else brain.detect_lang(msg.text)
        self.store.opt_out(t.id, msg.from_number)
        self.wa.send_text(msg.from_number, STOP_REPLY.get(lang, STOP_REPLY["en"]).format(biz=t.business_name))
        self._alert_owner(t, f"🚫 +{msg.from_number} sent STOP. Their details were deleted and they won't get "
                             "follow-ups or missed-call messages. Please don't message them unless they write again.")
        log.info("...%s opted out", msg.from_number[-4:])

    def _forget(self, t: Tenant, raw_number: str) -> None:
        number = normalize_in(raw_number)
        if number is None:
            self._owner_text(t, "⚠️ Couldn't read that number. Send: forget 91XXXXXXXXXX")
            return
        n = self.store.forget(t.id, number)
        if n:
            self._owner_text(t, f"🗑️ Deleted everything stored about +{number}. If they message again, they start fresh.")
        else:
            self._owner_text(t, f"Nothing was stored about +{number}.")
        log.info("owner of %s asked to forget ...%s (%d rows)", t.id, number[-4:], n)

    def _resume(self, t: Tenant, customer: str) -> None:
        conv, _ = self.store.load(t.id, customer)
        if not conv.history:
            return
        if conv.handed_off:
            conv.handed_off = False
            self.store.save(conv)
        self._owner_text(t, f"🤖 The AI is answering +{customer} again.")

    @staticmethod
    def _resume_button(customer: str) -> tuple[str, str]:
        return (f"resume:{customer}", "Hand back to AI")

    def _resend_unseen(self, t: Tenant) -> None:
        for p in self.store.unseen_waiting(t.id):
            self._draft_buttons(t, p)

    # ---- sending helpers ----------------------------------------------------------

    def propose(self, t: Tenant, customer: str, reply: str, lang: str, reply_to: str | None, note: str):
        """Shadow mode: queue a draft and ask the owner to Send / Edit / Skip it."""
        p = self.store.add_pending(t.id, customer, reply, lang, reply_to, note=note)
        self._draft_buttons(t, p)
        return p

    def _draft_buttons(self, t: Tenant, p) -> None:
        body = f"{p.note}\n\nReply: {p.reply}"[:1024]
        res = self._owner_buttons(t, body, [(f"send:{p.id}", "Send"), (f"edit:{p.id}", "Edit"), (f"skip:{p.id}", "Skip")])
        self.store.set_owner_seen(p.id, res.ok)

    def _deliver_for_owner(self, t: Tenant, p, text: str) -> None:
        """Send an approved draft and tell the owner the real outcome."""
        res = self._deliver(t, p.customer, text, p.reply_to)
        if res.ok:
            self._owner_text(t, "✅ Sent.")
            return
        self.store.mark_failed(p.id)
        if res.error and WINDOW_ERROR in res.error:
            why = "WhatsApp only allows replies within 24 hours of the customer's last message"
        else:
            why = f"WhatsApp refused it ({(res.error or 'unknown error')[:120]})"
        self._owner_text(t, f"❌ Not sent to +{p.customer}: {why}. Please call or message them yourself.")

    def _deliver(self, t: Tenant, customer: str, text: str, reply_to: str | None) -> SendResult:
        res = self._send_customer(t, customer, text, reply_to)
        if res.ok:
            conv, _ = self.store.load(t.id, customer)
            conv.add("assistant", text)
            self.store.save(conv)
        return res

    def _send_customer(self, t: Tenant, to: str, text: str, reply_to: str | None) -> SendResult:
        res = self.wa.send_text(to, text, reply_to=reply_to)
        self.store.log(t.id, to, "out", text, {"ok": res.ok, "error": res.error})
        return res

    def _owner_text(self, t: Tenant, text: str) -> SendResult:
        return self.wa.send_text(t.owner_whatsapp, text)

    def _owner_buttons(self, t: Tenant, body: str, buttons: list[tuple[str, str]]) -> SendResult:
        res = self.wa.send_buttons(t.owner_whatsapp, body, buttons)
        if not res.ok:
            self._template_fallback(t, res)
        return res

    def _alert_owner(self, t: Tenant, text: str) -> SendResult:
        res = self._owner_text(t, text)
        if not res.ok:
            self._template_fallback(t, res)
        return res

    def _template_fallback(self, t: Tenant, res: SendResult) -> None:
        if res.error and WINDOW_ERROR in res.error:
            log.warning("owner of %s is outside the 24h window; sending template %s", t.id, OWNER_ALERT_TEMPLATE)
            self.wa.send_template(t.owner_whatsapp, OWNER_ALERT_TEMPLATE, "en", [t.business_name])
        else:
            log.error("owner alert failed for %s: %s", t.id, res.error)

    def _mirror(self, t: Tenant, conv: brain.Conversation, note: str) -> None:
        if self.mirror is None:
            return
        _, heat = score(conv.fields, next(c.vertical for c in self.tenants.values() if c.tenant.id == t.id))
        self.mirror.push("leads", {"tenant": t.id, "customer": conv.customer, "heat": heat,
                                   "handed_off": conv.handed_off, "note": note, **conv.fields})
