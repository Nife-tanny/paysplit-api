"""Webhook signature checks (shared helpers).

Why signatures matter: our webhook URLs are public. Anyone could POST a fake
"salary received" event to them. Each provider signs its webhook with a secret
only it and we know (an HMAC: a keyed hash of the message). We recompute the
HMAC over the body we received and accept the event only if it matches.

hmac.compare_digest compares in constant time, so an attacker can't guess the
signature one character at a time by measuring how long the comparison takes.
"""

import hashlib
import hmac


def hmac_hex(secret: bytes, message: bytes, algorithm: str) -> str:
    return hmac.new(secret, message, getattr(hashlib, algorithm)).hexdigest()


def signatures_match(received: str | None, expected: str) -> bool:
    if not received:
        return False
    return hmac.compare_digest(received.strip().lower().encode(), expected.lower().encode())
