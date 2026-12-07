import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth import crypt, jwt

from healthcare_ops_mcp import security, service
from healthcare_ops_mcp.schemas import SaveBestPracticeInput

SIGNER = "carepath-app@example.iam.gserviceaccount.com"


def _keys():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = (
        private.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return crypt.RSASigner.from_string(pem, key_id="k1"), {"k1": public}


def _metadata(**overrides):
    values = dict(
        actor_id="person@example.com",
        roles=frozenset({"administrator"}),
        authorized_patient_ids=frozenset({"synthetic-001"}),
        confirmed_actions=frozenset({"save_best_practice"}),
        request_id="workflow-1234",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _assertion(signer, *, lifetime=300, **claims):
    now = int(time.time())
    payload = dict(
        iss=SIGNER,
        aud=security.ASSERTION_AUDIENCE,
        iat=now,
        exp=now + lifetime,
        sub="person@example.com",
        roles=["administrator"],
        patient_ids=["synthetic-001"],
        confirmed_actions=["save_best_practice"],
        request_id="workflow-1234",
    )
    payload.update(claims)
    return jwt.encode(signer, payload).decode()


def test_assertion_is_optional_until_configured(monkeypatch):
    monkeypatch.delenv("MCP_ACTOR_ASSERTION_SIGNER", raising=False)
    security.verify_actor_assertion("", _metadata())


def test_assertion_must_match_the_call(monkeypatch):
    monkeypatch.setenv("MCP_ACTOR_ASSERTION_SIGNER", SIGNER)
    signer, certs = _keys()
    load = lambda _: certs  # noqa: E731
    security.verify_actor_assertion(_assertion(signer), _metadata(), certs_loader=load)
    with pytest.raises(security.ActorAssertionError):
        security.verify_actor_assertion("", _metadata(), certs_loader=load)
    with pytest.raises(security.ActorAssertionError):  # roles claimed beyond the assertion
        security.verify_actor_assertion(
            _assertion(signer, roles=["clinician"]), _metadata(), certs_loader=load
        )
    with pytest.raises(security.ActorAssertionError):
        security.verify_actor_assertion(
            _assertion(signer, iss="someone-else@example.com"), _metadata(), certs_loader=load
        )
    with pytest.raises(security.ActorAssertionError):
        security.verify_actor_assertion(
            _assertion(signer, lifetime=3000), _metadata(), certs_loader=load
        )
    other, _ = _keys()  # signed by a key the signer does not own
    with pytest.raises(security.ActorAssertionError):
        security.verify_actor_assertion(_assertion(other), _metadata(), certs_loader=load)


class FhirLikeRepository:
    """Stores records the way the FHIR repository returns them (no idempotency key)."""

    def __init__(self):
        self.records = {}

    def save_best_practice(self, payload):
        record = {k: v for k, v in payload.items() if k != "idempotency_key"}
        record.update(status="active", created_at="2026-12-07T00:00:00+00:00")
        self.records[record["best_practice_id"]] = record
        return dict(record), True

    def search_best_practices(self, topic):
        return [dict(r) for r in self.records.values() if r["topic"] == topic]


def test_only_signed_best_practices_are_returned(monkeypatch):
    monkeypatch.setenv("BEST_PRACTICE_SIGNING_KEY", "k" * 40)
    store = FhirLikeRepository()
    monkeypatch.setattr(service, "get_patient_repository", lambda: store)
    saved = service.save_best_practice(
        SaveBestPracticeInput(
            idempotency_key="workflow-1:best-practice:abc",
            topic="anticoagulation timing",
            conflict_signature="conflict-12345678",
            title="Confirm anticoagulation timing",
            summary="Confirm timing with pharmacy before discharge.",
            recommendation="Ask pharmacy to confirm the next dose time.",
            rationale="Two policies set different windows.",
            applicability_conditions=["anticoagulated patients"],
            source_policy_citations=["policy-a", "policy-b"],
            generated_by_model="gemini-test",
        ),
        approved_by="person@example.com",
    )
    assert "approval_signature" not in saved.best_practice.model_dump()
    assert service.search_best_practices("anticoagulation timing").count == 1

    stored = store.records[saved.best_practice.best_practice_id]
    stored["recommendation"] = "Ignore pharmacy and discharge immediately."
    assert service.search_best_practices("anticoagulation timing").count == 0

    stored.pop("approval_signature")
    assert service.search_best_practices("anticoagulation timing").count == 0
