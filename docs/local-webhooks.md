# Testing webhooks on your own laptop (ngrok)

A webhook is the provider calling **our** URL. Paystack and Didit can't reach
`http://localhost:8000` on your laptop, so we use **ngrok**: it gives you a
temporary public HTTPS address that forwards to your laptop.

## One-time setup

1. Sign up (free) at https://ngrok.com and install it: https://ngrok.com/download
2. Copy your authtoken from the ngrok dashboard (Getting Started > Your Authtoken) and run
   `ngrok config add-authtoken <your-token>` in a terminal. (Typed in your terminal only,
   never in chat or the repo.)

## Each time

1. Start the API (terminal 1):
   ```bash
   source .venv/bin/activate          # Windows: .venv\Scripts\activate
   uvicorn app.main:app --reload --port 8000
   ```
2. Start the tunnel (terminal 2):
   ```bash
   ngrok http 8000
   ```
   ngrok prints a `Forwarding` line like `https://ab12-34-56.ngrok-free.app -> http://localhost:8000`.
3. Put that URL + the webhook path in the provider's dashboard:
   - Flutterwave (Test mode > Settings > Webhooks): `https://ab12-34-56.ngrok-free.app/webhooks/flutterwave`
     with the same secret hash as `FLUTTERWAVE_SECRET_HASH` in your `.env`
   - Didit (sandbox app): `https://ab12-34-56.ngrok-free.app/webhooks/didit`
4. Trigger an event (e.g. an admin pay-in: `POST /v1/admin/salary-payins`; Flutterwave completes it
   in about 30 seconds and calls the webhook).
5. Watch terminal 1 for `webhook_received`. ngrok's inspector at http://127.0.0.1:4040 shows
   every request and lets you **replay** one, which is a handy way to test duplicate webhooks.

Remember to switch the provider's webhook URL back to the Render URL afterwards:
each provider has only one test webhook URL, and the free ngrok URL changes every restart.
