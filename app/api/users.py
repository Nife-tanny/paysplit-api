"""The signed-in customer's own account (/v1/me). Profile, country and phone arrive in stage 3."""

from fastapi import APIRouter

from app.api.auth import E401
from app.api.deps import CurrentUser
from app.schemas.auth import UserResponse

router = APIRouter(prefix="/v1", tags=["Me"])


@router.get("/me", response_model=UserResponse, responses=E401, summary="My account")
def me(current: CurrentUser) -> UserResponse:
    user = current.account
    return UserResponse(
        id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        email_verified=user.is_email_verified,
        created_at=user.created_at,
    )
