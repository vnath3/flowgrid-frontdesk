# flowgrid-frontdesk

FlowGridLabs AI front office. A customer messages a business on WhatsApp. The AI answers only from that business's facts and FAQ and asks the screening questions. The owner gets a hot/warm/cold lead card and approves each reply (shadow mode) before it goes out.

Status: v0 built and tested (87 tests). Not deployed yet: see ticket #18 in Notion ("Execution tickets: to first revenue").

## How a message flows

```
Customer ─WhatsApp─► POST /webhook ──► signature check ─► de-dupe ─► FrontDesk.handle
                                                                        │
             handoff keyword / media / already handed off ◄─────────────┤
             → fixed safe reply + "please call" card to owner           │
                                                                        ▼
                                                    brain.decide (1 LLM call, forced tool)
                                                    + code guards: prices, promises, "I'm human"
                                                                        │
                                       shadow: owner gets draft [Send] [Edit] [Skip]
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
- The host must be always on (no cold starts): Meta retries slow webhooks.
