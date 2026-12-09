"""Seed demo data through the API: a demo user's profile, wallets, a beneficiary and the PRD rules.

Why through the API (and not straight into the database): every value goes through the same
validation, ownership checks, audit log and real account-name lookup as a real user's would, and
it works against any deployment (live Render or your laptop) without the database password.

It is safe to run more than once: anything that already exists (same name) is kept, not duplicated.

What it sets up for the demo user:
- profile: Nigeria, phone 08031234567; expected salary day 25 (display only)
- wallets: Rent, Car, Emergency
- beneficiary: Mum, Access Bank 044 / 0690000031 (Flutterwave's test account, "Forrest Green")
- DRAFT rules (the PRD example): Rent fixed N100,000 (1), Mum 25% (2), Car fixed N120,000 (3),
  Emergency 10% (4)

KYC, the salary account and the pay-in are NOT seeded: they are the live part of the demo
(Didit page, Flutterwave virtual account, admin pay-in). --activate activates the rules when the
user is already verified.

Usage (from the repo root):

    # first time: creates the account; you paste the link from the verification email
    python scripts/seed_demo.py --base-url https://paysplit-api-m3xg.onrender.com --email you+demo@gmail.com --signup
    # later runs (or an account you already verified)
    python scripts/seed_demo.py --base-url https://paysplit-api-m3xg.onrender.com --email you+demo@gmail.com

The password comes from SEED_DEMO_PASSWORD (environment or .env), or is asked for without being
shown. Use a password you'll also use in the demo; it is never printed or logged.
"""

import argparse
import getpass
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # allow `python scripts/seed_demo.py`

from scripts.smoke_test import DEMO_ACCOUNT, DEMO_BANK, Smoke, SmokeFailure, read_dotenv  # noqa: E402

WALLETS = (("Rent", "rent"), ("Car", "savings"), ("Emergency", "emergency"))
RULES = (
    ("To Rent", "wallet", "Rent", {"allocation_type": "fixed", "fixed_amount_kobo": 10_000_000}, 1),
    ("To Mum", "beneficiary", "Mum", {"allocation_type": "percentage", "percentage_bps": 2500}, 2),
    ("To Car", "wallet", "Car", {"allocation_type": "fixed", "fixed_amount_kobo": 12_000_000}, 3),
    ("To Emergency", "wallet", "Emergency", {"allocation_type": "percentage", "percentage_bps": 1000}, 4),
)


def seed(api: Smoke, args: argparse.Namespace, password: str) -> None:
    if args.signup:
        api.call(
            "POST",
            "/v1/auth/signup",
            expect=(201, 202),
            json={
                "first_name": "Demo",
                "last_name": "User",
                "email": args.email,
                "password": password,
                "confirm_password": password,
            },
        )
        pasted = input("\nPaste the link (or token) from the verification email: ").strip()
        match = re.search(r"token=([A-Za-z0-9_\-]+)", pasted)
        api.call("POST", "/v1/auth/verify-email", json={"token": match.group(1) if match else pasted})
    token = api.call("POST", "/v1/auth/login", json={"email": args.email, "password": password})["access_token"]

    me = api.call("GET", "/v1/me", token=token)
    if not (me.get("profile") or {}).get("completed"):
        api.call("PUT", "/v1/me/profile", token=token, json={"country": "NG", "phone": "08031234567"})
    api.call("PUT", "/v1/me/salary-date", token=token, json={"day_of_month": 25})

    existing_wallets = {w["name"]: w for w in api.call("GET", "/v1/wallets", token=token)["data"]}
    for name, category in WALLETS:
        if name not in existing_wallets:
            existing_wallets[name] = api.call(
                "POST", "/v1/wallets", token=token, expect=201, json={"name": name, "category": category}
            )
    beneficiaries = {b["name"]: b for b in api.call("GET", "/v1/beneficiaries", token=token)["data"]}
    if "Mum" not in beneficiaries:
        beneficiaries["Mum"] = api.call(
            "POST",
            "/v1/beneficiaries",
            token=token,
            expect=201,
            json={"name": "Mum", "category": "family", "bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT},
        )

    rules = {r["name"]: r for r in api.call("GET", "/v1/split-rules", token=token)["data"]}
    for name, kind, target, allocation, priority in RULES:
        if name in rules:
            continue
        destination = existing_wallets[target] if kind == "wallet" else beneficiaries[target]
        body = {"name": name, "destination_type": kind, "destination_id": destination["id"], "priority": priority}
        rules[name] = api.call("POST", "/v1/split-rules", token=token, expect=201, json=body | allocation)

    if args.activate:
        for name, *_ in RULES:
            if rules[name]["status"] == "draft":
                api.call("POST", f"/v1/split-rules/{rules[name]['id']}/activate", token=token, json={"confirm": True})

    final = api.call("GET", "/v1/split-rules", token=token)["data"]
    api.say("\nDemo user ready:")
    for rule in final:
        api.say(f"   {rule['priority']}. {rule['name']:14} {rule['status']}")
    api.say("Next (live in the demo): POST /v1/kyc/sessions -> Didit page -> POST /v1/salary-account -> admin pay-in.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--signup", action="store_true", help="create the account first (asks for the email link)")
    parser.add_argument("--activate", action="store_true", help="activate the rules (user must be verified)")
    args = parser.parse_args()
    password = (
        os.environ.get("SEED_DEMO_PASSWORD")
        or read_dotenv().get("SEED_DEMO_PASSWORD")
        or getpass.getpass("Demo user password (not shown): ")
    )
    api = Smoke(args.base_url.rstrip("/"), Path(os.devnull))
    try:
        seed(api, args, password)
    except SmokeFailure as exc:
        api.say(f"\nSTOPPED: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
