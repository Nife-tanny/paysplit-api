"""Webhook receivers: providers call these URLs to tell us something happened.

A webhook is a "reverse API call": instead of us asking Paystack "did the
salary arrive yet?" every minute, Paystack calls our URL the moment it does.

Stage 0: these are PROBES. They verify the signature, log the normalized event
type (never the payload, which can contain personal data) and answer 200.
Storing events, de-duplicating them and acting on them is added in stage 3
(Didit KYC result) and stage 5 (Paystack salary pay-in).
"""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.core.errors import ErrorResponse
from app.core.logging import get_logger
from app.providers.registry import get_webhook_provider
from app.providers.types import InvalidWebhookSignature, WebhookNotConfigured

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])
logger = get_logger(__name__)


class WebhookAck(BaseModel):
    received: bool


@router.post(
    "/{provider}",
    response_model=WebhookAck,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
    summary="Receive a signed provider webhook (paystack, didit)",
)
async def receive_webhook(provider: str, request: Request) -> WebhookAck:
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

    logger.info(
        "webhook_received",
        provider=event.provider,
        event_type=event.type.value,
        dedupe_key=event.dedupe_key,
        status=event.data.get("status"),
    )
    return WebhookAck(received=True)
