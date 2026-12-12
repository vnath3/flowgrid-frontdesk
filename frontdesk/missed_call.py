"""Missed call -> instant WhatsApp.

Built for Exotel's missed-call flow (Passthru applet, async), which calls our
URL with query parameters CallSid, CallFrom (caller) and CallTo (the ExoPhone).
Other providers work too if they send a caller and a called number under one
of the accepted parameter names below.

A normal phone call does NOT open WhatsApp's 24-hour window, so the customer
gets an approved template (MISSED_CALL_TEMPLATE, one parameter: business name),
ideally with a quick-reply button. When they reply, the normal front-desk flow
takes over.

Exotel does not sign requests, so the URL carries a secret: /missed-call?key=...
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

from frontdesk.desk import FrontDesk, TenantCtx

MISSED_CALL_TEMPLATE = os.environ.get("MISSED_CALL_TEMPLATE", "missed_call_reply")
REPEAT_WINDOW_SECONDS = 6 * 3600        # one WhatsApp per caller per 6 hours

CALLER_KEYS = ("CallFrom", "From", "caller", "from")
CALLED_KEYS = ("CallTo", "To", "called", "to")


def normalize_in(number: str) -> str | None:
    """Indian mobile -> 91XXXXXXXXXX. Accepts 0XXXXXXXXXX, +91..., 91..., 10 digits."""
    d = re.sub(r"\D", "", number or "")
    if len(d) == 11 and d.startswith("0"):
        d = d[1:]
    if len(d) == 10:
        d = "91" + d
    if len(d) == 12 and d.startswith("91") and d[2] in "6789":
        return d
    return None


def first(params: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        if params.get(k):
            return str(params[k])
    return ""


@dataclass
class MissedCallHandler:
    desk: FrontDesk
    number_to_tenant: dict[str, str]      # normalized ExoPhone -> tenant id
    _recent: dict[tuple[str, str], float] | None = None

    def __post_init__(self) -> None:
        self._recent = {}
        self.number_to_tenant = {normalize_in(k) or k: v for k, v in self.number_to_tenant.items()}

    def _ctx(self, tenant_id: str) -> TenantCtx | None:
        return next((c for c in self.desk.tenants.values() if c.tenant.id == tenant_id), None)

    def handle(self, params: dict, now: float | None = None) -> str:
        """Returns a short status string (for logs/tests). Never raises."""
        now = time.time() if now is None else now
        caller = normalize_in(first(params, CALLER_KEYS))
        called = normalize_in(first(params, CALLED_KEYS)) or first(params, CALLED_KEYS)
        if not caller:
            return "ignored: caller is not an Indian mobile number"
        tenant_id = self.number_to_tenant.get(called)
        ctx = self._ctx(tenant_id) if tenant_id else None
        if ctx is None:
            return "ignored: unknown called number"
        t = ctx.tenant
        if caller == t.owner_whatsapp:
            return "ignored: owner's own call"
        key = (t.id, caller)
        last = self._recent.get(key)
        if last is not None and now - last < REPEAT_WINDOW_SECONDS:
            return "ignored: already messaged recently"
        self._recent[key] = now

        res = self.desk.wa.send_template(caller, MISSED_CALL_TEMPLATE, t.languages[0], [t.business_name])
        self.desk.store.log(t.id, caller, "out", f"[template {MISSED_CALL_TEMPLATE}]",
                            {"ok": res.ok, "error": res.error, "source": "missed_call"})
        status = "WhatsApp sent" if res.ok else f"WhatsApp FAILED ({res.error})"
        self.desk._alert_owner(t, f"📞 Missed call from +{caller}. {status}. Please call back if they don't reply.")
        return "sent" if res.ok else "failed"
