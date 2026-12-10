# Draft: live payout status (for the README and the writeup)

Use this only if neither Flutterwave route can send a test transfer by the Dec 10 freeze (Nife's
fallback decision, Dec 9). Part A can go into the README as is. Part B is facts and an outline for
Nife's writeup, to be written in Nife's own words.

## A. README section (paste under "Known limitations")

### Live transfers to beneficiaries

Everything up to the transfer runs live against real sandboxes: Didit verification, the
Flutterwave salary account, a real test pay-in, the split, and the account-name lookup for the
beneficiary. The transfer itself is sent to Flutterwave and refused. On Dec 9, 2026, Flutterwave's
test account answered:

```
POST https://api.flutterwave.com/v3/transfers
HTTP 400
{"status": "error", "message": "merchant is not enabled to make transfers.", "data": null}
```

This is an account setting at Flutterwave, not something the API can change. IP whitelisting
was already fixed through the Fixie proxy. A support request to enable test transfers is open.
Flutterwave's separate v4 developer sandbox is built in as a second route
(`FLUTTERWAVE_PAYOUT_API=v4`), but its signup page didn't load on Dec 9.

What PaySplit does with that refusal, and what you will see on the live API:
1. The payout is written down before the call, with attempt 1 and our reference.
2. Flutterwave's clear refusal means nothing was created, so the attempt is recorded as `failed`
   with `rejected_by_provider` and the message above (`GET /v1/payouts/{id}` shows every attempt).
3. It is retried twice more with new references (`_r2`, `_r3`), 1 then 3 minutes apart.
4. After the third refusal, the money goes back to the salary account as a new reversal entry, the
   split shows **Partially Completed**, and the ledger still balances (`GET /v1/admin/ledger/integrity`).

So no money is lost or counted twice, and the user sees exactly what happened. The success path
(transfer accepted, webhook confirms it, money settles) is covered by automated tests that play
Flutterwave's documented answers (`tests/test_payouts.py`, `tests/test_flutterwave_transfers.py`,
`tests/test_flutterwave_v4_payouts.py`), not by a live run.

To check the transfer route yourself: `python scripts/sandbox_check.py flutterwave` (v3) or
`python scripts/sandbox_check.py flutterwave_v4` (v4 keys needed).

## B. Facts for the writeup (outline; Nife writes the text)

- **Order of attempts**: Paystack first (test transfers blocked: "cannot initiate third party
  payouts as a starter business"); then Flutterwave v3 (first blocked by IP whitelisting, fixed
  with Fixie's two fixed IPs; then "merchant is not enabled to make transfers"); then Flutterwave's
  v4 developer sandbox (signup page failed to load, Dec 9).
- **What I did instead of faking it**: kept the real integration, made the failure visible and
  safe (recorded attempts, retries, reversal), and kept the code ready for both v3 and v4 behind one
  setting, so enabling either account makes transfers work without code changes.
- **Why not a fake provider**: the brief requires real sandbox integrations; a fake would show a
  green demo that proves nothing about the real provider.
- **What I'd do with more time / in production**: a registered business account, which unblocks
  both Paystack and Flutterwave transfers; whitelisted fixed IPs from the host itself.
- **One-line version for the demo**: "Flutterwave refuses transfers on my test account until they
  enable it, so you'll see PaySplit record the attempt, retry, and return the money, with the
  ledger still balanced."
