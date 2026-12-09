"""Webhook receivers: providers call these URLs to tell us something happened.

A webhook is a "reverse API call": instead of us asking Paystack "did the
salary arrive yet?" every minute, Paystack calls our URL the moment it does.

Every request: verify the signature on the raw body (401 if wrong), turn the
payload into a normalized WebhookEvent, then:
- KYC events (stage 3): recorded once in webhook_events (duplicates are answered
  200 "duplicate" and change nothing) and applied to the user's verification.
- Pay-in events (stage 5): the payment is re-read from the provider's verify API (the
  webhook body is never trusted for amounts), then credited exactly once. If the provider
  can't be reached we answer 503, so the provider retries later.
- Transfer events (stage 7): a hint only. The payout is looked up by our reference, the status is
  re-read from the provider (through the transfer proxy), then applied; final statuses never move
  back. Duplicates are answered "duplicate" without calling the provider. 503 if the provider
  can't be asked, so it sends the event again.
After a pay-in is handled, the payout worker runs in the background so the split's transfers go
out within seconds.

We answer 200 for events we deliberately ignore (unknown session, stale event),
because a non-2xx answer only makes the provider retry something we will never use.
The payload itself is never logged: it can contain names and dates of birth.
"""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.api.deps import DbSession, Mailer
from app.core.errors import ErrorResponse
from app.core.logging import get_logger
from app.providers.payments import PaymentProvider
from app.providers.registry import get_payment_router, get_webhook_lookup
from app.providers.router import RegionRouter
from app.providers.types import InvalidWebhookSignature, ProviderError, WebhookEventType, WebhookNotConfigured
from app.providers.verification import VerificationProvider
from app.services import kyc, notifications, payins, payouts

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])
logger = get_logger(__name__)


class WebhookAck(BaseModel):
    received: bool
    outcome: str | None = Field(
        default=None,
        description="What we did: applied, duplicate, unchanged, ignored_stale, ignored_unknown_session...",
    )


# Event types this stage stores and acts on. Payment events arrive in stages 5 and 7.
_RECORDED_TYPES = (WebhookEventType.KYC_UPDATED, WebhookEventType.IGNORED)


@router.post(
    "/{provider}",
    response_model=WebhookAck,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
    summary="Receive a signed provider webhook (flutterwave, didit)",
)
async def receive_webhook(
    provider: str,
    request: Request,
    db: DbSession,
    lookup: Annotated[Callable[[str], VerificationProvider | PaymentProvider | None], Depends(get_webhook_lookup)],
    payment_router: Annotated[RegionRouter, Depends(get_payment_router)],
    background: BackgroundTasks,
    mailer: Mailer,
) -> WebhookAck:
    adapter = lookup(provider)
    if adapter is None:
        raise HTTPException(status_code=404, detail="Unknown webhook provider.")
    # The RAW bytes must be used for the signature check: parsing and re-encoding
    # the JSON could change spacing or key order and break the signature.
    raw_body = await request.body()
    try:
        event = adapter.handle_webhook(request.headers, raw_body)
    except InvalidWebhookSignature as exc:
        logger.warning("webhook_rejected", provider=provider, reason=str(exc))
        raise HTTPException(status_code=401, detail="Invalid webhook signature.") from exc
    except WebhookNotConfigured as exc:
        logger.error("webhook_not_configured", provider=provider, reason=str(exc))
        raise HTTPException(status_code=503, detail="Webhook receiver is not configured.") from exc

    outcome = None
    if event.type is WebhookEventType.PAYIN_CONFIRMED and isinstance(adapter, PaymentProvider):
        # Only the provider that holds our salary accounts can credit salary (not Paystack's probe).
        if adapter.name in payment_router.payment_provider_names:
            outcome = await _handle_payin(adapter, event, db)
            # A credited salary may have produced beneficiary payouts: send them now, after we answer.
            background.add_task(payouts.process_due_in_background, payment_router.payments_for)
        else:
            outcome = "ignored_not_payin_provider"
    elif event.type is WebhookEventType.TRANSFER_UPDATED and isinstance(adapter, PaymentProvider):
        if adapter.name in payment_router.payment_provider_names:
            try:
                outcome = await payouts.handle_transfer_webhook(db, adapter, event)
            except payouts.TransferCheckUnavailable as exc:
                raise HTTPException(
                    status_code=503, detail="Could not confirm the transfer yet; please retry."
                ) from exc
        else:
            outcome = "ignored_not_payout_provider"
    elif event.type in _RECORDED_TYPES:
        result = await run_in_threadpool(kyc.handle_webhook_event, db, event)
        outcome = result.outcome
    logger.info(
        "webhook_received",
        provider=event.provider,
        event_type=event.type.value,
        dedupe_key=event.dedupe_key,
        status=event.data.get("status"),
        outcome=outcome,
    )
    # Any notification this event created (salary received, split result, receipt, verification
    # result...) is emailed right after we answer. Runs after the payout worker above.
    background.add_task(notifications.deliver_in_background, mailer)
    return WebhookAck(received=True, outcome=outcome)


async def _handle_payin(adapter: PaymentProvider, event, db: DbSession) -> str:  # noqa: ANN001
    transaction_id = event.data.get("transaction_id")
    if not transaction_id:
        return "ignored_no_transaction_id"
    try:
        # Never trust the webhook body for money: ask the provider what really happened.
        result = await adapter.verify_payin(str(transaction_id))
    except ProviderError as exc:
        logger.warning("payin_verify_failed", provider=event.provider, reason=str(exc))
        raise HTTPException(status_code=503, detail="Could not verify the payment yet; please retry.") from exc
    return (await run_in_threadpool(payins.handle_webhook, db, event, result)).outcome
