"""Helpers for the salary account / pay-in tests (stage 5)."""

import json
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.models import KycVerification, User
from app.providers.types import IdentifierType, VerifiedIdentity
from app.services import auth
from tests.stage4_helpers import FLW_HASH, approve_kyc

FAKE_NIN = "12345678901"  # a made-up test number: never a real one
ADMIN_EMAIL, ADMIN_PASSWORD = "ops@example.com", "Admin1Password"


def approve_with_identity(db: Session, fake_kyc, email: str = "ada@example.com", identity: bool = True) -> str:  # noqa: ANN001
    """Approve the user the way the KYC service would, with a decided Didit session. Returns the session id."""
    approve_kyc(db, email)
    user_id = db.scalar(select(User.id).where(User.email == email))
    session_id = f"sess-{uuid.uuid4().hex[:8]}"
    db.add(
        KycVerification(
            user_id=user_id,
            provider="didit",
            provider_session_id=session_id,
            state="approved",
            provider_status="Approved",
            hosted_url="https://verify.example/x",
            decided_at=utcnow(),
        )
    )
    db.commit()
    if identity:
        fake_kyc.identities[session_id] = VerifiedIdentity(IdentifierType.NIN, FAKE_NIN)
    return session_id


def admin_headers(api: TestClient, db: Session) -> dict[str, str]:
    auth.create_admin(db, email=ADMIN_EMAIL, password=ADMIN_PASSWORD, first_name="Ops", last_name="Admin")
    db.commit()
    tokens = api.post("/v1/admin/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}).json()
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def flw_webhook(
    api: TestClient,
    transaction_id: str,
    reference: str,
    *,
    amount: float = 1.0,
    status: str = "successful",
    secret: str | None = FLW_HASH,
):  # noqa: ANN201
    """Post a Flutterwave-shaped charge.completed webhook. `amount` in the BODY is ignored by design."""
    body = {
        "event": "charge.completed",
        "data": {
            "id": int(transaction_id),
            "tx_ref": reference,
            "amount": amount,
            "currency": "NGN",
            "status": status,
            "customer": {"email": "someone@example.com"},
            "created_at": "2026-12-09T14:34:59.000Z",
        },
    }
    headers = {"content-type": "application/json"}
    if secret is not None:
        headers["verif-hash"] = secret
    return api.post("/webhooks/flutterwave", content=json.dumps(body), headers=headers)
