# flowgrid-frontdesk

FlowGridLabs AI front office. A customer messages a business on WhatsApp. The AI answers only from that business's facts and FAQ and asks the screening questions. The owner gets a hot/warm/cold lead card and approves each reply (shadow mode) before it goes out.

Status: v0 built and tested (108 tests). Not deployed yet: see ticket #18 in Notion ("Execution tickets: to first revenue").

## How a message flows

```
Customer ─WhatsApp─► POST /webhook ──► signature check ─► de-dupe ─► FrontDesk.handle
                                                                        │
             handoff keyword / media / already handed off ◄─────────────┤
             → fixed safe reply + "please call" card to owner           │
               with a [Hand back to AI] button                          │
                                                                        ▼
                                                    brain.decide (1 LLM call, forced tool)
                                                    + code guards: prices, promises, "I'm human"
                                                                        │
                                       shadow: owner gets draft [Send] [Edit] [Skip]
                                               (failed sends are reported; drafts the owner
                                                missed are re-sent when they next write)
                                       auto:   reply goes to the customer
                                                                        │
                                       lead card to owner (first message, then when hot)
```

## Layout

| Path | What |
|---|---|
| `verticals/*.json` | One file per line of business: questions (EN/HI/MR), scoring, card fields, follow-ups, hard rules, handoff keywords |
| `tenants/*.json` | One file per client: facts, FAQ, owner number, `mode` (always start in `shadow`) |
| `frontdesk/config.py` | Schema + validation for both |
| `frontdesk/whatsapp.py` | Cloud API sender (Graph API v26.0); never raises |
| `frontdesk/inbound.py` | Webhook parsing, signature check, de-duplication |
| `frontdesk/brain.py` | Prompt, structured LLM call, code-level guards |
| `frontdesk/leads.py` | Scoring + lead card |
| `frontdesk/desk.py` | Orchestration: customer flow, owner buttons, 24-hour-window fallback |
| `frontdesk/followups.py` | No-reply nudge job |
| `frontdesk/missed_call.py` | Missed call → WhatsApp template + owner alert |
| `frontdesk/store.py` | SQLite state + Google Sheet mirror |
| `apps-script/Code.gs` | The Sheet side of the mirror |

## Add a client

1. Copy `tenants/demo-broker.json` → `tenants/<client>.json`. Fill in real facts and FAQ, set `owner_whatsapp` (91XXXXXXXXXX), and keep `"mode": "shadow"`.
2. Add `<phone_number_id>:<client>` to `TENANT_MAP`.
3. Run `pytest`. The config tests validate every tenant file.

## Run

```bash
pip install -r requirements.txt
pytest -q
uvicorn frontdesk.main:app --port 8000
```

Environment variables are listed at the top of `frontdesk/main.py`. Run `POST /cron/followups` (header `X-Cron-Token`) every hour.

## WhatsApp setup (Meta)

- Webhook URL: `https://<host>/webhook`, verify token = `WA_VERIFY_TOKEN`, subscribe to `messages`.
- Approve a Utility template `owner_lead_alert` with one parameter (business name). It's used when the owner hasn't messaged the number in 24 hours.
- Approve a Utility template `missed_call_reply` with one parameter (business name), ideally with a quick-reply button such as "Yes, tell me more". An ordinary phone call doesn't open WhatsApp's 24-hour window, so missed-call replies must be templates.
- The host must be always on (no cold starts): Meta retries slow webhooks.

## Customer data

The owner can send `forget 91XXXXXXXXXX` to delete a customer. Customers who send STOP are deleted and
not messaged again until they write. Data older than `RETENTION_DAYS` (default 90) is purged by the
hourly cron. Details: `docs/SETUP_LOG.md`, "Customer data and privacy".

## Missed calls (Exotel)

Missed-call flow: Passthru applet (async) first, then Hangup. Passthru URL:
`https://<host>/missed-call?key=<MISSED_CALL_KEY>`. Map each ExoPhone to a client in `MISSED_CALL_MAP`.
The caller gets the `missed_call_reply` template at most once every 6 hours, and the owner gets a "please call back" alert.
