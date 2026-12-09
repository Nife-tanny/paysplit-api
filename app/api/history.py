"""Transaction history, details, receipts and statements (FR-22, FR-23), stage 9.

Every endpoint filters by the signed-in user in the database query, so another user's
transaction or wallet answers 404 exactly like a missing one (FR-26).
"""

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response

from app.api.auth import E401, E403
from app.api.deps import CurrentUser, DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.rate_limit import RateLimit
from app.db.base import utcnow
from app.schemas.common import Money, PageParams, Pagination, page_params
from app.schemas.history import (
    PartyResponse,
    ReceiptResponse,
    StatementResponse,
    TransactionDetail,
    TransactionListResponse,
    TransactionSummary,
)
from app.services import documents, history
from app.services.history import Filters, TxnStatus, TxnType

router = APIRouter(prefix="/v1/transactions", tags=["Transactions"])
statements_router = APIRouter(prefix="/v1/statements", tags=["Transactions"])

Page = Annotated[PageParams, Depends(page_params)]
AUTH_ERRORS = {**E401, **E403}
E404 = {404: {"model": ErrorResponse, "description": "Not found, or not yours"}}
# Generating files costs CPU: keep it reasonable per client.
DOWNLOAD_RATE = Depends(RateLimit("downloads", limit=30, window_seconds=60))


@router.get(
    "",
    response_model=TransactionListResponse,
    responses=AUTH_ERRORS,
    summary="Transaction history (FR-22)",
    description="Every movement of your money, newest first: salary received, wallet allocations, beneficiary "
    "transfers (with their latest status), moves from wallets back to salary, and reversals of failed transfers. "
    "Failed and reversed items stay visible. Filters: `type`, `status`, `wallet_id`, `beneficiary_id`, `from`/`to` "
    "(Lagos dates, inclusive), `q` (searches description and reference).",
)
def list_transactions(
    current: CurrentUser,
    db: DbSession,
    page: Page,
    type: Annotated[TxnType | None, Query()] = None,  # noqa: A002 - the API's field name
    status: Annotated[TxnStatus | None, Query()] = None,
    wallet_id: Annotated[uuid.UUID | None, Query()] = None,
    beneficiary_id: Annotated[uuid.UUID | None, Query()] = None,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    q: Annotated[str | None, Query(min_length=2, max_length=100)] = None,
) -> TransactionListResponse:
    filters = Filters(type, status, wallet_id, beneficiary_id, date_from, date_to, q)
    rows, total = history.list_transactions(db, current.account.id, filters, limit=page.limit, offset=page.offset)
    return TransactionListResponse(
        data=[TransactionSummary(**TransactionSummary.fields_of(v)) for v in rows],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )


@router.get(
    "/{transaction_id}",
    response_model=TransactionDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="Transaction details (FR-23)",
    description="Reference, type, amount, status, source and destination, the split rule and run behind it, the "
    "provider's reference, fees, and for failed or pending transfers the reason and next step.",
)
def get_transaction(transaction_id: uuid.UUID, current: CurrentUser, db: DbSession) -> TransactionDetail:
    return TransactionDetail.of(history.get_transaction(db, current.account.id, transaction_id))


def _receipt_view(db: DbSession, user_id: uuid.UUID, transaction_id: uuid.UUID) -> history.TxnView:
    view = history.get_transaction(db, user_id, transaction_id)
    if not view.receipt_available:
        raise AppError(
            "receipt_unavailable",
            "Receipts are only available for successful transactions. This one is " + view.status.value + ".",
            409,
        )
    return view


@router.get(
    "/{transaction_id}/receipt",
    response_model=ReceiptResponse,
    responses={**AUTH_ERRORS, **E404, 409: {"model": ErrorResponse, "description": "Not successful (yet)"}},
    summary="Receipt for a successful transaction (FR-23)",
    description="Built from the ledger record. `pdf_url` downloads the same receipt as a PDF.",
)
def get_receipt(transaction_id: uuid.UUID, current: CurrentUser, db: DbSession) -> ReceiptResponse:
    v = _receipt_view(db, current.account.id, transaction_id)
    return ReceiptResponse(
        receipt_number=documents.receipt_number(v),
        transaction_id=v.id,
        reference=v.reference,
        status=v.status,
        amount=Money.of(v.amount_kobo, v.currency),
        fee=Money.of(v.fee_kobo, v.currency),
        date=v.created_at,
        source=PartyResponse.of(v.source),
        destination=PartyResponse.of(v.destination),
        description=v.description,
        provider_reference=v.provider_reference,
        test_payin=bool(v.extra.get("test_payin")),
        pdf_url=f"/v1/transactions/{v.id}/receipt.pdf",
    )


@router.get(
    "/{transaction_id}/receipt.pdf",
    responses={
        **AUTH_ERRORS,
        **E404,
        409: {"model": ErrorResponse},
        200: {"content": {"application/pdf": {}}, "description": "The receipt as a PDF file"},
    },
    response_class=Response,
    summary="Download a receipt as PDF",
    dependencies=[DOWNLOAD_RATE],
)
def get_receipt_pdf(transaction_id: uuid.UUID, current: CurrentUser, db: DbSession) -> Response:
    v = _receipt_view(db, current.account.id, transaction_id)
    return Response(
        documents.receipt_pdf(v),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="paysplit-receipt-{documents.receipt_number(v)}.pdf"'},
    )


@statements_router.get(
    "",
    response_model=StatementResponse,
    responses={
        **AUTH_ERRORS,
        **E404,
        422: {"model": ErrorResponse},
        200: {"content": {"text/csv": {}, "application/pdf": {}}, "description": "JSON, CSV or PDF"},
    },
    summary="Account statement for a period (FR-22, FR-23)",
    description="Your salary account (default) or one wallet (`wallet_id`), between two Lagos dates (inclusive, at "
    "most 366 days), with opening balance, every movement, a running balance and the closing balance. Totals always "
    "reconcile: opening + in - out = closing. `format=csv` or `format=pdf` downloads a file.",
    dependencies=[DOWNLOAD_RATE],
)
def get_statement(
    current: CurrentUser,
    db: DbSession,
    date_from: Annotated[date, Query(alias="from")],
    date_to: Annotated[date, Query(alias="to")],
    wallet_id: Annotated[uuid.UUID | None, Query()] = None,
    format: Annotated[Literal["json", "csv", "pdf"], Query()] = "json",  # noqa: A002
) -> Response | StatementResponse:
    result = history.statement(
        db, current.account.id, date_from=date_from, date_to=date_to, wallet_id=wallet_id, now=utcnow()
    )
    name = f"paysplit-statement-{date_from.isoformat()}-{date_to.isoformat()}"
    if format == "csv":
        return Response(
            documents.statement_csv(result),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{name}.csv"'},
        )
    if format == "pdf":
        return Response(
            documents.statement_pdf(result),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'},
        )
    return StatementResponse.of(result)
