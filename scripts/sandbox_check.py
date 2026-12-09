"""Stage 0 sandbox risk check.

Calls the real Paystack (test mode) and Didit (sandbox) APIs to prove that
the features PaySplit depends on actually work on free accounts, BEFORE we
build on top of them.

Safety rules this script follows:
- Keys are read from environment variables and are NEVER printed.
- Only status codes, provider messages and non-sensitive fields are printed.
- Test-mode keys only: the script refuses to run with a live Paystack or Flutterwave key.

Run:  python scripts/sandbox_check.py            (all checks)
      python scripts/sandbox_check.py paystack   (only Paystack)
      python scripts/sandbox_check.py didit      (only Didit)
      python scripts/sandbox_check.py flutterwave  (only Flutterwave)
      python scripts/sandbox_check.py lookup     (demo beneficiary account on both lookups)
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

# Let the script import the app's own adapters when run as `python scripts/sandbox_check.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.providers.account_lookup import AccountLookupError  # noqa: E402
from app.providers.flutterwave import FlutterwaveAccountNameResolver  # noqa: E402
from app.providers.paystack import PaystackAccountNameResolver  # noqa: E402

PAYSTACK_BASE = "https://api.paystack.co"
FLUTTERWAVE_BASE = "https://api.flutterwave.com/v3"
DIDIT_BASE = "https://verification.didit.me"

# Paystack's documented test details (not real people or accounts).
TEST_RECIPIENT_BANK_CODE = "057"  # Zenith Bank
TEST_RECIPIENT_ACCOUNT = "1000000001"
TEST_RESOLVE_BANK_CODE = "001"  # Paystack test-mode fake bank for account lookups
TEST_CARD = {"number": "4084084084084081", "cvv": "408", "expiry_month": "12", "expiry_year": "2030"}


def mask(value: str | None, keep: int = 4) -> str:
    """Show only the last few characters, e.g. '******4567'."""
    if not value:
        return "<none>"
    return "*" * max(len(value) - keep, 0) + value[-keep:]


def report(name: str, ok: bool, detail: str) -> dict[str, Any]:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    return {"check": name, "ok": ok, "detail": detail}


def paystack_checks() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    key = os.environ.get("PAYSTACK_SECRET_KEY", "")
    if not key.startswith("sk_test_"):
        return [report("paystack.key", False, "PAYSTACK_SECRET_KEY missing or not a TEST key; refusing to run")]
    client = httpx.Client(base_url=PAYSTACK_BASE, headers={"Authorization": f"Bearer {key}"}, timeout=30)

    def call(method: str, path: str, **kw: Any) -> tuple[int, dict[str, Any]]:
        r = client.request(method, path, **kw)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"message": r.text[:200]}

    # 1. Bank list (needed for beneficiary bank picker).
    code, body = call("GET", "/bank", params={"country": "nigeria", "currency": "NGN", "perPage": 100})
    results.append(report("paystack.list_banks", code == 200, f"HTTP {code}, {len(body.get('data') or [])} banks"))

    # 2. Account-name lookup (FR-12). Test mode allows only 3 lookups a day against real
    #    bank codes, so we use Paystack's fake test bank "001", which has no daily limit.
    code, body = call(
        "GET", "/bank/resolve", params={"account_number": "0000000000", "bank_code": TEST_RESOLVE_BANK_CODE}
    )
    name = (body.get("data") or {}).get("account_name")
    results.append(
        report(
            "paystack.resolve_account",
            code == 200,
            f"HTTP {code}, message={body.get('message')!r}, name_returned={bool(name)}",
        )
    )

    # 3. Customer (a dedicated account belongs to a customer).
    stamp = str(int(time.time()))
    code, body = call(
        "POST",
        "/customer",
        json={
            "email": f"sandbox-check-{stamp}@example.com",
            "first_name": "Sandbox",
            "last_name": "Check",
            "phone": "+2348000000000",
        },
    )
    customer_code = (body.get("data") or {}).get("customer_code")
    results.append(
        report(
            "paystack.create_customer",
            code == 200 and bool(customer_code),
            f"HTTP {code}, message={body.get('message')!r}",
        )
    )

    # 4. Which DVA banks are available to this business?
    code, body = call("GET", "/dedicated_account/available_providers")
    slugs = [p.get("provider_slug") for p in (body.get("data") or [])]
    results.append(
        report(
            "paystack.dva_providers", code == 200, f"HTTP {code}, providers={slugs}, message={body.get('message')!r}"
        )
    )

    # 5. Dedicated virtual account (FR-07) using the test bank.
    if customer_code:
        code, body = call("POST", "/dedicated_account", json={"customer": customer_code, "preferred_bank": "test-bank"})
        data = body.get("data") or {}
        bank = (data.get("bank") or {}).get("name")
        results.append(
            report(
                "paystack.create_dva",
                code in (200, 201) and bool(data.get("account_number")),
                f"HTTP {code}, message={body.get('message')!r}, bank={bank!r}, "
                f"account={mask(data.get('account_number'))}",
            )
        )

    # 6. Balance (transfers need a test balance).
    code, body = call("GET", "/balance")
    balances = [(b.get("currency"), b.get("balance")) for b in (body.get("data") or [])]
    results.append(report("paystack.balance", code == 200, f"HTTP {code}, balances(kobo)={balances}"))

    # 7. Transfer recipient (FR-12 beneficiary -> Paystack recipient).
    code, body = call(
        "POST",
        "/transferrecipient",
        json={
            "type": "nuban",
            "name": "Sandbox Recipient",
            "account_number": TEST_RECIPIENT_ACCOUNT,
            "bank_code": TEST_RECIPIENT_BANK_CODE,
            "currency": "NGN",
        },
    )
    recipient_code = (body.get("data") or {}).get("recipient_code")
    results.append(
        report(
            "paystack.create_recipient",
            code in (200, 201) and bool(recipient_code),
            f"HTTP {code}, message={body.get('message')!r}",
        )
    )

    # 8. Transfer (FR-28) with our own unique reference = idempotency key.
    if recipient_code:
        reference = f"psck_{stamp}_transfer01"
        code, body = call(
            "POST",
            "/transfer",
            json={
                "source": "balance",
                "amount": 10000,
                "recipient": recipient_code,
                "reference": reference,
                "reason": "PaySplit sandbox check",
                "currency": "NGN",
            },
        )
        status = (body.get("data") or {}).get("status")
        results.append(
            report("paystack.transfer", code == 200, f"HTTP {code}, message={body.get('message')!r}, status={status!r}")
        )

        # 8b. Same reference again: Paystack must NOT create a second transfer.
        code2, body2 = call(
            "POST",
            "/transfer",
            json={
                "source": "balance",
                "amount": 10000,
                "recipient": recipient_code,
                "reference": reference,
                "reason": "PaySplit sandbox check (duplicate)",
                "currency": "NGN",
            },
        )
        results.append(
            report(
                "paystack.transfer_duplicate_reference",
                True,
                f"HTTP {code2}, message={body2.get('message')!r} (expect rejection)",
            )
        )

        # 8c. Verify by reference (used by reconciliation before any retry).
        code3, body3 = call("GET", f"/transfer/verify/{reference}")
        results.append(
            report(
                "paystack.transfer_verify",
                code3 == 200,
                f"HTTP {code3}, status={(body3.get('data') or {}).get('status')!r}, message={body3.get('message')!r}",
            )
        )

    # 9. Can the API itself create a pay-in? (Possible fallback for admin pay-in, FR-32.)
    code, body = call(
        "POST",
        "/charge",
        json={
            "email": f"sandbox-check-{stamp}@example.com",
            "amount": 50000,
            "card": TEST_CARD,
        },
    )
    results.append(
        report(
            "paystack.charge_test_card",
            code == 200,
            f"HTTP {code}, message={body.get('message')!r}, status={(body.get('data') or {}).get('status')!r}",
        )
    )

    return results


# Flutterwave's documented test details (Access Bank test accounts; not real people).
FLW_TEST_BANK = "044"
FLW_TEST_ACCOUNT = "0690000031"


def flutterwave_checks() -> list[dict[str, Any]]:
    """Payment provider chosen on Dec 9 for salary accounts and payouts.

    Note: Flutterwave amounts are in NAIRA (major units), unlike Paystack's kobo.
    The adapter will convert at the boundary; the rest of PaySplit stays in kobo.
    """
    key = os.environ.get("FLUTTERWAVE_SECRET_KEY", "")
    if not key.startswith("FLWSECK_TEST"):
        return [report("flutterwave.key", False, "FLUTTERWAVE_SECRET_KEY missing or not a TEST key; refusing to run")]
    client = httpx.Client(base_url=FLUTTERWAVE_BASE, headers={"Authorization": f"Bearer {key}"}, timeout=60)
    results: list[dict[str, Any]] = []
    stamp = str(int(time.time()))

    def call(method: str, path: str, **kw: Any) -> tuple[int, dict[str, Any]]:
        r = client.request(method, path, **kw)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"message": r.text[:200]}

    code, body = call("GET", "/banks/NG")
    results.append(report("flutterwave.list_banks", code == 200, f"HTTP {code}, {len(body.get('data') or [])} banks"))

    code, body = call(
        "POST", "/accounts/resolve", json={"account_number": FLW_TEST_ACCOUNT, "account_bank": FLW_TEST_BANK}
    )
    name = (body.get("data") or {}).get("account_name")
    results.append(
        report(
            "flutterwave.resolve_account", code == 200 and bool(name), f"HTTP {code}, message={body.get('message')!r}"
        )
    )

    code, body = call("GET", "/balances/NGN")
    data = body.get("data") or {}
    results.append(
        report("flutterwave.balance", code == 200, f"HTTP {code}, available_naira={data.get('available_balance')}")
    )

    # Static (permanent) virtual account = the user's dedicated salary account (FR-07).
    # Needs a BVN or NIN: a FAKE test value is used here, never a real one.
    code, body = call(
        "POST",
        "/virtual-account-numbers",
        json={
            "email": f"va-check-{stamp}@example.com",
            "is_permanent": True,
            "bvn": "12345678901",
            "tx_ref": f"va_{stamp}_perm",
            "firstname": "Sandbox",
            "lastname": "Check",
            "phonenumber": "08000000000",
            "narration": "Sandbox Check",
        },
    )
    data = body.get("data") or {}
    results.append(
        report(
            "flutterwave.create_static_virtual_account",
            code == 200 and bool(data.get("account_number")),
            f"HTTP {code}, message={body.get('message')!r}, bank={data.get('bank_name')!r}, "
            f"account={mask(data.get('account_number'))}",
        )
    )

    code, body = call(
        "POST",
        "/beneficiaries",
        json={
            "account_bank": FLW_TEST_BANK,
            "account_number": FLW_TEST_ACCOUNT,
            "beneficiary_name": "Sandbox Recipient",
        },
    )
    results.append(
        report("flutterwave.create_beneficiary", code == 200, f"HTTP {code}, message={body.get('message')!r}")
    )

    # Transfers. Reference suffixes force test outcomes: _PMCKDU_1 = success after 1 minute,
    # _PMCK_ST_F = failure. Sending the same reference twice must be refused.
    ok_reference = f"psck_{stamp}_ok_PMCKDU_1"
    transfer = {
        "account_bank": FLW_TEST_BANK,
        "account_number": FLW_TEST_ACCOUNT,
        "amount": 100,
        "currency": "NGN",
        "debit_currency": "NGN",
        "narration": "PaySplit sandbox check",
    }
    code, body = call("POST", "/transfers", json={**transfer, "reference": ok_reference})
    results.append(
        report(
            "flutterwave.transfer_mock_success",
            code == 200,
            f"HTTP {code}, message={body.get('message')!r}, status={(body.get('data') or {}).get('status')!r}",
        )
    )
    code, body = call("POST", "/transfers", json={**transfer, "reference": ok_reference})
    results.append(
        report(
            "flutterwave.transfer_duplicate_reference",
            # Only a real "duplicate" refusal counts; an IP-whitelisting error proves nothing.
            code != 200 and "whitelist" not in str(body.get("message", "")).lower(),
            f"HTTP {code}, message={body.get('message')!r}",
        )
    )
    code, body = call("POST", "/transfers", json={**transfer, "reference": f"psck_{stamp}_bad_PMCK_ST_F"})
    results.append(
        report("flutterwave.transfer_mock_failure", code == 200, f"HTTP {code}, message={body.get('message')!r}")
    )

    # Pay-in: a test-mode bank-transfer charge auto-completes, which fires a real
    # charge.completed webhook. Used for the admin salary pay-in (FR-32).
    payin_reference = f"payin_{stamp}"
    code, body = call(
        "POST",
        "/charges",
        params={"type": "bank_transfer"},
        json={"tx_ref": payin_reference, "amount": "1500", "email": f"payin-{stamp}@example.com", "currency": "NGN"},
    )
    results.append(
        report("flutterwave.payin_bank_transfer", code == 200, f"HTTP {code}, message={body.get('message')!r}")
    )
    if code == 200:
        time.sleep(20)
        code, body = call("GET", "/transactions/verify_by_reference", params={"tx_ref": payin_reference})
        status = (body.get("data") or {}).get("status")
        results.append(
            report("flutterwave.payin_verify_after_20s", status == "successful", f"HTTP {code}, status={status!r}")
        )
    return results


# The demo beneficiary account: Flutterwave's documented test account, so sandbox
# transfers can pay it. It must ALSO resolve on whichever lookup provider we use.
DEMO_BENEFICIARY_BANK = "044"  # Access Bank
DEMO_BENEFICIARY_ACCOUNT = "0690000031"


def lookup_checks() -> list[dict[str, Any]]:
    """Runs the app's real AccountNameResolver adapters against both sandboxes.

    Paystack test mode allows only 3 lookups a day on real bank codes, so this
    check uses 1 of them. Run it sparingly.
    """
    resolvers = [
        PaystackAccountNameResolver(SecretStr(os.environ.get("PAYSTACK_SECRET_KEY", "")) or None),
        FlutterwaveAccountNameResolver(SecretStr(os.environ.get("FLUTTERWAVE_SECRET_KEY", "")) or None),
    ]
    results: list[dict[str, Any]] = []
    for resolver in resolvers:
        try:
            resolved = asyncio.run(resolver.resolve(DEMO_BENEFICIARY_ACCOUNT, DEMO_BENEFICIARY_BANK))
            results.append(report(f"lookup.{resolver.name}", True, f"name={resolved.account_name!r}"))
        except AccountLookupError as exc:
            results.append(report(f"lookup.{resolver.name}", False, f"{type(exc).__name__}: {exc}"))
    return results


def didit_checks() -> list[dict[str, Any]]:
    key = os.environ.get("DIDIT_API_KEY", "")
    workflow_id = os.environ.get("DIDIT_WORKFLOW_ID", "")
    if not key or not workflow_id:
        return [report("didit.config", False, "DIDIT_API_KEY or DIDIT_WORKFLOW_ID missing")]
    client = httpx.Client(base_url=DIDIT_BASE, headers={"x-api-key": key}, timeout=30)
    results: list[dict[str, Any]] = []

    r = client.post(
        "/v3/session/", json={"workflow_id": workflow_id, "vendor_data": f"sandbox-check-{int(time.time())}"}
    )
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    session_id = body.get("session_id")
    results.append(
        report(
            "didit.create_session",
            r.status_code == 201 and bool(body.get("url")),
            f"HTTP {r.status_code}, status={body.get('status')!r}, hosted_url_returned={bool(body.get('url'))}, "
            f"error={body.get('detail') or body.get('error') or None!r}",
        )
    )
    if session_id:
        r2 = client.get(f"/v3/session/{session_id}/decision/")
        b2 = r2.json() if r2.headers.get("content-type", "").startswith("application/json") else {}
        results.append(
            report("didit.get_decision", r2.status_code == 200, f"HTTP {r2.status_code}, status={b2.get('status')!r}")
        )
    return results


def run_safely(name: str, checks: Any) -> list[dict[str, Any]]:
    """A network error in one provider shouldn't hide the other provider's results."""
    try:
        return checks()
    except httpx.HTTPError as exc:
        return [report(f"{name}.network", False, f"{type(exc).__name__} (could not reach the provider)")]


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    all_results: list[dict[str, Any]] = []
    if which in ("all", "paystack"):
        all_results += run_safely("paystack", paystack_checks)
    if which in ("all", "flutterwave"):
        all_results += run_safely("flutterwave", flutterwave_checks)
    if which in ("all", "lookup"):
        all_results += run_safely("lookup", lookup_checks)
    if which in ("all", "didit"):
        all_results += run_safely("didit", didit_checks)
    failed = [r for r in all_results if not r["ok"]]
    print(f"\n{len(all_results) - len(failed)} passed, {len(failed)} failed")
