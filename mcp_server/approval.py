"""The approval gate for writes to GitHub.

The backend signs an action at the moment a person approves it, and the MCP server
checks that signature before it writes. A caller without the secret (an agent that was
talked into it, or anything else that can reach the server) cannot create an issue, and
the title, body and labels cannot change after approval.
"""

import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path


def _secret() -> bytes:
    return os.environ.get("APPROVAL_SECRET", "").encode()


def load_secret(file: Path) -> None:
    """Without an APPROVAL_SECRET, use the one in this file, which is made up the first time.

    That is enough if this process also starts the MCP server, because the server inherits the
    environment. It is kept in a file so that an approval still counts after a restart.
    """
    if _secret():
        return
    if not file.exists() or not file.read_text().strip():
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch(mode=0o600)
        file.write_text(secrets.token_hex(32))
    os.environ["APPROVAL_SECRET"] = file.read_text().strip()


def sign_action(idempotency_key: str, title: str, body: str, labels: list[str]) -> str:
    """Return the signature for one approved action."""
    secret = _secret()
    if not secret:
        raise RuntimeError("APPROVAL_SECRET is not set, so approved actions cannot be signed.")
    message = json.dumps([idempotency_key, title, body, sorted(labels)]).encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def is_approved(signature: str, idempotency_key: str, title: str, body: str, labels: list[str]) -> bool:
    """True only if the backend signed exactly this action."""
    if not _secret() or not signature:
        return False
    return hmac.compare_digest(signature.encode(), sign_action(idempotency_key, title, body, labels).encode())
