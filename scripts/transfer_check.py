"""One real Flutterwave TEST transfer through the Fixie proxy, using PaySplit's own adapter (stage 7).

Run it on your laptop once FIXIE_URL is set and Fixie's two IPs are whitelisted in Flutterwave:

    python scripts/transfer_check.py

It reads FLUTTERWAVE_SECRET_KEY, FIXIE_URL and FLUTTERWAVE_TEST_TRANSFER_MOCK from your .env (or
the environment), refuses to run with a live key, sends ₦100 to Flutterwave's test account
(Access Bank 044 / 0690000031) with a fresh reference, sends the SAME reference again (Flutterwave
must refuse it), then checks the status every 30 seconds for up to 2 minutes.

Cost: about 6 of Fixie's 500 free monthly requests. It never prints the proxy URL or any key.
"""

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.config import get_settings  # noqa: E402
from app.providers.registry import build_flutterwave  # noqa: E402
from app.providers.types import Money, ProviderError, TransferNotSent, TransferRequest, TransferStatus  # noqa: E402


async def main() -> int:
    settings = get_settings()
    provider = build_flutterwave()
    setup = provider.transfer_setup()
    print("Setup:", setup)  # booleans and names only, never secrets
    if not provider.is_test_mode:
        print("Refusing: this check only runs with a Flutterwave TEST key (FLWSECK_TEST-...).")
        return 2
    if settings.fixie_url is None:
        print("FIXIE_URL is not set: transfers are refused by design (they never go direct).")
        return 2

    request = TransferRequest(
        reference=f"psck_{int(time.time())}_transfer",
        bank_code="044",
        account_number="0690000031",
        account_name="Forrest Green",
        amount=Money(10_000),  # ₦100.00
        narration="PaySplit stage 7 transfer check",
    )
    try:
        result = await provider.transfer(request)
    except TransferNotSent as exc:
        print(f"NOT SENT ({exc.code}): {exc}")
        return 1
    except ProviderError as exc:
        print(f"UNCERTAIN: {exc}. Check the status below before trying again.")
        result = None
    if result is not None:
        print(f"Sent: status={result.status.value} ({result.provider_status}), id={result.provider_transfer_id}")

    try:
        await provider.transfer(request)
        print("WARNING: Flutterwave accepted the same reference twice")
    except TransferNotSent as exc:
        print(f"Same reference again -> refused ({exc.code}), as expected")
    except ProviderError as exc:
        print(f"Same reference again -> refused ({exc}), as expected")

    for _ in range(4):
        await asyncio.sleep(30)
        status = await provider.verify_transfer(request.reference)
        if status is None:
            print("Status: Flutterwave has no record of this reference yet")
            continue
        print(f"Status: {status.status.value} ({status.provider_status}) fee_kobo={status.fee_kobo}")
        if status.status in (TransferStatus.SUCCESS, TransferStatus.FAILED):
            return 0
    print("Still pending after 2 minutes (test transfers without a mock suffix never finish).")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
