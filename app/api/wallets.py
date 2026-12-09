"""Wallet endpoints (/v1/wallets). FR-09, FR-10.

All endpoints need a signed-in customer with a verified email. KYC approval is
NOT required: FR-06 allows wallet configuration before KYC. Money only moves
into wallets through the split engine (stage 6), never through these endpoints.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentUser, DbSession
from app.core.errors import ErrorResponse
from app.core.rate_limit import RateLimit
from app.models.ledger import Side
from app.models.wallet import WalletCategory
from app.schemas.common import Money, PageParams, Pagination, page_params
from app.schemas.wallets import (
    CategoryResponse,
    CreateWalletRequest,
    TargetProgress,
    UpdateWalletRequest,
    WalletActivityItem,
    WalletActivityResponse,
    WalletDetail,
    WalletListResponse,
    WalletSummary,
)
from app.services import wallets
from app.services.wallets import WalletView

router = APIRouter(prefix="/v1/wallets", tags=["Wallets"])

E404 = {404: {"model": ErrorResponse, "description": "Wallet not found (or not yours)"}}
E409 = {409: {"model": ErrorResponse, "description": "Conflict (name taken, wallet not empty, limit reached...)"}}
AUTH_ERRORS = {**E401, **E403}

Page = Annotated[PageParams, Depends(page_params)]


def _target(view: WalletView) -> TargetProgress | None:
    target = view.wallet.target_amount_kobo
    if target is None:
        return None
    currency = view.wallet.currency
    # Integer maths: floor(balance * 100 / target). Capped at 100 for display.
    percent = min(100, max(0, view.balance_kobo) * 100 // target)
    return TargetProgress(
        target=Money.of(target, currency),
        progress_percent=percent,
        reached=view.balance_kobo >= target,
        remaining=Money.of(max(0, target - view.balance_kobo), currency),
    )


def _summary_fields(view: WalletView) -> dict:
    wallet = view.wallet
    return {
        "id": wallet.id,
        "name": wallet.name,
        "category": WalletCategory(wallet.category),
        "description": wallet.description,
        "currency": wallet.currency,
        "balance": Money.of(view.balance_kobo, wallet.currency),
        "target": _target(view),
        "status": "deleted" if wallet.is_deleted else "active",
        "created_at": wallet.created_at,
        "updated_at": wallet.updated_at,
        "deleted_at": wallet.deleted_at,
    }


def _detail(view: WalletView) -> WalletDetail:
    currency = view.wallet.currency
    return WalletDetail(
        **_summary_fields(view),
        total_allocated=Money.of(view.total_allocated_kobo, currency),
        total_moved_to_salary=Money.of(view.total_moved_to_salary_kobo, currency),
        pending=Money.of(0, currency),
        split_rule_id=view.split_rule_id,
    )


@router.get("/categories", response_model=CategoryResponse, responses=AUTH_ERRORS, summary="Wallet categories")
def list_categories(current: CurrentUser) -> CategoryResponse:
    return CategoryResponse(data=list(WalletCategory))


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=WalletDetail,
    responses={**AUTH_ERRORS, **E409},
    summary="Create a wallet (FR-09)",
    description=(
        "Creates a wallet with a zero balance. `target_amount_kobo` is optional and informational. "
        f"Names must be unique among your active wallets (case-insensitive). "
        f"At most {wallets.MAX_ACTIVE_WALLETS} active wallets. Allowed before KYC approval."
    ),
    dependencies=[Depends(RateLimit("wallet_create", limit=30, window_seconds=60))],
)
def create_wallet(body: CreateWalletRequest, current: CurrentUser, db: DbSession, ctx: Ctx) -> WalletDetail:
    view = wallets.create_wallet(
        db,
        ctx,
        current.account.id,
        name=body.name,
        category=body.category,
        target_amount_kobo=body.target_amount_kobo,
        description=body.description,
    )
    return _detail(view)


@router.get(
    "",
    response_model=WalletListResponse,
    responses=AUTH_ERRORS,
    summary="List my wallets (FR-09)",
    description="Oldest first. Deleted wallets are hidden unless `include_deleted=true`.",
)
def list_wallets(
    current: CurrentUser,
    db: DbSession,
    page: Page,
    category: Annotated[WalletCategory | None, Query(description="Only wallets in this category.")] = None,
    include_deleted: Annotated[bool, Query(description="Also return deleted (archived) wallets.")] = False,
) -> WalletListResponse:
    views, total = wallets.list_wallets(
        db,
        current.account.id,
        category=category,
        include_deleted=include_deleted,
        limit=page.limit,
        offset=page.offset,
    )
    return WalletListResponse(
        data=[WalletSummary(**_summary_fields(view)) for view in views],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )


@router.get(
    "/{wallet_id}",
    response_model=WalletDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="Wallet details (FR-10)",
    description="Balance and totals are calculated from the ledger. Deleted wallets stay readable.",
)
def get_wallet(wallet_id: uuid.UUID, current: CurrentUser, db: DbSession) -> WalletDetail:
    return _detail(wallets.get_wallet(db, current.account.id, wallet_id))


@router.patch(
    "/{wallet_id}",
    response_model=WalletDetail,
    responses={**AUTH_ERRORS, **E404, **E409},
    summary="Edit a wallet (FR-09)",
    description='Send only the fields to change. `"target_amount_kobo": null` removes the target.',
)
def update_wallet(
    wallet_id: uuid.UUID, body: UpdateWalletRequest, current: CurrentUser, db: DbSession, ctx: Ctx
) -> WalletDetail:
    # exclude_unset: fields the client didn't send are left out, so we can tell
    # "remove the target" (sent as null) from "don't touch the target" (not sent).
    changes = body.model_dump(exclude_unset=True)
    return _detail(wallets.update_wallet(db, ctx, current.account.id, wallet_id, changes))


@router.delete(
    "/{wallet_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**AUTH_ERRORS, **E404, **E409},
    summary="Delete (archive) a wallet (FR-09)",
    description=(
        "Refused with `409 wallet_not_empty` while the wallet holds money, and with "
        "`409 destination_has_rule` while a split rule still points at it. A deleted wallet keeps its "
        "history: it can still be read (and listed with `include_deleted=true`) but accepts no money."
    ),
)
def delete_wallet(wallet_id: uuid.UUID, current: CurrentUser, db: DbSession, ctx: Ctx) -> Response:
    wallets.delete_wallet(db, ctx, current.account.id, wallet_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{wallet_id}/activity",
    response_model=WalletActivityResponse,
    responses={**AUTH_ERRORS, **E404},
    summary="Wallet activity (FR-10)",
    description="Every ledger line on this wallet, newest first.",
)
def wallet_activity(wallet_id: uuid.UUID, current: CurrentUser, db: DbSession, page: Page) -> WalletActivityResponse:
    rows, total = wallets.wallet_activity(db, current.account.id, wallet_id, limit=page.limit, offset=page.offset)
    return WalletActivityResponse(
        data=[
            WalletActivityItem(
                entry_id=entry.id,
                transaction_id=txn.id,
                reference=txn.reference,
                kind=txn.kind,
                # Wallets are credit-normal: a credit adds money, a debit takes it out.
                direction="in" if entry.direction == Side.CREDIT.value else "out",
                amount=Money.of(entry.amount_kobo, entry.currency),
                description=txn.description,
                reverses_transaction_id=txn.reverses_transaction_id,
                created_at=entry.created_at,
            )
            for entry, txn in rows
        ],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )
