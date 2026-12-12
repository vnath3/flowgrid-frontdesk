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
  [Send] -> the draft goes to the customer
  [Edit] -> the owner's next text message replaces the draft and is sent
  [Skip] -> nothing is sent; the owner handles it

Owner alerts are business-initiated messages: outside WhatsApp's 24-hour window
they fail (error 131047). Then the desk falls back to the approved utility
template OWNER_ALERT_TEMPLATE, which brings the owner back into the window.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from frontdesk import brain
from frontdesk.config import Tenant, Vertical, load_tenant
from frontdesk.inbound import InboundMessage
from frontdesk.leads import lead_card, score
from frontdesk.store import SheetsMirror, Store
from frontdesk.whatsapp import SendResult

log = logging.getLogger("frontdesk.desk")

OWNER_ALERT_TEMPLATE = os.environ.get("OWNER_ALERT_TEMPLATE", "owner_lead_alert")
PREVIEW_MAX = 700
HEAT_RANK = {"cold": 1, "warm": 1, "hot": 2}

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
    editing: dict[str, str] = field(default_factory=dict)   # tenant_id -> pending id awaiting owner text

    @classmethod
    def from_map(cls, wa, store, llm, pnid_to_tenant: dict[str, str], mirror=None) -> "FrontDesk":
        ctx = {}
        for pnid, tid in pnid_to_tenant.items():
            t, v = load_tenant(tid)
            ctx[pnid] = TenantCtx(t, v)
        return cls(wa=wa, store=store, llm=llm, tenants=ctx, mirror=mirror)

    # ---- entry point --------------------------------------------------------

    def handle(self, msg: InboundMessage) -> None:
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
        self.store.log(t.id, msg.from_number, "in", msg.text, {"kind": msg.kind, "id": msg.message_id})
        self.wa.mark_read(msg.message_id)
        conv, meta = self.store.load(t.id, msg.from_number)
        is_new = not conv.history

        if msg.kind == "other" or conv.handed_off:
            text = msg.text or MEDIA_NOTE
            conv.add("user", text)
            self.store.save(conv, inbound=True)
            who = conv.fields.get("name") or conv.fields.get("parent_name") or msg.profile_name or "Customer"
            self._alert_owner(t, f"💬 {who} (+{msg.from_number}): {text[:PREVIEW_MAX]}")
            return

        decision = brain.decide(msg.text, t, v, conv, self.llm)
        conv.fields.update(decision.extracted)
        conv.lang = decision.lang
        conv.add("user", msg.text)

        if decision.action == "handoff":
            conv.handed_off = True
            conv.add("assistant", decision.reply)
            self._send_customer(t, msg.from_number, decision.reply, msg.message_id)
            card = lead_card(conv.fields, msg.from_number, v, msg.profile_name,
                             note=f"Needs you: {decision.reason}. Please call.")
            self._alert_owner(t, card)
            self.store.save(conv, card_sent=2, inbound=True)
            self._mirror(t, conv, decision.reason)
            return

        if t.mode == "auto":
            conv.add("assistant", decision.reply)
            self._send_customer(t, msg.from_number, decision.reply, msg.message_id)
        else:
            p = self.store.add_pending(t.id, msg.from_number, decision.reply, decision.lang, msg.message_id)
            who = conv.fields.get("name") or conv.fields.get("parent_name") or msg.profile_name or f"+{msg.from_number}"
            body = (f"✍️ Draft reply to {who}\nThey said: {msg.text[:200]}\n\nReply: {decision.reply}")[:1024]
            self._owner_buttons(t, body, [(f"send:{p.id}", "Send"), (f"edit:{p.id}", "Edit"), (f"skip:{p.id}", "Skip")])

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
            action, pid = msg.button_id.split(":", 1)
            p = self.store.get_pending(pid)
            if p is None or p.tenant_id != t.id:
                return
            if action == "send":
                if self.store.decide_pending(pid, "sent"):
                    self._deliver(t, p.customer, p.reply, p.reply_to)
                    self._owner_text(t, "✅ Sent.")
            elif action == "skip":
                if self.store.decide_pending(pid, "rejected"):
                    self._owner_text(t, "⏭️ Skipped. Nothing was sent; please reply yourself.")
            elif action == "edit":
                if p.status == "waiting":
                    self.editing[t.id] = pid
                    self._owner_text(t, "✏️ Type the reply you want to send. Your next message goes to the customer as is.")
            return

        if msg.kind == "text" and t.id in self.editing:
            pid = self.editing.pop(t.id)
            p = self.store.get_pending(pid)
            if p and self.store.decide_pending(pid, "edited", msg.text):
                self._deliver(t, p.customer, msg.text, p.reply_to)
                self._owner_text(t, "✅ Your reply was sent.")
            return
        # Any other owner message just keeps the 24-hour window open.

    # ---- sending helpers ----------------------------------------------------------

    def _deliver(self, t: Tenant, customer: str, text: str, reply_to: str | None) -> None:
        conv, _ = self.store.load(t.id, customer)
        conv.add("assistant", text)
        self.store.save(conv)
        self._send_customer(t, customer, text, reply_to)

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
        if res.error and "131047" in res.error:
            self.wa.send_template(t.owner_whatsapp, OWNER_ALERT_TEMPLATE, "en", [t.business_name])
        else:
            log.error("owner alert failed for %s: %s", t.id, res.error)

    def _mirror(self, t: Tenant, conv: brain.Conversation, note: str) -> None:
        if self.mirror is None:
            return
        _, heat = score(conv.fields, next(c.vertical for c in self.tenants.values() if c.tenant.id == t.id))
        self.mirror.push("leads", {"tenant": t.id, "customer": conv.customer, "heat": heat,
                                   "handed_off": conv.handed_off, "note": note, **conv.fields})
