"""Create a PaySplit admin account. This is the ONLY way to create an admin (FR-29).

There is deliberately no HTTP endpoint for it: an attacker on the internet can't
reach this script, only someone with the database URL can run it.

Usage (from the repo root, with DATABASE_URL pointing at the target database):

    python scripts/create_admin.py --email admin@example.com --first-name Ada --last-name Obi

You are asked for the password twice (it is not shown and never goes into your
shell history). For automation only, you can set ADMIN_PASSWORD instead.

On Render's free plan there is no shell, so run this from your own computer with
DATABASE_URL set to the Neon connection string (see docs/deploy-render.md).
"""

import argparse
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # allow `python scripts/create_admin.py`

from pydantic import EmailStr, TypeAdapter, ValidationError  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.db.session import get_sessionmaker  # noqa: E402
from app.models import Admin  # noqa: E402
from app.schemas.auth import PASSWORD_RULES, NewPassword  # noqa: E402
from app.services.auth import create_admin, normalize_email  # noqa: E402


def read_password() -> str:
    from_env = os.environ.get("ADMIN_PASSWORD")
    if from_env:
        return from_env
    print(f"Password rules: {PASSWORD_RULES}")
    first = getpass.getpass("Admin password: ")
    if getpass.getpass("Repeat password: ") != first:
        sys.exit("Passwords do not match.")
    return first


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a PaySplit admin account.")
    parser.add_argument("--email", required=True)
    parser.add_argument("--first-name", required=True)
    parser.add_argument("--last-name", required=True)
    parser.add_argument("--phone", default=None)
    args = parser.parse_args()

    # Same email rules as the login endpoint, or the admin could never sign in.
    try:
        TypeAdapter(EmailStr).validate_python(args.email)
    except ValidationError as exc:
        sys.exit(f"Invalid email: {exc.errors()[0]['msg']}")

    password = read_password()
    try:
        TypeAdapter(NewPassword).validate_python(password)
    except ValidationError as exc:
        sys.exit(f"Password too weak: {exc.errors()[0]['msg']}")

    with get_sessionmaker()() as db:
        if db.scalar(select(Admin).where(Admin.email == normalize_email(args.email))):
            sys.exit("An admin with this email already exists.")
        admin = create_admin(
            db,
            email=args.email,
            password=password,
            first_name=args.first_name,
            last_name=args.last_name,
            phone=args.phone,
        )
        print(f"Admin created (id {admin.id}). Sign in at POST /v1/admin/auth/login.")


if __name__ == "__main__":
    main()
