"""Brevo adapter for the EmailSender port (transactional email over HTTPS).

Why the HTTPS API and not SMTP: Render's free plan blocks outbound SMTP ports.
Docs: https://developers.brevo.com/reference/sendtransacemail
"""

import httpx
from pydantic import SecretStr

from app.providers.email import EmailMessage, EmailSender, EmailSendError

BREVO_SEND_URL = "https://api.brevo.com/v3/smtp/email"


class BrevoEmailSender(EmailSender):
    name = "brevo"

    def __init__(self, api_key: SecretStr | None, sender_email: str | None, sender_name: str = "PaySplit"):
        self._api_key = api_key
        self._sender_email = sender_email
        self._sender_name = sender_name

    def send(self, message: EmailMessage) -> str:
        if self._api_key is None or not self._sender_email:
            raise EmailSendError("Brevo is not configured (BREVO_API_KEY / BREVO_SENDER_EMAIL).")
        payload = {
            "sender": {"name": self._sender_name, "email": self._sender_email},
            "to": [{"email": message.to_email, "name": message.to_name}],
            "subject": message.subject,
            "textContent": message.text,
            "htmlContent": message.html,
            "tags": [message.template],
        }
        try:
            response = httpx.post(
                BREVO_SEND_URL,
                json=payload,
                headers={"api-key": self._api_key.get_secret_value(), "accept": "application/json"},
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            raise EmailSendError(f"Brevo unreachable: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            # Brevo's error code/message describe the problem, not the recipient.
            try:
                error = response.json()
                reason = f"{error.get('code')}: {error.get('message')}"
            except ValueError:
                reason = "unreadable error body"
            raise EmailSendError(f"Brevo refused the email ({response.status_code}) {reason}")
        return str(response.json().get("messageId", ""))
