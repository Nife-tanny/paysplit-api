# Deploying to Render (step by step)

Time needed: about 15 minutes. You need: the GitHub repo, a Render account
(sign in with GitHub), and your sandbox keys. You will paste keys **only into
Render's dashboard**, never into chat or a file in the repo.

## 1. Merge the stage 0 pull request

GitHub > Pull requests > "Stage 0" > **Merge**. Render deploys from `main`.

## 2. Create the service from the Blueprint

1. Go to https://dashboard.render.com and sign in with GitHub.
2. Click **New +** (top right) > **Blueprint**.
3. Connect your GitHub account if asked, then pick **Nife-tanny/paysplit-api**.
   (If the repo isn't listed: "Configure account" > give Render access to it.)
4. Render reads `render.yaml` and shows one service: `paysplit-api` (Free, Frankfurt).
5. Render now asks for every variable marked `sync: false`. Fill them in:

| Variable | Where to find it |
|----------|------------------|
| `DATABASE_URL` | Neon console > your project > **Connect** > choose the *direct* connection string (pooling **off**) |
| `DATABASE_URL_POOLED` | Same screen, with **Connection pooling** on (host contains `-pooler`) |
| `PAYSTACK_SECRET_KEY` | Paystack dashboard > **Settings** > **API Keys & Webhooks** > Test Secret Key (`sk_test_...`) |
| `PAYSTACK_PUBLIC_KEY` | Same page, Test Public Key (`pk_test_...`) |
| `FLUTTERWAVE_SECRET_KEY` | Flutterwave dashboard (Test mode) > **Settings** > **API Keys** > Secret Key (`FLWSECK_TEST-...`) |
| `FLUTTERWAVE_PUBLIC_KEY` | Same page, Public Key (`FLWPUBK_TEST-...`) |
| `FLUTTERWAVE_ENCRYPTION_KEY` | Same page, Encryption Key |
| `DIDIT_API_KEY` | Didit Business Console > your **sandbox** application > API & Webhooks |
| `DIDIT_WORKFLOW_ID` | Didit Business Console > Workflows > your published KYC workflow > its ID |
| `DIDIT_WEBHOOK_SECRET` | Leave empty for now; filled in at step 5 |
| `BREVO_API_KEY` | Brevo > profile menu > **SMTP & API** > **API Keys** tab |
| `BREVO_SENDER_EMAIL` | The verified sender address in Brevo (Senders, Domains & Dedicated IPs > Senders) |
| `SENTRY_DSN` | Optional. sentry.io > Project > Settings > Client Keys (DSN). Leave empty to skip |

6. Click **Apply**. The first build takes 2 to 4 minutes.

## 3. Check it works

1. In Render, open the service; copy its URL (like `https://paysplit-api-xxxx.onrender.com`).
2. Open `https://<your-url>/health` in a browser. You should see
   `{"status":"ok", ... "environment":"production" ...}`.
3. Open `https://<your-url>/docs` to see the interactive API docs.

## 4. Turn on the keep-alive ping

The free instance sleeps after 15 idle minutes. A GitHub Actions job pings it every 10 minutes.

1. GitHub repo > **Settings** > **Secrets and variables** > **Actions** > **Variables** tab.
2. **New repository variable**: name `PAYSPLIT_BASE_URL`, value `https://<your-url>` (no trailing slash).
3. Repo > **Actions** > **Keep alive** > **Run workflow** to test it once. It should go green.

## 5. Register the webhook URLs (for the morning webhook checks)

1. **Paystack** (make sure the dashboard is in **Test mode**): Settings > API Keys & Webhooks >
   **Test Webhook URL** = `https://<your-url>/webhooks/paystack` > Save.
2. **Didit** (sandbox application): API & Webhooks > add webhook URL
   `https://<your-url>/webhooks/didit`. Copy the webhook **secret** it shows.
3. Render > your service > **Environment** > set `DIDIT_WEBHOOK_SECRET` to that secret >
   **Save, rebuild and deploy**.

Then run the checks listed in `docs/stage-0-risk-check.md` ("Webhook checks left for the morning").

## Whitelist Render's IPs in Flutterwave (needed for payouts)

Render > your service > **Connect** (top right) > **Outbound** tab shows the IPs this service
uses for outgoing calls. Add every one to Flutterwave's whitelist: full steps in
`docs/stage-0-risk-check.md` ("Needs Nife: turn on IP whitelisting").

## Good to know

- Every push to `main` redeploys automatically.
- Logs: Render > service > **Logs**. They are JSON lines and never contain keys or personal data.
- Render's free plan has no SMTP, no cron jobs and no pre-deploy step; the code is designed around that.
