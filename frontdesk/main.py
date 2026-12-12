"""Production entry point: `uvicorn frontdesk.main:app`.

Environment:
  WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID   Cloud API credentials
  WA_VERIFY_TOKEN, WA_APP_SECRET             webhook handshake + signature
  TENANT_MAP        "<phone_number_id>:<tenant_id>,..."  (e.g. "1234567890:demo-broker")
  ANTHROPIC_API_KEY, FRONTDESK_MODEL         the brain
  FRONTDESK_DB      SQLite path on a persistent disk
  SHEETS_WEBAPP_URL, SHEETS_TOKEN            optional Google Sheet mirror
  CRON_TOKEN        protects POST /cron/followups
  MISSED_CALL_KEY   secret in the missed-call URL (/missed-call?key=...)
  MISSED_CALL_MAP   "<virtual number>:<tenant_id>,..." (Exotel ExoPhone -> client)
"""
import logging
import os

from frontdesk.app import create_app
from frontdesk.brain import anthropic_llm
from frontdesk.desk import FrontDesk
from frontdesk.followups import run_followups
from frontdesk.missed_call import MissedCallHandler
from frontdesk.store import SheetsMirror, Store
from frontdesk.whatsapp import WhatsAppClient

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))


def parse_tenant_map(raw: str) -> dict[str, str]:
    pairs = [p.strip() for p in raw.split(",") if p.strip()]
    out = {}
    for p in pairs:
        pnid, _, tid = p.partition(":")
        if not pnid or not tid:
            raise ValueError(f"bad TENANT_MAP entry: {p!r}")
        out[pnid.strip()] = tid.strip()
    return out


def build_app():
    desk = FrontDesk.from_map(
        wa=WhatsAppClient(),
        store=Store(),
        llm=anthropic_llm(),
        pnid_to_tenant=parse_tenant_map(os.environ.get("TENANT_MAP", "")),
        mirror=SheetsMirror(),
    )
    missed = MissedCallHandler(desk, parse_tenant_map(os.environ.get("MISSED_CALL_MAP", "")))
    return create_app(handler=desk.handle, cron=lambda: run_followups(desk), missed_call=missed.handle)


app = build_app() if os.environ.get("FRONTDESK_AUTOSTART", "1") == "1" else None
