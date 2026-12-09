"""Request and response shapes for the auth endpoints.

Pydantic checks every request against these before our code runs: wrong
types, missing fields, bad emails and weak passwords are rejected with a 422
in the standard error format. The rules are also published in the OpenAPI spec
so the frontend can show them (FR-01: "password requirements must be displayed").
"""

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, StringConstraints, model_validator

# Human-readable rules (not a password).
PASSWORD_RULES = "8 to 128 characters, with at least one uppercase letter, one lowercase letter and one number."  # noqa: S105


def _check_password_strength(value: str) -> str:
    problems = []
    if not re.search(r"[A-Z]", value):
        problems.append("an uppercase letter")
    if not re.search(r"[a-z]", value):
        problems.append("a lowercase letter")
    if not re.search(r"[0-9]", value):
        problems.append("a number")
    if problems:
        raise ValueError(f"Password must contain {', '.join(problems)}. Rules: {PASSWORD_RULES}")
    return value


NewPassword = Annotated[
    str,
    Field(min_length=8, max_length=128, description=f"Password rules: {PASSWORD_RULES}"),
    AfterValidator(_check_password_strength),
]
# Sign-in accepts any length up to the max: old rules may differ from new ones.
AnyPassword = Annotated[str, Field(min_length=1, max_length=128)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
OpaqueToken = Annotated[str, StringConstraints(strip_whitespace=True, min_length=20, max_length=200)]


class StrictModel(BaseModel):
    # Unknown fields are rejected, e.g. a client can't sneak in "is_admin": true.
    model_config = ConfigDict(extra="forbid")


class SignUpRequest(StrictModel):
    first_name: Name
    last_name: Name
    email: EmailStr
    password: NewPassword
    confirm_password: str = Field(max_length=128)

    @model_validator(mode="after")
    def _passwords_match(self) -> "SignUpRequest":
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm password do not match.")
        return self


class EmailOnlyRequest(StrictModel):
    email: EmailStr


class VerifyEmailRequest(StrictModel):
    token: OpaqueToken


class SignInRequest(StrictModel):
    email: EmailStr
    password: AnyPassword


class RefreshRequest(StrictModel):
    refresh_token: OpaqueToken


class ResetPasswordRequest(StrictModel):
    token: OpaqueToken
    new_password: NewPassword
    confirm_password: str = Field(max_length=128)

    @model_validator(mode="after")
    def _passwords_match(self) -> "ResetPasswordRequest":
        if self.new_password != self.confirm_password:
            raise ValueError("New password and confirm password do not match.")
        return self


class ChangePasswordRequest(StrictModel):
    current_password: AnyPassword
    new_password: NewPassword
    confirm_password: str = Field(max_length=128)

    @model_validator(mode="after")
    def _passwords_match(self) -> "ChangePasswordRequest":
        if self.new_password != self.confirm_password:
            raise ValueError("New password and confirm password do not match.")
        if self.new_password == self.current_password:
            raise ValueError("New password must be different from the current password.")
        return self


class MessageResponse(BaseModel):
    message: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_in: int = Field(description="Seconds until the access token expires.")
    refresh_token: str = Field(description="Send to /refresh to get a new pair. Rotates on every use.")
    refresh_token_expires_at: datetime
    session_id: uuid.UUID


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    email_verified: bool
    created_at: datetime


class AdminResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    phone: str | None
    created_at: datetime
    last_login_at: datetime | None


class SessionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime
    ip_address: str | None
    user_agent: str | None
    current: bool = Field(False, description="True for the session making this request.")


class SessionListResponse(BaseModel):
    data: list[SessionResponse]
