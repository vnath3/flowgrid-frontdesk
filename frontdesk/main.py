"""Production entry point: `uvicorn frontdesk.main:app`.

Environment:
  WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID   Cloud API credentials
  WA_VERIFY_TOKEN, WA_APP_SECRET             webhook handshake + signature
  TENANT_MAP        "<phone_number_id>:<tenant_id>,..."  (e.g. "1234567890:demo-broker")
  ANTHROPIC_API_KEY, FRONTDESK_MODEL         the brain
  FRONTDESK_DB      SQLite path on a persistent disk
  SHEETS_WEBAPP_URL, SHEETS_TOKEN            optional Google Sheet mirror
  CRON_TOKEN        protects POST /cron/followups (hourly: follow-ups + data retention)
  RETENTION_DAYS    delete messages, drafts and idle conversations older than this (default 90)
  MISSED_CALL_KEY   secret in the missed-call URL (/missed-call?key=...)
  MISSED_CALL_MAP   "<virtual number>:<tenant_id>,..." (Exotel ExoPhone -> client)
  OWNER_OVERRIDE    "<tenant_id>:91XXXXXXXXXX,..." replaces a tenant's owner number, e.g. to
                    run a dry run with your own phone as the owner. Remove it to go live.
  MODE_OVERRIDE     "<tenant_id>:auto|shadow,..." runs a tenant in another mode without editing
                    its file, e.g. "vardhaman:auto" to test replies that skip owner approval.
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


def apply_owner_overrides(desk: FrontDesk, raw: str) -> None:
    """OWNER_OVERRIDE: point a tenant's owner alerts at another number (testing / dry runs)."""
    for tenant_id, number in parse_tenant_map(raw).items():
        hits = [c for c in desk.tenants.values() if c.tenant.id == tenant_id]
        if not hits:
            raise ValueError(f"OWNER_OVERRIDE names unknown tenant {tenant_id!r}")
        for ctx in hits:
            ctx.tenant = type(ctx.tenant).model_validate({**ctx.tenant.model_dump(), "owner_whatsapp": number})
            logging.getLogger("frontdesk").warning("owner of %s overridden to ...%s", tenant_id, number[-4:])


def apply_mode_overrides(desk: FrontDesk, raw: str) -> None:
    """MODE_OVERRIDE: switch a tenant between shadow and auto mode (testing / gradual rollout)."""
    for tenant_id, mode in parse_tenant_map(raw).items():
        if mode not in ("shadow", "auto"):
            raise ValueError(f"MODE_OVERRIDE for {tenant_id!r} must be 'shadow' or 'auto', not {mode!r}")
        hits = [c for c in desk.tenants.values() if c.tenant.id == tenant_id]
        if not hits:
            raise ValueError(f"MODE_OVERRIDE names unknown tenant {tenant_id!r}")
        for ctx in hits:
            ctx.tenant = ctx.tenant.model_copy(update={"mode": mode})
            logging.getLogger("frontdesk").warning("mode of %s overridden to %s", tenant_id, mode)


def build_app():
    desk = FrontDesk.from_map(
        wa=WhatsAppClient(),
        store=Store(),
        llm=anthropic_llm(),
        pnid_to_tenant=parse_tenant_map(os.environ.get("TENANT_MAP", "")),
        mirror=SheetsMirror(),
    )
    apply_owner_overrides(desk, os.environ.get("OWNER_OVERRIDE", ""))
    apply_mode_overrides(desk, os.environ.get("MODE_OVERRIDE", ""))
    missed = MissedCallHandler(desk, parse_tenant_map(os.environ.get("MISSED_CALL_MAP", "")))
    retention_days = float(os.environ.get("RETENTION_DAYS", "90"))

    def cron() -> list:
        sent = run_followups(desk)
        purged = desk.store.purge_older_than(retention_days)
        if any(purged.values()):
            logging.getLogger("frontdesk").info("retention: deleted %s", purged)
        return sent

    return create_app(handler=desk.handle, cron=cron, missed_call=missed.handle)


app = build_app() if os.environ.get("FRONTDESK_AUTOSTART", "1") == "1" else None
