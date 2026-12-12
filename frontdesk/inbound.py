"""Inbound WhatsApp webhook: signature check, payload parsing, de-duplication.

Pure functions only (no web framework), so every rule is unit-testable.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Literal

Kind = Literal["text", "button", "other"]


@dataclass(frozen=True)
class InboundMessage:
    phone_number_id: str      # which of our numbers received it -> which tenant
    from_number: str          # customer's WhatsApp number, e.g. 9198xxxxxxxx
    message_id: str           # wamid, used for de-duplication and reply context
    timestamp: int
    kind: Kind
    text: str                 # message text, or the button title
    button_id: str | None = None
    profile_name: str | None = None


def verify_signature(raw_body: bytes, header: str | None, app_secret: str) -> bool:
    """Meta signs every POST with X-Hub-Signature-256: sha256=<hex HMAC of raw body>."""
    if not header or not header.startswith("sha256=") or not app_secret:
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def verify_subscription(params: dict, verify_token: str) -> str | None:
    """GET handshake: return the challenge to echo back, or None to refuse."""
    if (
        verify_token
        and params.get("hub.mode") == "subscribe"
        and hmac.compare_digest(str(params.get("hub.verify_token", "")), verify_token)
    ):
        return str(params.get("hub.challenge", ""))
    return None


def parse_messages(payload: dict) -> list[InboundMessage]:
    """Extract customer messages. Delivery/read status callbacks are ignored."""
    out: list[InboundMessage] = []
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return out
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            pnid = str((value.get("metadata") or {}).get("phone_number_id", ""))
            names = {
                c.get("wa_id"): (c.get("profile") or {}).get("name")
                for c in value.get("contacts") or []
            }
            for m in value.get("messages") or []:
                mtype = m.get("type")
                kind: Kind = "other"
                text, button_id = "", None
                if mtype == "text":
                    kind, text = "text", (m.get("text") or {}).get("body", "")
                elif mtype == "interactive":
                    inter = m.get("interactive") or {}
                    reply = inter.get("button_reply") or inter.get("list_reply") or {}
                    kind, text, button_id = "button", reply.get("title", ""), reply.get("id")
                elif mtype == "button":  # quick-reply button on a template
                    btn = m.get("button") or {}
                    kind, text, button_id = "button", btn.get("text", ""), btn.get("payload")
                try:
                    ts = int(m.get("timestamp", 0))
                except (TypeError, ValueError):
                    ts = 0
                frm = str(m.get("from", ""))
                if not frm or not m.get("id"):
                    continue
                out.append(InboundMessage(
                    phone_number_id=pnid, from_number=frm, message_id=str(m["id"]),
                    timestamp=ts, kind=kind, text=text, button_id=button_id,
                    profile_name=names.get(frm),
                ))
    return out


class Deduper:
    """Meta retries webhooks; remember recent message ids so each is handled once."""

    def __init__(self, ttl_seconds: int = 24 * 3600, max_items: int = 50_000):
        self.ttl = ttl_seconds
        self.max = max_items
        self._seen: OrderedDict[str, float] = OrderedDict()

    def first_time(self, message_id: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        while self._seen:
            oldest_id, t = next(iter(self._seen.items()))
            if now - t > self.ttl or len(self._seen) > self.max:
                self._seen.popitem(last=False)
            else:
                break
        if message_id in self._seen:
            return False
        self._seen[message_id] = now
        return True
