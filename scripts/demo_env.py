"""Sign in the demo accounts and print `export NAME='value'` lines for scripts/demo_env.sh.

Not meant to be run on its own: `source scripts/demo_env.sh` runs it inside `eval "$(...)"`, so the
values become shell variables in your terminal without ever being shown. That is why:
- stdout carries ONLY the export lines (tokens and ids);
- every message for you goes to stderr (still visible, never captured);
- it never asks for input (the shell script reads passwords hidden and passes them in the
  environment, not on the command line, where other programs could see them).

Passwords come from these environment variables (set by demo_env.sh from your typing or .env):
  DEMO_PW (nifetanny+demo), ADMIN_EMAIL + ADMIN_PW, SMOKE2_PW, SMOKE3_PW
A sign-in that fails is reported and skipped; the others still work.

Variables it sets (all values in single quotes, so the shell takes them literally):
  AUTH, ADMIN, AUTH_B, AUTH_R          whole headers ("Authorization: Bearer <token>"): curl -H "$AUTH"
  DEMO_USER_ID                         the demo user (for the admin pay-in)
  RENT_WALLET_ID, CAR_WALLET_ID, EMERGENCY_WALLET_ID, WALLET_ID (= Rent, for the 404 check)
  MUM_BENEFICIARY_ID
  RULE_RENT_ID, RULE_MUM_ID, RULE_CAR_ID, RULE_EMERGENCY_ID
  SMOKE3_SPLIT_ID, SMOKE3_PAYOUT_ID    the rehearsal user's split and Mum payout
"""

import argparse
import os
import sys

import httpx

RULE_VARS = {
    "To Rent": "RULE_RENT_ID",
    "To Mum": "RULE_MUM_ID",
    "To Car": "RULE_CAR_ID",
    "To Emergency": "RULE_EMERGENCY_ID",
}
WALLET_VARS = {"Rent": "RENT_WALLET_ID", "Car": "CAR_WALLET_ID", "Emergency": "EMERGENCY_WALLET_ID"}


def tell(message: str) -> None:
    """A message for the person: stderr, so it is shown but never captured into a variable."""
    print(message, file=sys.stderr)


def export(name: str, value: str) -> None:
    if "'" in value:  # tokens and ids never contain quotes; refuse anything that would break quoting
        tell(f"   skipped {name}: unexpected characters in the value")
        return
    print(f"export {name}='{value}'")


def sign_in(client: httpx.Client, path: str, email: str, password: str | None, label: str) -> str | None:
    """Returns the access token, or None (with a message) when sign-in fails."""
    if not password:
        tell(f"   {label}: no password given, skipped")
        return None
    try:
        response = client.post(path, json={"email": email, "password": password})
    except httpx.HTTPError as exc:
        tell(f"   {label}: could not reach the API ({type(exc).__name__})")
        return None
    if response.status_code != 200:
        code = (response.json().get("error") or {}).get("code", "") if response.content else ""
        tell(f"   {label}: sign-in failed (HTTP {response.status_code} {code})")
        return None
    tell(f"   {label}: signed in")
    return str(response.json()["access_token"])


def get_list(client: httpx.Client, path: str, token: str, **params: str) -> list[dict]:
    response = client.get(path, headers={"Authorization": f"Bearer {token}"}, params=params)
    response.raise_for_status()
    return list(response.json().get("data") or [])


def main() -> int:
    parser = argparse.ArgumentParser(description="Used by scripts/demo_env.sh; prints export lines only.")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--demo-email", required=True)
    parser.add_argument("--smoke2-email", required=True)
    parser.add_argument("--smoke3-email", required=True)
    args = parser.parse_args()
    env = os.environ
    # Windows writes "\r\n" line endings to a pipe; bash would keep the "\r" inside every value and
    # break the tokens and URLs. Write plain "\n" instead (demo_env.sh also strips "\r" to be safe).
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(newline="\n")

    with httpx.Client(base_url=args.base_url.rstrip("/"), timeout=90) as client:
        # 1. Demo user + the ids the demo script uses.
        demo = sign_in(client, "/v1/auth/login", args.demo_email, env.get("DEMO_PW"), "demo user")
        if demo:
            export("AUTH", f"Authorization: Bearer {demo}")
            me = client.get("/v1/me", headers={"Authorization": f"Bearer {demo}"}).json()
            export("DEMO_USER_ID", str(me["id"]))
            for wallet in get_list(client, "/v1/wallets", demo):
                if wallet["name"] in WALLET_VARS:
                    export(WALLET_VARS[wallet["name"]], str(wallet["id"]))
                    if wallet["name"] == "Rent":
                        export("WALLET_ID", str(wallet["id"]))
            for beneficiary in get_list(client, "/v1/beneficiaries", demo):
                if beneficiary["name"] == "Mum":
                    export("MUM_BENEFICIARY_ID", str(beneficiary["id"]))
            for rule in get_list(client, "/v1/split-rules", demo):
                if rule["name"] in RULE_VARS:
                    export(RULE_VARS[rule["name"]], str(rule["id"]))

        # 2. Admin.
        admin = sign_in(client, "/v1/admin/auth/login", env.get("ADMIN_EMAIL", ""), env.get("ADMIN_PW"), "admin")
        if admin:
            export("ADMIN", f"Authorization: Bearer {admin}")

        # 3. User B (smoke2): only used to show a 404 on the demo user's wallet.
        user_b = sign_in(client, "/v1/auth/login", args.smoke2_email, env.get("SMOKE2_PW"), "smoke2 (user B)")
        if user_b:
            export("AUTH_B", f"Authorization: Bearer {user_b}")

        # 4. Rehearsal user (smoke3): its finished split and the refused Mum payout.
        rehearsal = sign_in(client, "/v1/auth/login", args.smoke3_email, env.get("SMOKE3_PW"), "smoke3 (rehearsal)")
        if rehearsal:
            export("AUTH_R", f"Authorization: Bearer {rehearsal}")
            splits = get_list(client, "/v1/splits", rehearsal, limit="1")  # newest first
            if splits:
                export("SMOKE3_SPLIT_ID", str(splits[0]["id"]))
            payouts = get_list(client, "/v1/payouts", rehearsal, limit="1")
            if payouts:
                export("SMOKE3_PAYOUT_ID", str(payouts[0]["id"]))
                tell(f"   smoke3 payout status: {payouts[0].get('status')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
