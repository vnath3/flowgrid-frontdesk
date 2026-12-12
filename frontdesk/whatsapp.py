"""WhatsApp Cloud API sender.

Rewritten from chickgrid/app/dispatch.py: same Graph API call shape, but
generic (text, buttons, templates, read receipts), with no database or Slack
coupling.

Contract: send methods NEVER raise. They return a SendResult, so a failed send
can be logged and retried without crashing the webhook that triggered it.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import httpx

GRAPH_VERSION = os.environ.get("WA_GRAPH_VERSION", "v26.0")
log = logging.getLogger("frontdesk.whatsapp")
TIMEOUT_SECONDS = float(os.environ.get("WA_TIMEOUT_SECONDS", "10"))

# Limits from the Cloud API reference for interactive/text messages.
TEXT_MAX = 4096
BUTTON_BODY_MAX = 1024
BUTTON_TITLE_MAX = 20
BUTTON_ID_MAX = 256
MAX_BUTTONS = 3


@dataclass(frozen=True)
class SendResult:
    ok: bool
    message_id: str | None = None
    status_code: int | None = None
    error: str | None = None


class WhatsAppClient:
    def __init__(
        self,
        token: str | None = None,
        phone_number_id: str | None = None,
        graph_version: str = GRAPH_VERSION,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.token = token if token is not None else os.environ.get("WHATSAPP_TOKEN", "")
        self.phone_number_id = (
            phone_number_id if phone_number_id is not None
            else os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
        )
        self.url = f"https://graph.facebook.com/{graph_version}/{self.phone_number_id}/messages"
        self._client = httpx.Client(timeout=TIMEOUT_SECONDS, transport=transport)

    # ---- public API -------------------------------------------------------

    def send_text(self, to: str, body: str, reply_to: str | None = None) -> SendResult:
        if not body.strip():
            return SendResult(ok=False, error="empty message body")
        if len(body) > TEXT_MAX:
            return SendResult(ok=False, error=f"body longer than {TEXT_MAX} characters")
        payload: dict = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"body": body, "preview_url": False},
        }
        if reply_to:
            payload["context"] = {"message_id": reply_to}
        return self._post(payload)

    def send_buttons(self, to: str, body: str, buttons: list[tuple[str, str]]) -> SendResult:
        """Reply buttons: a list of (id, title). Max 3, title max 20 characters."""
        if not 1 <= len(buttons) <= MAX_BUTTONS:
            return SendResult(ok=False, error=f"need 1-{MAX_BUTTONS} buttons")
        if not body.strip() or len(body) > BUTTON_BODY_MAX:
            return SendResult(ok=False, error=f"button body must be 1-{BUTTON_BODY_MAX} characters")
        for bid, title in buttons:
            if not title or len(title) > BUTTON_TITLE_MAX:
                return SendResult(ok=False, error=f"button title '{title}' must be 1-{BUTTON_TITLE_MAX} characters")
            if not bid or len(bid) > BUTTON_ID_MAX:
                return SendResult(ok=False, error="button id must be 1-256 characters")
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": bid, "title": title}}
                        for bid, title in buttons
                    ]
                },
            },
        }
        return self._post(payload)

    def send_template(
        self, to: str, name: str, language: str = "en", body_params: list[str] | None = None
    ) -> SendResult:
        """Approved template. Needed to message someone outside the 24-hour window."""
        template: dict = {"name": name, "language": {"code": language}}
        if body_params:
            template["components"] = [{
                "type": "body",
                "parameters": [{"type": "text", "text": p} for p in body_params],
            }]
        payload = {"messaging_product": "whatsapp", "to": to, "type": "template", "template": template}
        return self._post(payload)

    def mark_read(self, message_id: str) -> SendResult:
        payload = {"messaging_product": "whatsapp", "status": "read", "message_id": message_id}
        return self._post(payload)

    # ---- internals --------------------------------------------------------

    def _post(self, payload: dict) -> SendResult:
        res = self._post_raw(payload)
        if not res.ok:
            to = str(payload.get("to") or "")
            log.error("WhatsApp %s to ...%s failed: %s", payload.get("type") or payload.get("status"), to[-4:], res.error)
        return res

    def _post_raw(self, payload: dict) -> SendResult:
        if not self.token or not self.phone_number_id:
            return SendResult(ok=False, error="WhatsApp is not configured (token or phone number id missing)")
        try:
            resp = self._client.post(
                self.url,
                json=payload,
                headers={"Authorization": f"Bearer {self.token}"},
            )
        except httpx.HTTPError as exc:
            return SendResult(ok=False, error=f"network error: {exc.__class__.__name__}")
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400:
            err = (data.get("error") or {}) if isinstance(data, dict) else {}
            msg = err.get("message") or resp.text[:200]
            code = err.get("code")
            return SendResult(ok=False, status_code=resp.status_code,
                              error=f"{code}: {msg}" if code else msg)
        mid = None
        if isinstance(data, dict) and data.get("messages"):
            mid = data["messages"][0].get("id")
        return SendResult(ok=True, message_id=mid, status_code=resp.status_code)
