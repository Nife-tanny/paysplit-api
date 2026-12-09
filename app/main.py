"""FastAPI application entry point.

`uvicorn app.main:app` starts the server. create_app() builds the app so tests
can create a fresh instance too.
"""

import sentry_sdk
from fastapi import FastAPI

from app import __version__
from app.api import (
    admin_auth,
    admin_ledger,
    admin_payins,
    admin_views,
    auth,
    beneficiaries,
    dashboard,
    health,
    history,
    kyc,
    notifications,
    payouts,
    salary,
    scheduler,
    split_rules,
    splits,
    users,
    wallets,
    webhooks,
)
from app.core.config import get_settings
from app.core.errors import ErrorResponse, register_error_handlers
from app.core.logging import configure_logging, get_logger
from app.core.middleware import RequestIdMiddleware

API_DESCRIPTION = """
PaySplit routes a user's **confirmed** salary into savings wallets and external
beneficiaries, following rules the user sets.

**Money** is always an integer number of kobo (1 NGN = 100 kobo), with the
currency stated explicitly. Floats are never used for money.

**Errors** always use the same shape: `{"error": {"code", "message", "details", "request_id"}}`.

**Authentication**: sign in at `POST /v1/auth/login` and send the access token as
`Authorization: Bearer <access_token>`. Access tokens last 15 minutes; get a new pair with
`POST /v1/auth/refresh` (refresh tokens rotate on every use). Admins use the separate
`/v1/admin/auth/*` endpoints; customer and admin tokens are not interchangeable.

**Ledger**: every money movement is a balanced double-entry transaction with a unique
reference. Balances are always calculated from the ledger, never stored or edited.

**Lists** are paginated with `limit` (1-100, default 20) and `offset`, and return
`{"data": [...], "pagination": {"limit", "offset", "total"}}`.

**Onboarding and verification**: sign up → verify email → `PUT /v1/me/profile` (country, phone) →
`POST /v1/kyc/sessions` (BVN or NIN + liveness on the provider's page). Until KYC is `approved`,
configuration is allowed but every action that executes or moves money answers `403 kyc_required`;
`GET /v1/me/eligibility` explains what is blocked, why, and the limits for your tier.

**Beneficiaries and split rules**: `POST /v1/beneficiaries` looks up the account holder's name
(Flutterwave, then Paystack; each account looked up once) and saves it, or saves it as
`unverified` if no provider can answer. Split rules are created as drafts, reviewed with GET and
activated with `{"confirm": true}` (KYC required). Percentages are basis points (2500 = 25%).

**Salary**: a verified user opens a dedicated salary account (`POST /v1/salary-account`, a Flutterwave
static virtual account). Incoming payments are credited only after Flutterwave's verify API confirms
them (webhook `/webhooks/flutterwave`, or the admin "check" endpoint), exactly once per provider
transaction. Admins can trigger a real test-mode pay-in with `POST /v1/admin/salary-payins`
(`Idempotency-Key` header required).

**Splits**: a confirmed salary payment runs the user's active rules once (priority order,
percentages of the original salary rounded down, a rule that can't be fully funded is skipped,
the rest stays in the salary account). Run Now is preview first (`POST /v1/splits/run-now/preview`),
then confirm with the preview token. History: `GET /v1/splits`. Wallet money can be moved back with
`POST /v1/wallets/{id}/move-to-salary` (FR-11).

**Scheduler and notifications**: background jobs (missed splits, pay-in and payout reconciliation, daily ledger
integrity check, upcoming-split reminders, monthly summary) run on `POST /v1/internal/scheduler/tick`, called every 10
minutes by an external schedule with the `X-Scheduler-Token` header; admins can run them with
`POST /v1/admin/scheduler/run` and see runs at `GET /v1/admin/scheduler/runs`.

**Notifications** (in-app + email): new sign-in, verification result, salary received, split executed (full or partial),
insufficient funds, transfer retrying / failed, a receipt per successful transfer, upcoming split, monthly summary.
`GET /v1/notifications` (filter by `kind`, `category`, `unread_only`), mark read. Emails are queued with the event and
sent right after (retried if the email provider fails). `GET/PATCH /v1/me/notification-preferences` turns optional
emails off; security and service notices (new sign-in, verification result, failed transfer) are always sent.

**History, statements, dashboard**: `GET /v1/transactions` lists every money movement from the ledger (filters:
type, status, wallet, beneficiary, dates, search); `GET /v1/transactions/{id}/receipt` (+ `.pdf`) for successful ones;
`GET /v1/statements?from=&to=&format=json|csv|pdf` with running balance; `GET /v1/dashboard` and `GET /v1/balances`;
`POST /v1/me/export` downloads all your data (password required).

**Rate limits**: sensitive endpoints answer `429` with a `Retry-After` header when called too often.
"""


# Shown as section headings in /docs, in the order a user meets them (onboarding -> money -> admin).
OPENAPI_TAGS = [
    {"name": "Health", "description": "Liveness check (used by Render and the keep-alive schedule)."},
    {"name": "Auth", "description": "Sign up, verify email, sign in, refresh, sessions, password reset (FR-01)."},
    {"name": "Me", "description": "Profile, onboarding progress, eligibility and limits, expected salary date."},
    {"name": "Identity verification (KYC)", "description": "BVN or NIN + liveness on Didit's hosted page (FR-04-06)."},
    {"name": "Wallets", "description": "Internal savings pots, balances from the ledger (FR-09-11)."},
    {"name": "Beneficiaries", "description": "External bank accounts with account-name lookup (FR-12-13)."},
    {"name": "Split rules", "description": "Draft, review, activate, pause; priority 1-10 (FR-14-17)."},
    {"name": "Salary account", "description": "Flutterwave static virtual account and received salary (FR-07)."},
    {"name": "Splits", "description": "Automatic splits, Run Now (preview, then confirm), history (FR-18-20)."},
    {"name": "Payouts", "description": "Bank transfers to beneficiaries, with every attempt (FR-28)."},
    {"name": "Transactions", "description": "History, receipts and statements from the ledger (FR-22-23)."},
    {"name": "Dashboard", "description": "Dashboard, balances and data export (FR-21)."},
    {"name": "Notifications", "description": "In-app notifications, monthly summary, preferences."},
    {"name": "Webhooks", "description": "Signed provider callbacks (Flutterwave, Didit). Not for API clients."},
    {"name": "Scheduler", "description": "Machine-to-machine tick (X-Scheduler-Token)."},
    {"name": "Admin auth", "description": "Separate admin sign-in; admins are created only by a CLI script (FR-29)."},
    {"name": "Admin views", "description": "Users, salary transactions, platform numbers (FR-30-31, FR-33)."},
    {"name": "Admin salary pay-ins", "description": "Test-mode pay-ins to verified users (FR-32)."},
    {"name": "Admin splits", "description": "Every split run with its breakdown (FR-32)."},
    {"name": "Admin payouts", "description": "Transfers, setup check, reconcile one transfer."},
    {"name": "Admin scheduler", "description": "Run background jobs now and see their history."},
    {"name": "Admin ledger", "description": "Ledger integrity check (FR-27)."},
]


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    if settings.sentry_dsn:
        # send_default_pii=False: Sentry must not receive user emails, IPs or request bodies.
        sentry_sdk.init(
            dsn=settings.sentry_dsn.get_secret_value(),
            environment=settings.environment,
            release=__version__,
            send_default_pii=False,
            traces_sample_rate=0.0,
        )

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description=API_DESCRIPTION,
        openapi_tags=OPENAPI_TAGS,
        # "Try it out" in /docs calls this deployment (Render sets RENDER_EXTERNAL_URL).
        servers=[{"url": settings.base_url, "description": "This deployment"}],
        # Every endpoint documents the shared error shape.
        responses={422: {"model": ErrorResponse, "description": "Validation error"}},
    )
    app.add_middleware(RequestIdMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(webhooks.router)
    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(kyc.router)
    app.include_router(wallets.router)
    app.include_router(beneficiaries.banks_router)
    app.include_router(beneficiaries.router)
    app.include_router(split_rules.router)
    app.include_router(salary.router)
    app.include_router(splits.router)
    app.include_router(splits.wallet_move_router)
    app.include_router(admin_auth.router)
    app.include_router(admin_ledger.router)
    app.include_router(admin_payins.router)
    app.include_router(splits.admin_router)
    app.include_router(payouts.router)
    app.include_router(payouts.admin_router)
    app.include_router(notifications.router)
    app.include_router(notifications.summary_router)
    app.include_router(scheduler.internal_router)
    app.include_router(scheduler.admin_router)
    app.include_router(dashboard.router)
    app.include_router(history.router)
    app.include_router(history.statements_router)
    app.include_router(admin_views.router)

    get_logger(__name__).info("app_started", environment=settings.environment, version=__version__)
    return app


app = create_app()
