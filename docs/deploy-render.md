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
| `JWT_SECRET_KEY` | Nothing to do: Render generates it (`generateValue` in `render.yaml`). If Render asks anyway, generate one on your computer with `python -c "import secrets; print(secrets.token_urlsafe(64))"` |
| `DATABASE_URL` | Neon console > your project > **Connect** > choose the *direct* connection string (pooling **off**) |
| `DATABASE_URL_POOLED` | Same screen, with **Connection pooling** on (host contains `-pooler`) |
| `PAYSTACK_SECRET_KEY` | Paystack dashboard > **Settings** > **API Keys & Webhooks** > Test Secret Key (`sk_test_...`) |
| `PAYSTACK_PUBLIC_KEY` | Same page, Test Public Key (`pk_test_...`) |
| `FLUTTERWAVE_SECRET_KEY` | Flutterwave dashboard (Test mode) > **Settings** > **API Keys** > Secret Key (`FLWSECK_TEST-...`) |
| `FLUTTERWAVE_PUBLIC_KEY` | Same page, Public Key (`FLWPUBK_TEST-...`) |
| `FLUTTERWAVE_ENCRYPTION_KEY` | Same page, Encryption Key |
| `FLUTTERWAVE_SECRET_HASH` | A random value YOU make up (stage 5). Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`, put the same value in Flutterwave at step 5 |
| `FIXIE_URL` | Stage 7, needed for beneficiary transfers. Fixie dashboard > your proxy > **Proxy URL** (`http://fixie:...@....usefixie.com:80`). Contains a password: paste it only here. See "Payout proxy" below |
| `FLUTTERWAVE_TEST_TRANSFER_MOCK` | Preset to `success` by `render.yaml`. Set `failure` to demo failed transfers + retries; `none` leaves test transfers pending |
| `SANDBOX_TEST_NIN` | Sandbox only, optional (stage 5): `12345678901`. Lets Didit-simulated users get a salary account (see docs/decisions.md). Leave empty for a live setup |
| `DIDIT_API_KEY` | Didit Business Console > your **sandbox** application > API & Webhooks |
| `DIDIT_WORKFLOW_ID` | Didit Business Console > Workflows > your published KYC workflow > its ID |
| `DIDIT_WEBHOOK_SECRET` | Leave empty for now; filled in at step 5 |
| `BREVO_API_KEY` | Brevo > profile menu > **SMTP & API** > **API Keys** tab |
| `BREVO_SENDER_EMAIL` | The verified sender address in Brevo (Senders, Domains & Dedicated IPs > Senders) |
| `SENTRY_DSN` | Optional. sentry.io > Project > Settings > Client Keys (DSN). Leave empty to skip |

6. Click **Apply**. The first build takes 2 to 4 minutes. On start, Render runs
   `alembic upgrade head`, which creates the database tables in Neon (look for
   `Running upgrade  -> 0001_auth` in the **Logs** tab). Links in emails use Render's own
   URL automatically (`RENDER_EXTERNAL_URL`), so `PUBLIC_BASE_URL` can stay unset.

## 3. Check it works

1. In Render, open the service; copy its URL (like `https://paysplit-api-xxxx.onrender.com`).
2. Open `https://<your-url>/health` in a browser. You should see
   `{"status":"ok", ... "environment":"production" ...}`.
3. Open `https://<your-url>/docs` to see the interactive API docs.

## 4. Turn on the keep-alive ping and the scheduler (stage 8)

The free instance sleeps after 15 idle minutes, and Render's free plan has no cron jobs. One GitHub
Actions workflow does both jobs every 10 minutes: it pings `/health` and calls the scheduler tick.

1. GitHub repo > **Settings** > **Secrets and variables** > **Actions** > **Variables** tab.
2. **New repository variable**: name `PAYSPLIT_BASE_URL`, value `https://<your-url>` (no trailing slash).
3. Make a scheduler token on your laptop: `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
4. Render > your service > **Environment** > **Add Environment Variable**: `SCHEDULER_TOKEN` = that value > Save.
5. GitHub > same page > **Secrets** tab > **New repository secret**: `SCHEDULER_TOKEN` = the same value.
6. Repo > **Actions** > **Keep alive and scheduler tick** > **Run workflow**. It should go green, and the
   tick step prints a JSON list of jobs. As admin, `GET /v1/admin/scheduler/runs` shows the runs.

If the tick step says `401`, the two tokens differ. `503 scheduler_not_configured` = not set on Render yet.

## 5. Register the webhook URLs (for the morning webhook checks)

Paystack needs **no** webhook: it is only the fallback for account-name lookup, so leave its
webhook URL empty.

1. **Didit** (sandbox application): API & Webhooks > add webhook URL
   `https://<your-url>/webhooks/didit`. Copy the webhook **secret** it shows.
2. Render > your service > **Environment** > set `DIDIT_WEBHOOK_SECRET` to that secret >
   **Save, rebuild and deploy**.
3. **Flutterwave** (stage 5: this is what confirms salary pay-ins). Switch the dashboard to
   **Test mode** first, then **Settings** > **Webhooks**:
   - **URL**: `https://<your-url>/webhooks/flutterwave`
   - **Secret hash**: the same random value you put in Render's `FLUTTERWAVE_SECRET_HASH`
     (generate it once, paste it in both places; never commit it).
   - Tick all the boxes (including **webhook retries**: Flutterwave retries 3 times, 30 minutes
     apart, if we don't answer 200) > **Save**.
   Flutterwave sends the secret hash back in a `verif-hash` header on every webhook; PaySplit
   refuses anything without it (`401`), answers `503` if `FLUTTERWAVE_SECRET_HASH` isn't set (so
   Flutterwave retries), and re-checks every payment with Flutterwave's verify API before crediting.
   Check: as admin, `POST /v1/admin/salary-payins` for a verified user with a salary account; within
   about 30 seconds the payment should show `"status": "confirmed"` and `"confirmed_by": "webhook"`
   in `GET /v1/admin/salary-payins`. If it stays `pending`, `POST /v1/admin/salary-payins/{id}/check`
   credits it from Flutterwave's records (and tells us the webhook isn't arriving).

Then run the checks listed in `docs/stage-0-risk-check.md` ("Webhook checks left for the morning").

## Payout proxy: Fixie + Flutterwave IP whitelisting (stage 7, needed for transfers)

Flutterwave only accepts **transfer** calls from IP addresses you whitelist, and Render's free
plan has no fixed outgoing IP (only shared /24 ranges). So PaySplit sends **only** Flutterwave
transfer-create and transfer-status calls through Fixie, a proxy with two fixed IPs. Everything
else (banks, name lookups, virtual accounts, pay-ins) goes direct. Fixie's free plan allows
**500 requests a month**: each payout normally uses 2 (send + confirm), plus a status check now
and then if no webhook arrives. If `FIXIE_URL` is missing, transfers fail with
`proxy_not_configured` (visible on the payout) and are never sent direct.

1. Sign up at https://usefixie.com (free plan; confirm it asks for no card). Create a proxy.
2. On the Fixie dashboard, copy:
   - the **Proxy URL** (`http://fixie:<password>@<name>.usefixie.com:80`), and
   - the two **outbound IP addresses**.
3. Render > your service > **Environment** > add `FIXIE_URL` = the Proxy URL > **Save, rebuild
   and deploy**. (If the service already exists, `render.yaml` won't prompt for new variables:
   add them here by hand. Also add `FLUTTERWAVE_TEST_TRANSFER_MOCK` = `success`.)
4. Flutterwave dashboard (Test mode) > **Settings** > **Whitelisted IP addresses** (some
   dashboards put it under API Keys or Security): turn whitelisting on and add **both** Fixie IPs.
   You can remove the Render IPs if you added them earlier; they are no longer used.
5. Check: log in as admin and call `GET /v1/admin/payouts/setup`. Expect
   `"transfer_proxy_configured": true` and `"transfer_route": "fixie_proxy"`. It never shows the URL.
6. Live transfer check: follow "Check it on Render" in [`docs/payouts.md`](payouts.md): an admin
   pay-in, then watch the beneficiary payout go `pending` -> `success` within about 2 minutes.

**Payouts through the v4 sandbox instead** (only if v3 transfers stay blocked): add
`FLUTTERWAVE_V4_CLIENT_ID`, `FLUTTERWAVE_V4_CLIENT_SECRET` (v4 sandbox dashboard > API
Credentials), `FLUTTERWAVE_V4_SECRET_HASH` (a random value; type the same one in the v4 sandbox's
webhook settings, with URL `https://<your-service>.onrender.com/webhooks/flutterwave`), then set
`FLUTTERWAVE_PAYOUT_API=v4`. If the v4 sandbox whitelists IPs, add both Fixie IPs there too.
`GET /v1/admin/payouts/setup` then shows `"payout_api": "v4"`.

If a payout shows `ip_not_whitelisted`, step 4 is missing an IP. If it shows
`proxy_or_network_unreachable`, check the Fixie URL (or the monthly limit: Fixie answers `407`
when it is used up and emails you at 75%).

## Good to know

- Every push to `main` redeploys automatically.
- Logs: Render > service > **Logs**. They are JSON lines and never contain keys or personal data.
- Render's free plan has no SMTP, no cron jobs and no pre-deploy step; the code is designed around that.


## 6. Create your admin account (stage 1)

Render's free plan has no shell, so run the admin script **from your computer**, pointed at Neon:

1. In VS Code's terminal, in the repo folder, with the virtual environment active.
2. Make sure your `.env` has `DATABASE_URL` and `DATABASE_URL_POOLED` set to your Neon strings.
3. Run:
   ```bash
   python scripts/create_admin.py --email <an address you can read> --first-name <you> --last-name <you>
   ```
   Type the password twice when asked (it's hidden). It must have 8+ characters with an
   uppercase letter, a lowercase letter and a number.
4. Test it: `POST https://<your-url>/v1/admin/auth/login` from `/docs`.

## 7. Morning auth checks on the deployed API (stage 1)

1. `/docs` > `POST /v1/auth/signup` with an email you can read. The verification email
   should arrive within a minute. **Check spam too**, and tell Claude whether it was in the
   inbox, in spam, or missing (missing → we switch to Mailtrap).
2. Click the link in the email: you should see `{"message":"Email verified. You can now sign in."}`.
3. `POST /v1/auth/login`, then click **Authorize** in `/docs`, paste the `access_token`, and call `GET /v1/me`.
4. Client IP check (rate limiting relies on it). Run this from your computer:
   ```bash
   curl -s -X POST https://<your-url>/v1/auth/login -H 'Content-Type: application/json' \
     -H 'X-Forwarded-For: 1.2.3.4' -d '{"email":"<your email>","password":"<your password>"}'
   ```
   then call `GET /v1/auth/sessions` with the new access token. If the newest session shows
   `"ip_address": "1.2.3.4"`, clients can fake their IP: in Render > Environment add
   `CLIENT_IP_HEADER` = `CF-Connecting-IP` and redeploy. Then repeat the call with
   `-H 'CF-Connecting-IP: 5.6.7.8'` instead: the session must show your **real** IP, not
   `5.6.7.8` (that proves the edge overwrites the header). If it shows `5.6.7.8`, remove
   `CLIENT_IP_HEADER` again and tell Claude.
