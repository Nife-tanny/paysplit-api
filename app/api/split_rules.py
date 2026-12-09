"""Split rule endpoints (/v1/split-rules). FR-14 to FR-17.

Drafts, edits, pausing and deleting are configuration: allowed before KYC
approval (FR-06). Activating and resuming make a rule run on real salary, so
they need KYC approval (`require_eligible`), checked on the server.
Running rules (automatic split, Run Now) is stage 6.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.auth import E401, E403
from app.api.deps import AuthenticatedUser, Ctx, CurrentUser, DbSession, require_eligible
from app.core.errors import ErrorResponse
from app.core.rate_limit import RateLimit
from app.models.beneficiary import Beneficiary
from app.models.split_rule import AllocationType, RuleStatus
from app.schemas.beneficiaries import mask_account_number
from app.schemas.common import Money, PageParams, Pagination, page_params
from app.schemas.split_rules import (
    ConfirmRequest,
    CreateRuleRequest,
    RuleAllocation,
    RuleBlockerResponse,
    RuleDestination,
    RuleListResponse,
    RuleResponse,
    RulesSummaryResponse,
    UpdateRuleRequest,
    format_bps,
)
from app.services import split_rules
from app.services.eligibility import RestrictedAction
from app.services.split_rules import RuleView

router = APIRouter(prefix="/v1/split-rules", tags=["Split rules"])

Page = Annotated[PageParams, Depends(page_params)]
EligibleToActivate = Annotated[AuthenticatedUser, Depends(require_eligible(RestrictedAction.ACTIVATE_SPLIT_RULE))]

AUTH_ERRORS = {**E401, **E403}
E404 = {404: {"model": ErrorResponse, "description": "Rule (or destination) not found, or not yours"}}
E409 = {409: {"model": ErrorResponse, "description": "Conflict (see `error.code`)"}}
KYC_403 = {403: {"model": ErrorResponse, "description": "kyc_required (or profile_incomplete): activation needs KYC"}}
RULE_RATE = Depends(RateLimit("split_rule_write", limit=60, window_seconds=60))


def _allocation(view: RuleView) -> RuleAllocation:
    rule = view.rule
    if rule.allocation_type == AllocationType.FIXED.value:
        amount = Money.of(rule.fixed_amount_kobo or 0, rule.currency)
        return RuleAllocation(
            type=AllocationType.FIXED, fixed_amount=amount, description=f"{amount.formatted} from each salary"
        )
    bps = rule.percentage_bps or 0
    return RuleAllocation(
        type=AllocationType.PERCENTAGE,
        percentage_bps=bps,
        percentage=format_bps(bps),
        description=f"{format_bps(bps)} of each confirmed salary (rounded down to the kobo)",
    )


def _destination(view: RuleView) -> RuleDestination:
    d = view.destination
    common = {
        "type": view.rule.destination_type,
        "id": d.id,
        "name": d.name,
        "category": d.category,
        "status": "deleted" if d.is_deleted else "active",
    }
    if isinstance(d, Beneficiary):
        return RuleDestination(
            **common,
            bank_name=d.bank_name,
            account_number_masked=mask_account_number(d.account_number),
            account_name=d.account_name,
            name_status=d.name_status,
        )
    return RuleDestination(**common)


def _response(view: RuleView) -> RuleResponse:
    rule = view.rule
    return RuleResponse(
        id=rule.id,
        name=rule.name,
        status="deleted" if rule.is_deleted else RuleStatus(rule.status),
        destination=_destination(view),
        allocation=_allocation(view),
        priority=rule.priority,
        operational=view.operational,
        blockers=[RuleBlockerResponse(code=b.code, message=b.message) for b in view.blockers],
        activated_at=rule.activated_at,
        paused_at=rule.paused_at,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
        deleted_at=rule.deleted_at,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=RuleResponse,
    responses={**AUTH_ERRORS, **E404, **E409},
    summary="Create a split rule as a draft (FR-14, FR-15)",
    description=(
        "Saves a **draft**: nothing runs until you review it (GET) and activate it. One rule per wallet or "
        "beneficiary (`409 destination_has_rule` names the existing rule). Fixed rules use `fixed_amount_kobo`; "
        "percentage rules use `percentage_bps` (2500 = 25%) of the original confirmed salary. Allowed before KYC."
    ),
    dependencies=[RULE_RATE],
)
def create_rule(body: CreateRuleRequest, current: CurrentUser, db: DbSession, ctx: Ctx) -> RuleResponse:
    view = split_rules.create_rule(
        db,
        ctx,
        current.account,
        name=body.name,
        destination_type=body.destination_type,
        destination_id=body.destination_id,
        allocation_type=body.allocation_type,
        fixed_amount_kobo=body.fixed_amount_kobo,
        percentage_bps=body.percentage_bps,
        priority=body.priority,
    )
    return _response(view)


@router.get(
    "",
    response_model=RuleListResponse,
    responses=AUTH_ERRORS,
    summary="List my split rules in execution order (FR-17)",
    description=(
        "Sorted the way the engine runs them: priority 1 first, ties by the older rule. Filter with "
        "`status=active|paused|draft` (omit for all). `summary` totals the active rules."
    ),
)
def list_rules(
    current: CurrentUser,
    db: DbSession,
    page: Page,
    status_filter: Annotated[RuleStatus | None, Query(alias="status", description="Only rules in this status.")] = None,
    include_deleted: Annotated[bool, Query(description="Also return deleted rules.")] = False,
) -> RuleListResponse:
    views, total, totals = split_rules.list_rules(
        db, current.account, status=status_filter, include_deleted=include_deleted, limit=page.limit, offset=page.offset
    )
    return RuleListResponse(
        data=[_response(v) for v in views],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
        summary=RulesSummaryResponse(
            active_count=totals.active_count,
            active_percentage_bps=totals.active_percentage_bps,
            active_percentage=format_bps(totals.active_percentage_bps),
            active_fixed_total=Money.of(totals.active_fixed_kobo, "NGN"),
        ),
    )


@router.get(
    "/{rule_id}",
    response_model=RuleResponse,
    responses={**AUTH_ERRORS, **E404},
    summary="Review a split rule (FR-16, FR-17)",
    description="The full configuration to review before activating, plus `blockers` explaining why it can't run.",
)
def get_rule(rule_id: uuid.UUID, current: CurrentUser, db: DbSession) -> RuleResponse:
    return _response(split_rules.get_rule(db, current.account, rule_id))


@router.patch(
    "/{rule_id}",
    response_model=RuleResponse,
    responses={**AUTH_ERRORS, **E404, **E409},
    summary="Edit a split rule (FR-15, FR-17)",
    description=(
        "Change name, allocation or priority. The destination can't change. An active rule stays active; "
        "a new percentage must keep active percentages at or under 100% (`409 percentage_total_exceeded`)."
    ),
    dependencies=[RULE_RATE],
)
def update_rule(
    rule_id: uuid.UUID, body: UpdateRuleRequest, current: CurrentUser, db: DbSession, ctx: Ctx
) -> RuleResponse:
    changes = body.model_dump(exclude_unset=True)
    return _response(split_rules.update_rule(db, ctx, current.account, rule_id, changes))


@router.post(
    "/{rule_id}/activate",
    response_model=RuleResponse,
    responses={**AUTH_ERRORS, **KYC_403, **E404, **E409},
    summary="Activate a reviewed draft (FR-16)",
    description=(
        'Requires `{"confirm": true}` and KYC approval (`403 kyc_required` otherwise). Also refused if the '
        "destination was deleted, the beneficiary's name isn't verified, or active percentages would exceed "
        "100%. Activating does not move money: the rule runs when a confirmed salary arrives."
    ),
    dependencies=[RULE_RATE],
)
def activate_rule(
    rule_id: uuid.UUID, body: ConfirmRequest, current: EligibleToActivate, db: DbSession, ctx: Ctx
) -> RuleResponse:
    return _response(split_rules.activate_rule(db, ctx, current.account, rule_id))


@router.post(
    "/{rule_id}/pause",
    response_model=RuleResponse,
    responses={**AUTH_ERRORS, **E404, **E409},
    summary="Pause an active rule (FR-17)",
    description="Future splits skip it until resumed. Always allowed: stopping money never needs KYC.",
    dependencies=[RULE_RATE],
)
def pause_rule(rule_id: uuid.UUID, current: CurrentUser, db: DbSession, ctx: Ctx) -> RuleResponse:
    return _response(split_rules.pause_rule(db, ctx, current.account, rule_id))


@router.post(
    "/{rule_id}/resume",
    response_model=RuleResponse,
    responses={**AUTH_ERRORS, **KYC_403, **E404, **E409},
    summary="Resume a paused rule (FR-17)",
    description="Same checks as activation (KYC, destination, 100% cap).",
    dependencies=[RULE_RATE],
)
def resume_rule(rule_id: uuid.UUID, current: EligibleToActivate, db: DbSession, ctx: Ctx) -> RuleResponse:
    return _response(split_rules.resume_rule(db, ctx, current.account, rule_id))


@router.delete(
    "/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**AUTH_ERRORS, **E404},
    summary="Delete (archive) a rule (FR-17)",
    description="The rule stops running. Past split records keep pointing at it; list with `include_deleted=true`.",
    dependencies=[RULE_RATE],
)
def delete_rule(rule_id: uuid.UUID, current: CurrentUser, db: DbSession, ctx: Ctx) -> Response:
    split_rules.delete_rule(db, ctx, current.account, rule_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
