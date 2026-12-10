"""End-to-end smoke test against a RUNNING PaySplit API (the live Render URL, or your laptop).

It walks the main money flow with real sandboxes and checks every step:

    health -> sign up + verify email -> sign in -> profile -> rules can't be activated before KYC
    -> KYC (Didit sandbox session, result forced to Approved, signed webhook) -> salary account
    (Flutterwave static virtual account) -> wallets, beneficiary (real account-name lookup), rules
    -> admin pay-in of N250,000 (real Flutterwave test charge, Idempotency-Key replayed)
    -> pay-in credited once (webhook or admin check) -> automatic split (PRD example)
    -> the same pay-in webhook replayed (Flutterwave resend + signed copy): "duplicate", still one
    payment and one split -> history, balances, dashboard -> ledger integrity

The rules are the PRD example, so the expected result is known in advance:
    Rent fixed N100,000 (priority 1)  -> successful
    Mum 25% = N62,500 (priority 2)    -> pending (bank transfer set aside)
    Car fixed N120,000 (priority 3)   -> skipped: requested N120,000, available N87,500
    Emergency 10% = N25,000 (4)       -> successful
    N62,500 stays in the salary account.

Usage (from the repo root):

    python scripts/smoke_test.py --base-url https://paysplit-api-m3xg.onrender.com --email you+smoke1@gmail.com

What it needs (never typed into chat, never printed):
- A NEW email address you can read (Gmail "+" addresses work: you+smoke2@gmail.com). The script
  stops and asks for the verification CODE from the email (or the link, copied without opening it;
  a click-tracking link is followed to find the token). If you already opened the link, that's
  fine: the account is verified and the script signs in.
- DIDIT_API_KEY (environment or .env) to force the Didit sandbox result. Sandbox only.
- Admin credentials: SMOKE_ADMIN_EMAIL / SMOKE_ADMIN_PASSWORD (environment or .env), otherwise it
  asks (the password is read without being shown).
- Optional, to prove a REPLAYED pay-in notification changes nothing: FLUTTERWAVE_SECRET_KEY (asks
  Flutterwave to re-send its real webhook) and/or FLUTTERWAVE_SECRET_HASH (sends a signed copy).
- On the server: Flutterwave TEST keys, FLUTTERWAVE_SECRET_HASH, DIDIT_WEBHOOK_SECRET and
  SANDBOX_TEST_NIN (Didit's simulated sessions carry no ID number; see docs/decisions.md).

It prints one line per step (method, path, HTTP status, the fields that matter) and writes the
same to smoke-test-<time>.log with tokens removed. Exit code 0 = every check passed.
"""

import argparse
import getpass
import os
import re
import secrets
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

DIDIT_API = "https://verification.didit.me"
DEMO_BANK, DEMO_ACCOUNT = "044", "0690000031"  # Flutterwave's test account (Access Bank, "Forrest Green")
SALARY_KOBO = 25_000_000  # N250,000
# Read from the environment or .env. Only the first is required; the admin ones are asked for if missing.
NEEDED_SETTINGS = (
    "DIDIT_API_KEY",
    "SMOKE_ADMIN_EMAIL",
    "SMOKE_ADMIN_PASSWORD",
    "FLUTTERWAVE_SECRET_KEY",  # optional: lets the test ask Flutterwave to re-send the pay-in webhook
    "FLUTTERWAVE_SECRET_HASH",  # optional: lets the test deliver a signed duplicate itself
)


def naira(kobo: int) -> str:
    return f"N{kobo // 100:,}.{kobo % 100:02d}"


def read_dotenv() -> dict[str, str]:
    """A tiny .env reader (KEY=value lines), so the script needs no extra package."""
    values: dict[str, str] = {}
    path = Path(".env")
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def make_console_safe() -> None:
    """Never crash on printing: a Windows console (cp1252) can't show "₦", so show "?" instead."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)  # missing when output is captured
        if reconfigure is not None:
            reconfigure(errors="replace")


class SmokeFailure(Exception):
    pass


def extract_token(pasted: str, client: httpx.Client | None = None) -> str:
    """Get the verification token from what was pasted: the code, the plain link, or a tracking link.

    Brevo's click tracking rewrites links in emails into long redirect URLs. For those we follow the
    redirects ourselves WITHOUT opening the final PaySplit page, and read token= from the address.
    """
    pasted = pasted.strip().strip("<>\"'")
    found = re.search(r"token=([A-Za-z0-9_\-]+)", pasted)
    if found:
        return found.group(1)
    if not pasted.startswith("http"):
        return pasted  # the verification code itself
    url = pasted
    client = client or httpx.Client(timeout=20)
    for _ in range(6):
        response = client.get(url, follow_redirects=False)
        location = response.headers.get("location")
        if not location:
            break
        found = re.search(r"token=([A-Za-z0-9_\-]+)", location)
        if found:
            return found.group(1)
        url = str(response.url.join(location))
    raise SmokeFailure(
        "Couldn't find a token in that link (it looks like an email click-tracking link). "
        "Paste the verification CODE from the email instead."
    )


def verify_and_sign_in(smoke: "Smoke", email: str, password: str) -> str:
    """Ask for the email link or code, verify, sign in. Returns the access token."""
    pasted = input("\nFrom the verification email, paste the CODE (or copy the link without opening it): ")
    token = extract_token(pasted)
    response = smoke.http.post("/v1/auth/verify-email", json={"token": token})
    smoke.say(f"   POST   /v1/auth/verify-email -> {response.status_code}")
    if response.status_code != 200:
        # e.g. an older email's token. If the account is verified anyway, sign-in will work.
        smoke.say(f"   verify answered {response.status_code}; trying to sign in anyway")
    tokens = smoke.call("POST", "/v1/auth/login", json={"email": email, "password": password})
    return tokens["access_token"]


@dataclass
class Smoke:
    base_url: str
    log_path: Path
    results: list[tuple[str, bool, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.http = httpx.Client(base_url=self.base_url, timeout=60)
        # UTF-8 explicitly: on Windows the default is cp1252, which has no "₦" and crashed the log.
        self.log = self.log_path.open("w", encoding="utf-8")

    def say(self, line: str) -> None:
        print(line)
        # Bearer tokens and verification tokens never reach the log file.
        self.log.write(re.sub(r"(eyJ[\w-]+\.[\w-]+\.[\w-]+|token=[\w-]+)", "<redacted>", line) + "\n")
        self.log.flush()

    def call(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        expect: int | tuple[int, ...] = 200,
        retries: int = 0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """One API call. `retries`: how many times to try again after a 503 ("provider busy, try later"),
        only for calls that are safe to repeat (the API makes them idempotent)."""
        headers = kwargs.pop("headers", {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = self.http.request(method, path, headers=headers, **kwargs)
        for _ in range(retries):
            if response.status_code != 503:
                break
            self.say(f"   {method} {path} -> 503 (provider busy), retrying in 10 s")
            time.sleep(10)
            response = self.http.request(method, path, headers=headers, **kwargs)
        expected = (expect,) if isinstance(expect, int) else expect
        mark = "  " if response.status_code in expected else "!!"
        self.say(f"{mark} {method:6} {path} -> {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            body = {"raw": response.text[:300]}
        if response.status_code not in expected:
            raise SmokeFailure(f"{method} {path}: expected {expected}, got {response.status_code}: {str(body)[:400]}")
        return body

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, ok, detail))
        self.say(f"   [{'PASS' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
        if not ok:
            raise SmokeFailure(name)

    def wait_for(self, what: str, probe, timeout_s: int = 120, every_s: int = 5):  # noqa: ANN001, ANN201
        """Call probe() until it returns something truthy, or give up after timeout_s."""
        deadline = time.monotonic() + timeout_s
        while True:
            value = probe()
            if value:
                return value
            if time.monotonic() > deadline:
                return None
            self.say(f"   ...waiting for {what}")
            time.sleep(every_s)


def run(smoke: Smoke, args: argparse.Namespace, env: dict[str, str]) -> None:
    # 0. The service is up (a sleeping Render service takes up to a minute to wake).
    health = smoke.call("GET", "/health")
    smoke.check("API is up", health.get("status") == "ok", f"environment={health.get('environment')}")

    # 1. Sign up and verify the email (the token only exists in the real email).
    password = "Smoke-" + secrets.token_urlsafe(12) + "1a"
    smoke.call(
        "POST",
        "/v1/auth/signup",
        expect=(201, 202),
        json={
            "first_name": "Demo",
            "last_name": "Smoke",
            "email": args.email,
            "password": password,
            "confirm_password": password,
        },
    )
    user = verify_and_sign_in(smoke, args.email, password)
    smoke.check("Signed in after verifying the email", bool(user))

    # 2. Profile (FR-03).
    smoke.call("PUT", "/v1/me/profile", token=user, json={"country": "NG", "phone": "08031234567"})

    # 3. Wallets, beneficiary and draft rules are allowed BEFORE KYC; activating is not (FR-06).
    wallets = {
        name: smoke.call("POST", "/v1/wallets", token=user, expect=201, json={"name": name, "category": category})
        for name, category in (("Rent", "rent"), ("Car", "savings"), ("Emergency", "emergency"))
    }
    resolved = smoke.call(
        "POST",
        "/v1/beneficiaries/resolve-account",
        token=user,
        json={"bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT},
    )
    smoke.say(f"   account name from the bank lookup: {resolved.get('account_name')}")
    mum = smoke.call(
        "POST",
        "/v1/beneficiaries",
        token=user,
        expect=201,
        json={"name": "Mum", "category": "family", "bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT},
    )
    plan = [
        ("Rent", "wallet", wallets["Rent"]["id"], {"allocation_type": "fixed", "fixed_amount_kobo": 10_000_000}, 1),
        ("Mum", "beneficiary", mum["id"], {"allocation_type": "percentage", "percentage_bps": 2500}, 2),
        ("Car", "wallet", wallets["Car"]["id"], {"allocation_type": "fixed", "fixed_amount_kobo": 12_000_000}, 3),
        (
            "Emergency",
            "wallet",
            wallets["Emergency"]["id"],
            {"allocation_type": "percentage", "percentage_bps": 1000},
            4,
        ),
    ]
    rules = []
    for name, destination_type, destination_id, allocation, priority in plan:
        body = {"name": f"To {name}", "destination_type": destination_type, "destination_id": destination_id}
        body |= allocation | {"priority": priority}
        rules.append(smoke.call("POST", "/v1/split-rules", token=user, expect=201, json=body))
    blocked = smoke.call(
        "POST", f"/v1/split-rules/{rules[0]['id']}/activate", token=user, expect=403, json={"confirm": True}
    )
    smoke.check(
        "A rule can't be activated before KYC (enforced by the API)",
        True,
        str((blocked.get("error") or {}).get("code")),
    )

    # 4. KYC through Didit: create the session, force the sandbox result, the signed webhook updates us.
    started = smoke.call("POST", "/v1/kyc/sessions", token=user, expect=(200, 201), retries=3, json={"id_type": "nin"})
    smoke.say(f"   Didit hosted page (a real user would open it): {started['hosted_url'][:60]}...")
    session_id = smoke.call("GET", "/v1/kyc", token=user)["current"]["provider_session_id"]
    didit_key = env.get("DIDIT_API_KEY")
    if not didit_key:
        raise SmokeFailure("DIDIT_API_KEY is not set (environment or .env)")
    forced = httpx.post(
        f"{DIDIT_API}/v3/session/{session_id}/simulate/",
        headers={"x-api-key": didit_key},
        json={"new_status": "Approved", "send_webhooks": True, "comment": "PaySplit smoke test"},
        timeout=30,
    )
    smoke.say(f"   Didit sandbox simulate -> HTTP {forced.status_code}")

    def kyc_approved() -> str | None:
        status = smoke.call("GET", "/v1/kyc", token=user)["kyc_status"]
        return status if status == "approved" else None

    via = "webhook"
    if not smoke.wait_for("the Didit webhook", kyc_approved, timeout_s=60):
        via = "refresh (webhook did not arrive in 60 s)"
        smoke.call("POST", "/v1/kyc/refresh", token=user, retries=3)
    smoke.check("KYC approved", bool(kyc_approved()), f"via {via}")

    # 5. Salary account: a Flutterwave static virtual account (FR-07).
    account = smoke.call("POST", "/v1/salary-account", token=user, expect=(200, 201), retries=3)
    smoke.check(
        "Salary account active",
        account.get("status") == "active",
        f"{account.get('bank_name')}, sandbox_identity={account.get('sandbox_identity')}",
    )

    # 6. Activate the rules (now allowed).
    for rule in rules:
        smoke.call("POST", f"/v1/split-rules/{rule['id']}/activate", token=user, json={"confirm": True})
    smoke.check("4 rules active", True)

    # 7. Admin pay-in: a real Flutterwave test charge. The same Idempotency-Key twice = one pay-in.
    admin_email = env.get("SMOKE_ADMIN_EMAIL") or input("Admin email: ").strip()
    admin_password = env.get("SMOKE_ADMIN_PASSWORD") or getpass.getpass("Admin password (not shown): ")
    admin = smoke.call("POST", "/v1/admin/auth/login", json={"email": admin_email, "password": admin_password})[
        "access_token"
    ]
    me = smoke.call("GET", "/v1/me", token=user)
    key = f"smoke-{uuid.uuid4()}"
    payin_body = {"user_id": me["id"], "amount_kobo": SALARY_KOBO}
    first = smoke.call(
        "POST",
        "/v1/admin/salary-payins",
        token=admin,
        expect=(200, 201, 202),
        json=payin_body,
        headers={"Idempotency-Key": key},
    )
    again = smoke.call(
        "POST",
        "/v1/admin/salary-payins",
        token=admin,
        expect=(200, 201, 202),
        json=payin_body,
        headers={"Idempotency-Key": key},
    )
    smoke.check("Replaying the Idempotency-Key returns the same pay-in", first["id"] == again["id"], first["id"])

    # 8. The pay-in is credited exactly once (Flutterwave's webhook, or the admin check as a fallback).
    def credited() -> dict | None:
        rows = smoke.call("GET", "/v1/salary-payments", token=user)["data"]
        done = [r for r in rows if r["status"] == "confirmed"]
        return done[0] if done else None

    payment = smoke.wait_for("Flutterwave to confirm the pay-in", credited, timeout_s=90, every_s=10)
    if not payment:
        smoke.call("POST", f"/v1/admin/salary-payins/{first['id']}/check", token=admin)
        payment = credited()
    rows = smoke.call("GET", "/v1/salary-payments", token=user)["data"]
    smoke.check(
        "Salary credited once",
        bool(payment) and len([r for r in rows if r["status"] == "confirmed"]) == 1,
        naira(payment["amount"]["amount_kobo"]) if payment else "not credited",
    )

    # 9. The automatic split ran once, exactly like the PRD example.
    def split_ran() -> dict | None:
        runs = smoke.call("GET", "/v1/splits", token=user)["data"]
        return runs[0] if runs else None

    summary = smoke.wait_for("the automatic split", split_ran, timeout_s=30)
    runs = smoke.call("GET", "/v1/splits", token=user)["data"]
    smoke.check("Exactly one automatic split", len(runs) == 1 and runs[0]["trigger"] == "automatic")
    detail = smoke.call("GET", f"/v1/splits/{summary['id']}", token=user)
    got = {a["destination"]["name"]: (a["status"], a["allocated"]["amount_kobo"]) for a in detail["allocations"]}
    for name, (status, amount) in got.items():
        smoke.say(f"   {name:10} {status:10} {naira(amount)}")
    expected = {
        "Rent": ("successful", 10_000_000),
        "Mum": ({"pending", "successful", "failed"}, 6_250_000),
        "Car": ("skipped", 0),
        "Emergency": ("successful", 2_500_000),
    }
    for name, (status, amount) in expected.items():
        status_ok = got.get(name, ("", -1))[0] in (status if isinstance(status, set) else {status})
        smoke.check(f"{name} allocation", status_ok and got[name][1] == amount, f"{got.get(name)}")
    car = next(a for a in detail["allocations"] if a["destination"]["name"] == "Car")
    requested, available = car["requested"]["amount_kobo"], car["available_before"]["amount_kobo"]
    smoke.check(
        "Car skipped with requested and available recorded",
        requested == 12_000_000 and available == 8_750_000,
        f"requested {naira(requested)}, available {naira(available)}",
    )
    smoke.check("N62,500 stays in the salary account", detail["remaining"]["amount_kobo"] == 6_250_000)

    # 10. Replay the SAME pay-in notification: it must be a duplicate, with no second credit or split.
    admin_rows = smoke.call("GET", "/v1/admin/salary-payins", token=admin, params={"user_id": me["id"]})["data"]
    row = next(r for r in admin_rows if r["id"] == payment["id"])
    transaction_id, reference = row["provider_transaction_id"], row["reference"]
    smoke.say(f"   Flutterwave transaction id {transaction_id}")
    replayed = False
    if env.get("FLUTTERWAVE_SECRET_KEY"):
        # Flutterwave itself re-sends its real, signed webhook to the URL set in its dashboard.
        resent = httpx.post(
            f"https://api.flutterwave.com/v3/transactions/{transaction_id}/resend-hook",
            headers={"Authorization": f"Bearer {env['FLUTTERWAVE_SECRET_KEY']}"},
            json={},
            timeout=30,
        )
        smoke.say(f"   Flutterwave resend-hook -> HTTP {resent.status_code} {resent.json().get('message')}")
        replayed = resent.status_code == 200
    if env.get("FLUTTERWAVE_SECRET_HASH"):
        # Also deliver a signed copy straight to this API (what a Flutterwave retry looks like).
        copy = {
            "event": "charge.completed",
            "data": {"id": int(transaction_id), "tx_ref": reference, "status": "successful"},
        }
        ack = smoke.call(
            "POST", "/webhooks/flutterwave", json=copy, headers={"verif-hash": env["FLUTTERWAVE_SECRET_HASH"]}
        )
        smoke.check("Replayed webhook answered 'duplicate'", ack.get("outcome") == "duplicate", str(ack))
        replayed = True
    if not replayed:
        smoke.say("   (skipped: set FLUTTERWAVE_SECRET_KEY and/or FLUTTERWAVE_SECRET_HASH in .env to replay)")
    else:
        time.sleep(20)  # give a resent webhook time to arrive
        confirmed = [
            r for r in smoke.call("GET", "/v1/salary-payments", token=user)["data"] if r["status"] == "confirmed"
        ]
        runs = smoke.call("GET", "/v1/splits", token=user)["data"]
        smoke.check(
            "After the replay: still 1 salary payment and 1 split",
            len(confirmed) == 1 and len(runs) == 1,
            f"payments={len(confirmed)}, splits={len(runs)}",
        )

    # 11. History, balances and dashboard agree with the split.
    history = smoke.call("GET", "/v1/transactions", token=user)
    smoke.check(
        "History lists the money movements",
        history["pagination"]["total"] >= 4,
        f"{history['pagination']['total']} rows",
    )
    balances = smoke.call("GET", "/v1/balances", token=user)
    smoke.say(f"   balances: {str(balances)[:300]}")
    smoke.call("GET", "/v1/dashboard", token=user)

    # 12. The whole ledger still balances (debits = credits, balances match entries).
    integrity = smoke.call("GET", "/v1/admin/ledger/integrity", token=admin)
    smoke.check(
        "Ledger integrity",
        bool(integrity.get("ok")),
        f"{integrity.get('transactions_checked')} transactions checked, "
        f"{len(integrity.get('unbalanced_transaction_ids', []))} unbalanced",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True, help="e.g. https://paysplit-api-m3xg.onrender.com")
    parser.add_argument("--email", required=True, help="a NEW address you can read (e.g. you+smoke3@gmail.com)")
    args = parser.parse_args()
    make_console_safe()
    env = read_dotenv() | {k: v for k, v in os.environ.items() if k in NEEDED_SETTINGS}
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    smoke = Smoke(args.base_url.rstrip("/"), Path(f"smoke-test-{stamp}.log"))
    smoke.say(f"PaySplit smoke test against {smoke.base_url} at {stamp}")
    try:
        run(smoke, args, env)
    except (SmokeFailure, httpx.HTTPError, KeyError) as exc:
        smoke.say(f"\nSTOPPED: {type(exc).__name__}: {exc}")
    passed = sum(1 for _, ok, _ in smoke.results if ok)
    failed = len(smoke.results) - passed
    complete = failed == 0 and any(name == "Ledger integrity" for name, _, _ in smoke.results)
    smoke.say(f"\nRESULT: {passed} checks passed, {failed} failed{'' if complete else ' (did not finish)'}")
    smoke.say(f"Log written to {smoke.log_path} (tokens removed)")
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
