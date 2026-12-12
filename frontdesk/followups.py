"""Daily (or hourly) follow-up job.

v0 handles the `no_reply` trigger: we replied, the customer went quiet, and the
vertical's `after_hours` have passed. Rules:
  * each follow-up goes to a customer at most once (store.followup_once)
  * never to a handed-off lead (the owner is handling it)
  * only inside WhatsApp's 24-hour window (free-form messages fail after it)
  * never during quiet hours (9pm-9am IST): run the job hourly and it catches up
  * shadow mode: the nudge goes to the owner as a draft (Send / Edit / Skip), like
    every other reply; auto mode sends it straight to the customer
Triggers that need an owner action (visit_done / demo_done) are not wired yet.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

from frontdesk.desk import FrontDesk

IST = timezone(timedelta(hours=5, minutes=30))
QUIET_START, QUIET_END = 21, 9
WINDOW_SECONDS = 23.5 * 3600


def quiet(now: float) -> bool:
    h = datetime.fromtimestamp(now, IST).hour
    return h >= QUIET_START or h < QUIET_END


def run_followups(desk: FrontDesk, now: float | None = None) -> list[tuple[str, str, str]]:
    """Send (auto) or propose (shadow) due follow-ups. Returns (tenant_id, customer, followup_key) for each."""
    now = time.time() if now is None else now
    if quiet(now):
        return []
    sent = []
    for ctx in desk.tenants.values():
        t, v = ctx.tenant, ctx.vertical
        rules = [f for f in v.followups if f.trigger == "no_reply"]
        if not rules:
            continue
        for row in desk.store.conversations(t.id):
            if row["handed_off"] or not row["last_inbound"]:
                continue
            history = json.loads(row["history"])
            if not history or history[-1]["role"] != "assistant":
                continue                      # customer spoke last: they're waiting on us, not quiet
            silent_for = now - row["last_inbound"]
            if silent_for >= WINDOW_SECONDS:
                continue
            fields = json.loads(row["fields"])
            for f in rules:
                if silent_for < f.after_hours * 3600:
                    continue
                if not desk.store.followup_once(t.id, row["customer"], f.key):
                    continue
                lang = row["lang"] if row["lang"] in f.message else "en"
                name = fields.get("name") or fields.get("parent_name") or ""
                text = f.message[lang].replace("{name}", name).replace("{parent_name}", name)
                text = " ".join(text.replace(" ,", ",").split())
                if t.mode == "auto":
                    if not desk._deliver(t, row["customer"], text, None).ok:
                        continue
                else:
                    who = name or f"+{row['customer']}"
                    desk.propose(t, row["customer"], text, lang, None,
                                 note=f"🔔 Follow-up for {who} (no reply for {int(silent_for // 3600)}h)")
                sent.append((t.id, row["customer"], f.key))
    return sent
