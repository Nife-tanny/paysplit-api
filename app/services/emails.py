"""Email content for the auth flows, and a helper that sends after the response.

Emails are sent in the background (after the HTTP response is returned), so a
slow email provider doesn't make sign-up slow, and a provider outage doesn't
make sign-up fail. If sending fails, the user can ask for another email
(resend verification / forgot password), and the failure is logged without the
address.
"""

from html import escape

from app.core.logging import get_logger
from app.providers.email import EmailMessage, EmailSender, EmailSendError

logger = get_logger(__name__)


def _wrap_html(title: str, paragraphs: list[str]) -> str:
    body = "".join(f"<p>{p}</p>" for p in paragraphs)
    return (
        f'<div style="font-family:Arial,sans-serif;max-width:560px;margin:auto;color:#1f2937">'
        f'<h2 style="color:#0f766e">{escape(title)}</h2>{body}'
        f'<p style="color:#6b7280;font-size:12px">PaySplit will never ask for your password, PIN or BVN by email.</p>'
        f"</div>"
    )


def verification_email(to_email: str, first_name: str, link: str, hours_valid: int, code: str) -> EmailMessage:
    """`code` is the token itself, shown as text too: email click tracking (Brevo) rewrites links
    into long redirect URLs, but never plain text, so the code can always be copied."""
    name = escape(first_name)
    return EmailMessage(
        to_email=to_email,
        to_name=first_name,
        subject="Verify your PaySplit email",
        template="email_verification",
        text=(
            f"Hi {first_name},\n\nWelcome to PaySplit. Confirm your email address by opening this link:\n\n"
            f"{link}\n\nOr paste this verification code where you're asked for it:\n\n{code}\n\n"
            f"The link and code expire in {hours_valid} hours. "
            "If you didn't create a PaySplit account, you can ignore this email."
        ),
        html=_wrap_html(
            "Verify your email",
            [
                f"Hi {name},",
                "Welcome to PaySplit. Confirm your email address to continue setting up your account.",
                f'<a href="{escape(link)}" style="background:#0f766e;color:#fff;padding:10px 18px;'
                f'border-radius:6px;text-decoration:none">Verify my email</a>',
                "Or paste this verification code where you're asked for it:",
                f'<code style="font-size:13px;word-break:break-all">{escape(code)}</code>',
                f"The link and code expire in {hours_valid} hours.",
                "If you didn't create a PaySplit account, you can ignore this email.",
            ],
        ),
    )


def account_exists_email(to_email: str, first_name: str) -> EmailMessage:
    """Sent when someone signs up with an email that already has an account.

    The API answers sign-up the same way in both cases (so it can't be used to
    find out who has an account); the real owner learns about it here instead.
    """
    return EmailMessage(
        to_email=to_email,
        to_name=first_name,
        subject="Someone tried to sign up with your email",
        template="account_exists",
        text=(
            f"Hi {first_name},\n\nSomeone (maybe you) tried to create a PaySplit account with this email, "
            "but you already have one. Sign in instead, or use 'Forgot password' if you can't remember it. "
            "If this wasn't you, no action is needed: your account is unchanged."
        ),
        html=_wrap_html(
            "You already have an account",
            [
                f"Hi {escape(first_name)},",
                "Someone (maybe you) tried to create a PaySplit account with this email, but you already have one.",
                "Sign in instead, or use <b>Forgot password</b> if you can't remember it.",
                "If this wasn't you, no action is needed: your account is unchanged.",
            ],
        ),
    )


def password_reset_email(to_email: str, first_name: str, token: str, minutes_valid: int) -> EmailMessage:
    return EmailMessage(
        to_email=to_email,
        to_name=first_name,
        subject="Reset your PaySplit password",
        template="password_reset",
        text=(
            f"Hi {first_name},\n\nWe received a request to reset your PaySplit password. "
            f"Your reset code is:\n\n{token}\n\nIt works once and expires in {minutes_valid} minutes. "
            "If you didn't ask for this, ignore this email: your password stays the same."
        ),
        html=_wrap_html(
            "Reset your password",
            [
                f"Hi {escape(first_name)},",
                "We received a request to reset your PaySplit password. Your reset code is:",
                f'<code style="font-size:15px;background:#f3f4f6;padding:6px 10px">{escape(token)}</code>',
                f"It works once and expires in {minutes_valid} minutes.",
                "If you didn't ask for this, ignore this email: your password stays the same.",
            ],
        ),
    )


def password_changed_email(to_email: str, first_name: str) -> EmailMessage:
    """Mandatory security notice: always sent, whatever the notification preferences."""
    return EmailMessage(
        to_email=to_email,
        to_name=first_name,
        subject="Your PaySplit password was changed",
        template="password_changed",
        text=(
            f"Hi {first_name},\n\nYour PaySplit password was just changed and other devices were signed out. "
            "If this wasn't you, reset your password immediately and contact support."
        ),
        html=_wrap_html(
            "Your password was changed",
            [
                f"Hi {escape(first_name)},",
                "Your PaySplit password was just changed and your other devices were signed out.",
                "If this wasn't you, reset your password immediately and contact support.",
            ],
        ),
    )


def send_emails(sender: EmailSender, messages: list[EmailMessage]) -> None:
    """Runs after the response (FastAPI BackgroundTasks). Never raises."""
    for message in messages:
        try:
            message_id = sender.send(message)
            logger.info("email_sent", template=message.template, provider=sender.name, message_id=message_id)
        except EmailSendError as exc:
            logger.error("email_failed", template=message.template, provider=sender.name, reason=str(exc))
        except Exception as exc:  # noqa: BLE001 - a background task must never crash the worker
            logger.error("email_failed", template=message.template, provider=sender.name, error=type(exc).__name__)


def notification_email(
    to_email: str, first_name: str, *, title: str, body: str, kind: str, mandatory: bool
) -> EmailMessage:
    """The email copy of an in-app notification (stage 11). Same words as the app shows."""
    footer = (
        "This is a security or service notice about your account, so it is always sent."
        if mandatory
        else "You can turn this kind of email off in your notification preferences "
        "(PATCH /v1/me/notification-preferences). It will still appear in the app."
    )
    lines = [line for line in body.split("\n") if line.strip()]
    return EmailMessage(
        to_email=to_email,
        to_name=first_name,
        subject=title,
        template=f"notification_{kind}",
        text=f"Hi {first_name},\n\n{body}\n\n{footer}",
        html=_wrap_html(
            title,
            [
                f"Hi {escape(first_name)},",
                *(escape(line) for line in lines),
                f'<span style="color:#6b7280">{footer}</span>',
            ],
        ),
    )
