"""Webhook receivers: providers call these URLs to tell us something happened.

A webhook is a "reverse API call": instead of us asking Paystack "did the
salary arrive yet?" every minute, Paystack calls our URL the moment it does.

Every request: verify the signature on the raw body (401 if wrong), turn the
payload into a normalized WebhookEvent, then:
- KYC events (stage 3): recorded once in webhook_events (duplicates are answered
  200 "duplicate" and change nothing) and applied to the user's verification.
- Payment events: still a probe until stage 5 (salary pay-in) and stage 7 (transfers).

We answer 200 for events we deliberately ignore (unknown session, stale event),
because a non-2xx answer only makes the provider retry something we will never use.
The payload itself is never logged: it can contain names and dates of birth.
"""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.api.deps import DbSession
from app.core.errors import ErrorResponse
from app.core.logging import get_logger
from app.providers.registry import get_webhook_provider
from app.providers.types import InvalidWebhookSignature, WebhookEventType, WebhookNotConfigured
from app.services import kyc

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
    summary="Receive a signed provider webhook (paystack, didit)",
)
async def receive_webhook(provider: str, request: Request, db: DbSession) -> WebhookAck:
    adapter = get_webhook_provider(provider)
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
    if event.type in _RECORDED_TYPES:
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
    return WebhookAck(received=True, outcome=outcome)
