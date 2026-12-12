# Setup log: first live deploy (2026-12-12)

What we did, in order, to get flowgrid-frontdesk running on Railway with a Meta WhatsApp
test number, and the problems we hit on the way. Everything was done from a phone browser.
Use this as the runbook for the next client; `docs/DEPLOY.md` is the short version.

No secrets are written here. Tokens and keys live only in Railway → Variables.

## Result

- Server live at `https://flowgrid-frontdesk-production.up.railway.app` (`/health` → `{"ok": true}`).
- Meta test number connected; webhook verified.
- Full shadow-mode conversation tested: customer phone → AI draft to owner phone → owner taps
  Send → customer gets the reply; hot lead card arrived with every field filled.

## 1. Railway: project and service

1. Log in to railway.com with GitHub.
2. **New → Deploy from GitHub repo → `vnath3/flowgrid-frontdesk`.** Railway finds the
   `Dockerfile` and builds it. (If the repo isn't listed: **Configure GitHub App** and grant it.)
3. The service shows **Online**. It runs `uvicorn` on the port Railway gives it (8080).

## 2. Railway: volume (persistent disk)

SQLite lives at `/data/frontdesk.db` (set in the Dockerfile), so `/data` must be a volume or
every redeploy wipes all conversations.

- Mobile view hides the option. Turn on the browser's **Desktop site**, then on the project
  canvas **+ Create → Volume**, attach it to `flowgrid-frontdesk`, mount path **`/data`**.
- Tap **Deploy** in the "Apply N changes" bar. Changes in Railway are staged until you do.

## 3. Railway: variables

Service → **Variables** → **+ New Variable**. All of these were set:

| Variable | Where the value comes from |
|---|---|
| `ANTHROPIC_API_KEY` | platform.claude.com → API keys. In "Connect to the Claude API", choose **Somewhere else (Use an API key)**. Account needs billing credit. |
| `WA_VERIFY_TOKEN` | Any long random string you make up. Meta asks for the same value in step 6. |
| `CRON_TOKEN` | Another long random string (protects `POST /cron/followups`). |
| `WHATSAPP_PHONE_NUMBER_ID` | Meta → WhatsApp → API Setup → "Phone number ID" under the test number. |
| `WHATSAPP_TOKEN` | Same page → **Generate** (API token). **The test token expires after 24 hours**; see "Open items". |
| `WA_APP_SECRET` | Meta app → **App settings → Basic → App secret → Show**. On a phone, copying is fiddly: screenshot it, use Google Lens "select text", paste, delete the screenshot. Without it every webhook is rejected (401). |
| `TENANT_MAP` | `<phone number id>:vardhaman` |
| `OWNER_OVERRIDE` | `vardhaman:91XXXXXXXXXX` (your own phone) so drafts go to you, not the real owner. Format is exactly tenant id, colon, 91 + 10 digits. Remove to go live. |
| `MODE_OVERRIDE` | Optional. `vardhaman:auto` to test without owner approval (see step 8). |

## 4. Railway: public domain

Service → **Settings → Networking → Public Networking → Generate Domain**. Railway gives a
free `*.up.railway.app` address; no domain purchase needed. Check `https://<domain>/health`.

## 5. Meta: developer app with WhatsApp

1. Open **developers.facebook.com** in a **private tab**, typed by hand. Tapping a link
   opens the Meta Business Suite app instead (turn off "Open supported links" for that app
   in Android settings if it keeps happening). Use **Desktop site**.
2. **My Apps → Create App**, name `FlowGrid Frontdesk`, use case **Connect with customers
   through WhatsApp**, business portfolio **FlowGridLabs** (not a client's portfolio).
3. You land on **Use cases → Customize → Set up and send messages**. Meta has created a free
   **test number** (+1 555 …) with a Phone number ID.

## 6. Meta: webhook

Same area → **Webhooks** card (or WhatsApp → Configuration):

- Callback URL: `https://<domain>/webhook`
- Verify token: the `WA_VERIFY_TOKEN` value
- **Verify and save** → "Callback URL and verify token validated".
- Meta then auto-subscribes the app to many fields (messages, account_update, security…).
  Only **messages** matters; the server ignores the rest.

## 7. Meta: test recipients (the step that cost the most time)

The test number can only message **up to 5 verified phones**. Anything else fails with
`131030: Recipient phone number not in allowed list`.

- **Use cases → Customize → Set up and send messages → Send to → Manage recipients → Add
  phone number** (India +91), confirm with the WhatsApp code.
- Add **both** the owner phone and the customer phone.
- The owner phone must also send any message (e.g. "hi") to the test number first, which
  opens WhatsApp's 24-hour window so the bot may message it.

This limit disappears with a real business number (see "Going live").

## 8. Testing

Both phones message **the test number**, never each other.

**Shadow mode (default):**
1. Owner phone sends "hi" to the test number.
2. Customer phone sends e.g. "Hi, need tuition for class 9 CBSE".
3. Owner phone gets a draft with **Send / Edit / Skip** and a lead card. Send → customer gets
   the reply and the owner sees "✅ Sent."; a refused send shows "❌ Not sent … <reason>".

**Auto mode (no approval):** set `MODE_OVERRIDE=vardhaman:auto` in Railway and redeploy.
The logs show `mode of vardhaman overridden to auto`. Customer messages now get the AI reply
directly; the owner still gets lead cards and every handoff ("discount", "call me", voice
notes, unsure answers). Remove the variable to go back to shadow.

## 9. Problems we hit and their fixes

| Symptom | Cause | Fix |
|---|---|---|
| Can't find "Add volume" | Railway mobile layout | Browser **Desktop site** → **+ Create → Volume** |
| `OWNER_OVERRIDE` had no effect | Railway was still running the build from before PR 3 was merged | Merge, wait for the new deployment, check logs for `owner of vardhaman overridden to ...XXXX` |
| Blue ticks but no reply | Server worked; Meta refused the sends | Read Railway logs (Deployments → View logs, or export JSON) |
| `131030 … not in allowed list` | Phone not a verified test recipient | Step 7 |
| Draft said "free demo class" | Coaching vertical's own wording | PR 5: "free" only if the client's facts say so |

How to read logs: Railway → service → **Deployments** → active deployment → **View logs**.
Since PR 4 every inbound message, the AI's decision and every failed send (with Meta's error
code) is logged, with phone numbers cut to the last 4 digits.

## 10. Code changes made along the way

| PR | What |
|---|---|
| #2 | Owner loop: real send failures reported, missed drafts re-sent, follow-ups respect shadow mode, "Hand back to AI", Edit expires after 10 min |
| #3 | `OWNER_OVERRIDE` env |
| #4 | Logging of inbound messages, decisions and failed sends |
| #5 | No "free demo" unless the facts say so; `MODE_OVERRIDE` env; this document |
| #6 | Customer data controls: owner `forget <number>`, customer STOP/START, `RETENTION_DAYS` purge, no customer text in logs |

## Customer data and privacy

Where data lives: one SQLite file on the Railway volume, `/data/frontdesk.db`.

| Table | What it holds |
|---|---|
| `conversations` | Per customer: language, extracted fields (name, budget, ...), recent chat history, handoff flag |
| `messages` | Every message in and out, with time |
| `pending` | Drafts waiting for (or decided by) the owner |
| `followups_sent` | Which follow-ups a customer already got |
| `opted_out` | Only the numbers that sent STOP, so they aren't messaged again |

The Google Sheet mirror (if `SHEETS_WEBAPP_URL` is set) holds a copy of leads; delete rows there by hand.
Railway logs hold the last 4 digits of numbers, the action taken, and send errors, never message text.

- **Delete one customer:** the owner (or `OWNER_OVERRIDE` phone) sends `forget 91XXXXXXXXXX` to the
  business number. Everything above for that number is deleted; if they write again they start fresh.
- **Customer opt-out:** a customer who sends `STOP` (or `unsubscribe`, `बंद`, `बंद करो`) gets one
  confirmation, their data is deleted, the owner is told, and they get no follow-ups or missed-call
  templates. `START`, or any new message from them, opts them back in.
- **Retention:** each run of `/cron/followups` deletes messages, drafts and idle conversations older
  than `RETENTION_DAYS` (default 90). Needs the hourly cron (open item 2).

## Open items

1. **Permanent WhatsApp token.** Meta Business settings → Users → System users → add one
   (Admin) → assign the app and the WhatsApp account → Generate token with
   `whatsapp_business_messaging` and `whatsapp_business_management`, expiry **Never** →
   replace `WHATSAPP_TOKEN`.
2. **Hourly follow-ups.** cron-job.org (free): `POST https://<domain>/cron/followups`, header
   `X-Cron-Token: <CRON_TOKEN>`, every hour.
3. **Rushabh Sir confirms** facts in `tenants/vardhaman.json`: owner number, timings, address,
   fee policy, whether the demo class is free.
4. **Message templates** `owner_lead_alert` and `missed_call_reply` submitted in Meta
   (needed outside the 24-hour window and for missed calls).

## Going live with real customers

1. A real business number (new SIM/virtual number, or the client's WhatsApp Business number
   via Meta's coexistence option) added in Meta → new `WHATSAPP_PHONE_NUMBER_ID`, update
   `TENANT_MAP`.
2. Meta **Business Verification** for the FlowGridLabs portfolio, and a **payment method**
   (replies within 24 hours of the customer's message are free; templates are charged).
3. Permanent token (open item 1).
4. Remove `OWNER_OVERRIDE` so drafts go to the real owner; keep shadow mode until the owner
   sends about 95% of drafts unedited for two weeks.
