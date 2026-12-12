# Deploy (ticket #18)

## Host requirements

- **Always on.** Meta retries webhooks that are slow or fail, and a free tier that sleeps (30+ s cold start) causes duplicate deliveries and late replies.
- **A persistent disk** mounted at `/data`. SQLite lives there (`FRONTDESK_DB=/data/frontdesk.db`).
- **One instance, one worker.** De-duplication and the owner's "Edit" state live in memory.

Recommended: **Railway Hobby** (always-on, volumes, deploys this Dockerfile straight from GitHub). Render Starter or a Fly.io machine with a volume work too.

## Steps (Railway)

1. New project → Deploy from GitHub repo → `vnath3/flowgrid-frontdesk` (branch `main`).
2. Add a **Volume** mounted at `/data`.
3. Variables (Settings → Variables):

| Variable | Value |
|---|---|
| `WHATSAPP_TOKEN` | System-user permanent token (Meta Business settings), not the 24 h test token |
| `WHATSAPP_PHONE_NUMBER_ID` | From WhatsApp → API setup |
| `WA_VERIFY_TOKEN` | Any long random string; enter the same value in Meta's webhook settings |
| `WA_APP_SECRET` | Meta app → Settings → Basic → App secret |
| `TENANT_MAP` | `<phone_number_id>:<tenant_id>`, e.g. `1234567890:vardhaman` |
| `ANTHROPIC_API_KEY` | From console.anthropic.com |
| `FRONTDESK_MODEL` | Optional; default `claude-haiku-5-5` |
| `CRON_TOKEN` | Long random string |
| `OWNER_OVERRIDE` | Dry runs only: `<tenant_id>:91XXXXXXXXXX` sends that tenant's owner alerts and drafts to your phone. Remove to go live |
| `RETENTION_DAYS` | Optional, default 90: chat data older than this is deleted on each `/cron/followups` run |
| `MODE_OVERRIDE` | Optional: `<tenant_id>:auto` runs that tenant without owner approval (or `:shadow`). Full walkthrough: `docs/SETUP_LOG.md` |
| `MISSED_CALL_KEY`, `MISSED_CALL_MAP` | Only once Exotel is set up |
| `SHEETS_WEBAPP_URL`, `SHEETS_TOKEN` | Optional Google Sheet mirror (`apps-script/Code.gs`) |

4. Generate a public domain. Check `https://<domain>/health` returns `{"ok": true}`.
5. Meta app → WhatsApp → Configuration → Webhook: callback `https://<domain>/webhook`, verify token = `WA_VERIFY_TOKEN` → Verify and save → subscribe to **messages**.
6. Hourly follow-ups: a free cron service (e.g. cron-job.org) runs `POST https://<domain>/cron/followups` with header `X-Cron-Token: <CRON_TOKEN>`.
7. Smoke test: from your own phone, message the business number "Hi". The owner number gets a draft with Send / Edit / Skip buttons.

## Rollback

Railway → Deployments → redeploy the previous build. The volume (all conversations) isn't touched.
