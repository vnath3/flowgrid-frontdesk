"""FastAPI app: the public webhook Meta calls.

It acknowledges fast (Meta retries slow or failed webhooks) and hands each new
customer message to `handler` in the background. The handler is where the
brain, lead card and shadow mode plug in (tickets 13-15).
"""
from __future__ import annotations

import hmac
import json
import logging
import os
from typing import Callable

from fastapi import BackgroundTasks, FastAPI, Request, Response

from frontdesk.inbound import Deduper, InboundMessage, parse_messages, verify_signature, verify_subscription

log = logging.getLogger("frontdesk")

Handler = Callable[[InboundMessage], None]


    log.info("inbound %s from ...%s (no handler)", msg.kind, msg.from_number[-4:])
    log.info("inbound %s from %s: %s", msg.kind, msg.from_number[-4:], msg.text[:60])


def create_app(
    handler: Handler = _noop,
    verify_token: str | None = None,
    app_secret: str | None = None,
    deduper: Deduper | None = None,
    cron: Callable[[], list] | None = None,
    cron_token: str | None = None,
    missed_call: Callable[[dict], str] | None = None,
    missed_call_key: str | None = None,
) -> FastAPI:
    verify_token = verify_token if verify_token is not None else os.environ.get("WA_VERIFY_TOKEN", "")
    app_secret = app_secret if app_secret is not None else os.environ.get("WA_APP_SECRET", "")
    dedupe = deduper or Deduper()
    cron_token = cron_token if cron_token is not None else os.environ.get("CRON_TOKEN", "")
    missed_call_key = missed_call_key if missed_call_key is not None else os.environ.get("MISSED_CALL_KEY", "")
    app = FastAPI(title="FlowGridLabs front desk", docs_url=None, redoc_url=None)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.get("/webhook")
    def subscribe(request: Request) -> Response:
        challenge = verify_subscription(dict(request.query_params), verify_token)
        if challenge is None:
            return Response(status_code=403)
        return Response(content=challenge, media_type="text/plain")

    @app.post("/webhook")
    async def receive(request: Request, background: BackgroundTasks) -> Response:
        raw = await request.body()
        if not verify_signature(raw, request.headers.get("x-hub-signature-256"), app_secret):
            return Response(status_code=401)
        try:
            payload = json.loads(raw)
        except ValueError:
            return Response(status_code=400)
        for msg in parse_messages(payload):
            if dedupe.first_time(msg.message_id):
                background.add_task(_safe, handler, msg)
        return Response(status_code=200)

    @app.post("/cron/followups")
    def run_cron(request: Request) -> Response:
        # Called hourly by the host's scheduler with header X-Cron-Token.
        given = request.headers.get("x-cron-token", "")
        if cron is None or not cron_token or not hmac.compare_digest(given, cron_token):
            return Response(status_code=403)
        sent = cron()
        return Response(content=json.dumps({"sent": len(sent)}), media_type="application/json")

    @app.api_route("/missed-call", methods=["GET", "POST"])
    async def missed(request: Request, background: BackgroundTasks) -> Response:
        # Exotel Passthru (async): GET with query params. Some providers POST a form.
        params = dict(request.query_params)
        given = params.pop("key", "")
        if missed_call is None or not missed_call_key or not hmac.compare_digest(given, missed_call_key):
            return Response(status_code=403)
        if request.method == "POST":
            try:
                params.update({k: str(v) for k, v in (await request.form()).items()})
            except Exception:
                pass
        background.add_task(_safe_call, missed_call, params)
        return Response(status_code=200)

    return app


def _safe_call(fn: Callable[[dict], str], params: dict) -> None:
    try:
        log.info("missed call: %s", fn(params))
    except Exception:
        log.exception("missed-call handler failed")


def _safe(handler: Handler, msg: InboundMessage) -> None:
    try:
        handler(msg)
    except Exception:  # a broken handler must never make Meta retry forever
        log.exception("handler failed for %s", msg.message_id)
