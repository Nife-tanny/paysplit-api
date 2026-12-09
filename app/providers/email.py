"""The email port: what PaySplit needs from any email provider.

Same pattern as KYC and payments: the auth code asks for "an EmailSender" and
never imports Brevo directly, so switching to Mailtrap (the fallback on the
Scope's list) means writing one small adapter and changing registry.py.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class EmailMessage:
    to_email: str
    to_name: str
    subject: str
    text: str
    html: str
    # Short label like "email_verification". Logged instead of the address or the content.
    template: str


class EmailSendError(Exception):
    """The provider refused or could not be reached. The message never contains the address."""


class EmailSender(ABC):
    name: str

    @abstractmethod
    def send(self, message: EmailMessage) -> str:
        """Send one email. Returns the provider's message id. Raises EmailSendError."""


class InMemoryEmailSender(EmailSender):
    """Keeps emails in a list instead of sending them. Used by tests (and only by tests)."""

    name = "memory"

    def __init__(self) -> None:
        self.outbox: list[EmailMessage] = []

    def send(self, message: EmailMessage) -> str:
        self.outbox.append(message)
        return f"memory-{len(self.outbox)}"
