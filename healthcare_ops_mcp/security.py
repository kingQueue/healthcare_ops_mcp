"""Cloud-only trust checks. Each is off unless its environment variable is set, so local
development behaves as before.

* ``MCP_ACTOR_ASSERTION_SIGNER``: the CarePath service-account email. When set, every tool call
  must carry a short-lived JWT signed by that service account (IAM signJwt). The actor, roles,
  patient scope, confirmed actions and request ID in the call metadata must match its claims, so
  holding the shared MCP secret is no longer enough to act as an arbitrary user.
* ``BEST_PRACTICE_SIGNING_KEY``: when set, saved best practices carry an HMAC over their content,
  and searches return only records whose signature verifies. A record written directly to the
  FHIR store, or edited after approval, is never shown to clinicians."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time

ASSERTION_AUDIENCE = "healthcare-ops-mcp"
MAX_ASSERTION_SECONDS = 600
SIGNED_FIELDS = (
    "best_practice_id",
    "topic",
    "conflict_signature",
    "title",
    "summary",
    "recommendation",
    "rationale",
    "applicability_conditions",
    "source_policy_citations",
    "generated_by_model",
    "approved_by",
)

_certs: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


class ActorAssertionError(PermissionError):
    pass


def _signer_certs(email: str) -> dict:
    """Public certificates of a Google service account, cached for an hour."""
    with _lock:
        cached = _certs.get(email)
        if cached and cached[0] > time.time():
            return cached[1]
    import requests

    response = requests.get(
        f"https://www.googleapis.com/service_accounts/v1/metadata/x509/{email}", timeout=5
    )
    response.raise_for_status()
    certs = response.json()
    with _lock:
        _certs[email] = (time.time() + 3600, certs)
    return certs


def verify_actor_assertion(token: str, metadata, *, certs_loader=_signer_certs) -> None:
    """Raise unless ``token`` is a valid, matching assertion (no-op when not configured)."""
    signer = os.environ.get("MCP_ACTOR_ASSERTION_SIGNER", "").strip()
    if not signer:
        return
    if not token:
        raise ActorAssertionError("A signed actor assertion is required.")
    from google.auth import jwt

    try:
        claims = jwt.decode(token, certs=certs_loader(signer), audience=ASSERTION_AUDIENCE)
    except Exception as exc:
        raise ActorAssertionError("The actor assertion is invalid.") from exc
    # jwt.decode has already checked the signature, audience, iat and exp.
    if claims.get("iss") != signer:
        raise ActorAssertionError("The actor assertion has an unexpected signer.")
    if claims.get("exp", 0) - claims.get("iat", 0) > MAX_ASSERTION_SECONDS:
        raise ActorAssertionError("The actor assertion lifetime is too long.")
    expected = {
        "sub": metadata.actor_id,
        "roles": sorted(metadata.roles),
        "patient_ids": sorted(metadata.authorized_patient_ids),
        "confirmed_actions": sorted(metadata.confirmed_actions),
        "request_id": metadata.request_id,
    }
    for key, value in expected.items():
        if claims.get(key) != value:
            raise ActorAssertionError(f"The actor assertion does not match the request ({key}).")


def _key() -> bytes:
    return os.environ.get("BEST_PRACTICE_SIGNING_KEY", "").encode()


def record_signature(record: dict) -> str:
    body = json.dumps({k: record.get(k) for k in SIGNED_FIELDS}, sort_keys=True, default=str)
    return hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()


def signing_enabled() -> bool:
    return len(_key()) >= 32


def verified(record: dict) -> bool:
    if not signing_enabled():
        return True
    return hmac.compare_digest(str(record.get("approval_signature", "")), record_signature(record))
