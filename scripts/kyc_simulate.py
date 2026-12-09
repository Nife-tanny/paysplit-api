"""Finish a Didit SANDBOX verification without a real person (for testing and the demo).

In sandbox, Didit lets us force a session's result. With send_webhooks on (the
default here), Didit then sends the same signed webhook a real result would, so
this exercises the whole path: Didit -> /webhooks/didit -> user status.

Usage (from the repo root, with DIDIT_API_KEY in your environment or .env):
    python scripts/kyc_simulate.py <didit_session_id> Approved
    python scripts/kyc_simulate.py <didit_session_id> Declined
    python scripts/kyc_simulate.py <didit_session_id> "In Review"
    python scripts/kyc_simulate.py <didit_session_id> Approved --no-webhook   (then call POST /v1/kyc/refresh)

<didit_session_id> is `current.provider_session_id` in the answer of GET /v1/kyc.

Safety: Didit refuses simulate on live (non-sandbox) sessions with 404, and no
real BVN/NIN or face is involved. The API key is never printed.
"""

import argparse
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ALLOWED = ("Approved", "Declined", "In Review", "Expired", "Abandoned")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("session_id", help="Didit session id: current.provider_session_id from GET /v1/kyc")
    parser.add_argument("status", choices=ALLOWED)
    parser.add_argument("--no-webhook", action="store_true", help="change the status without Didit sending a webhook")
    args = parser.parse_args()

    from app.core.config import get_settings

    settings = get_settings()
    if settings.didit_api_key is None:
        print("DIDIT_API_KEY is not set (environment or .env).")
        return 2
    session_id = args.session_id
    response = httpx.post(
        f"{settings.didit_base_url}/v3/session/{session_id}/simulate/",
        headers={"x-api-key": settings.didit_api_key.get_secret_value()},
        json={"new_status": args.status, "send_webhooks": not args.no_webhook, "comment": "PaySplit test"},
        timeout=30,
    )
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code != 200:
        print(f"Didit refused (HTTP {response.status_code}): {body.get('detail') or body or response.text[:200]}")
        return 1
    print(f"Didit session {session_id}: {body.get('previous_status')} -> {body.get('status')}")
    print("Webhook sent by Didit." if body.get("send_webhooks") else "No webhook: call POST /v1/kyc/refresh.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
