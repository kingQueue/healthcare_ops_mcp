from __future__ import annotations

import pytest

from healthcare_ops_mcp.repository import HealthcareFHIRRepository, RepositoryError

STORE = (
    "projects/carepathai-516523/locations/us-central1/datasets/"
    "carepath_ai_datastore/fhirStores/carepath_ai"
)
BEST_PRACTICE_STORE = (
    "projects/carepathai-516523/locations/us-central1/datasets/"
    "carepath_ai_datastore/fhirStores/best-practices"
)


class FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses: dict[str, FakeResponse]):
        self.responses = responses
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        path = url.split("/fhir/", 1)[1]
        return self.responses[path]

    def put(self, url, **kwargs):
        self.calls.append((url, kwargs))
        path = url.split("/fhir/", 1)[1]
        response = self.responses[path]
        if callable(response):
            return response(kwargs["json"])
        return response


def bundle(*resources):
    return {"resourceType": "Bundle", "entry": [{"resource": item} for item in resources]}


def test_gcp_fhir_repository_reads_exact_patient_and_related_resources():
    session = FakeSession(
        {
            "Patient/synthetic-001": FakeResponse(
                200,
                {
                    "resourceType": "Patient",
                    "id": "synthetic-001",
                    "name": [{"use": "official", "given": ["Avery"], "family": "Morgan"}],
                    "birthDate": "1964-05-18",
                },
            ),
            "Condition": FakeResponse(
                200,
                bundle(
                    {
                        "resourceType": "Condition",
                        "code": {"coding": [{"display": "Heart failure"}]},
                    }
                ),
            ),
            "AllergyIntolerance": FakeResponse(200, bundle()),
            "MedicationRequest": FakeResponse(
                200,
                bundle(
                    {
                        "resourceType": "MedicationRequest",
                        "status": "active",
                        "medicationCodeableConcept": {"text": "Lisinopril"},
                        "dosageInstruction": [{"text": "10 mg daily"}],
                    }
                ),
            ),
            "Observation": FakeResponse(200, bundle()),
            "Appointment": FakeResponse(
                200,
                bundle(
                    {
                        "resourceType": "Appointment",
                        "id": "appointment-1",
                        "status": "booked",
                        "start": "2030-01-07T10:30:00Z",
                        "serviceType": [{"text": "Cardiology"}],
                    }
                ),
            ),
        }
    )
    repository = HealthcareFHIRRepository(store_resource=STORE, session=session)
    patient = repository.get_patient("synthetic-001")

    assert patient["full_name"] == "Avery Morgan"
    assert patient["conditions"] == ["Heart failure"]
    assert patient["medications"][0]["name"] == "Lisinopril"
    assert patient["appointments"][0]["specialty"] == "Cardiology"
    assert session.calls[0][0].endswith("/fhir/Patient/synthetic-001")
    assert all(
        call[1].get("params", {}).get("patient") == "synthetic-001"
        for call in session.calls[1:]
    )


class PagedSession:
    """Serve numbered conditions and medications in pages linked by a token."""

    def __init__(self, total: int, page_size: int, *, link: str | None = None):
        self.total, self.page_size, self.link = total, page_size, link
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        path = url.split("/fhir/", 1)[1]
        if path.startswith("Patient/"):
            return FakeResponse(200, {"resourceType": "Patient", "id": "synthetic-001"})
        if path in {"AllergyIntolerance", "Appointment"}:
            return FakeResponse(200, bundle())
        start = int(kwargs["params"].get("_page_token", 0))
        end = min(start + self.page_size, self.total)
        page = bundle(
            *(
                {
                    "code": {"text": f"{path} {index}"},
                    "medicationCodeableConcept": {"text": f"{path} {index}"},
                }
                for index in range(start, end)
            )
        )
        if end < self.total:
            link = self.link or f"https://elsewhere.example/{path}?_page_token={end}"
            page["link"] = [{"relation": "next", "url": link}]
        return FakeResponse(200, page)


def test_every_page_of_conditions_and_medications_is_read():
    session = PagedSession(total=250, page_size=40)
    repository = HealthcareFHIRRepository(store_resource=STORE, session=session)
    patient = repository.get_patient("synthetic-001")

    assert patient["conditions"] == [f"Condition {index}" for index in range(250)]
    assert [item["name"] for item in patient["medications"]] == [
        f"MedicationRequest {index}" for index in range(250)
    ]
    assert len(patient["recent_observations"]) == 10
    assert sum(url.endswith("/Observation") for url, _ in session.calls) == 1
    assert all(url.startswith("https://healthcare.googleapis.com/v1/") for url, _ in session.calls)
    assert all(call["params"]["patient"] == "synthetic-001" for _, call in session.calls[1:])


@pytest.mark.parametrize(
    "session",
    [
        PagedSession(total=1000, page_size=10),
        PagedSession(total=20, page_size=10, link="https://elsewhere.example/no-token"),
    ],
)
def test_an_incomplete_record_is_an_error_not_a_partial_chart(session):
    repository = HealthcareFHIRRepository(store_resource=STORE, session=session)
    with pytest.raises(RepositoryError) as error:
        repository.get_patient("synthetic-001")
    assert error.value.failure.code == "patient_record_incomplete"


def test_patient_id_is_path_encoded_and_not_an_arbitrary_url():
    session = FakeSession(
        {
            "Patient/a%2Fb": FakeResponse(404, {}),
        }
    )
    repository = HealthcareFHIRRepository(store_resource=STORE, session=session)
    assert repository.get_patient("a/b") is None
    assert session.calls[0][0].startswith("https://healthcare.googleapis.com/v1/")


def test_transient_healthcare_failure_is_translated_without_details():
    session = FakeSession({"Patient/synthetic-001": FakeResponse(503, {"internal": "hidden"})})
    repository = HealthcareFHIRRepository(store_resource=STORE, session=session)
    try:
        repository.get_patient("synthetic-001")
    except RepositoryError as exc:
        assert exc.failure.code == "upstream_temporarily_unavailable"
        assert exc.failure.retryable is True
        assert "hidden" not in exc.failure.message
    else:
        raise AssertionError("Expected a translated repository failure")


def test_best_practice_round_trip_uses_tagged_plan_definition():
    resource_id = "bp-1234567890abcdef"

    def stored(payload):
        return FakeResponse(201, payload)

    session = FakeSession(
        {
            f"PlanDefinition/{resource_id}": FakeResponse(404, {}),
        }
    )
    session.responses[f"PlanDefinition/{resource_id}"] = stored
    repository = HealthcareFHIRRepository(store_resource=STORE, session=session)
    payload = {
        "best_practice_id": resource_id,
        "topic": "followup_routing_or_timing",
        "conflict_signature": "conflict-12345678",
        "title": "Primary care follow-up practice",
        "summary": "Use the approved primary care pathway for this synthetic scenario.",
        "recommendation": "Arrange primary care follow-up within seven days.",
        "rationale": "The administrator resolved the conflicting policy direction.",
        "applicability_conditions": ["Heart failure"],
        "source_policy_citations": ["policy-a#1", "policy-b#2"],
        "generated_by_model": "gemini-flash-lite",
        "approved_by": "test-administrator",
    }

    # First GET is a 404, followed by the idempotent PUT response.
    original_get = session.get
    calls = 0

    def get_once(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return FakeResponse(404, {})
        return original_get(url, **kwargs)

    session.get = get_once
    record, created = repository.save_best_practice(payload)

    assert created is True
    assert record["best_practice_id"] == resource_id
    assert record["applicability_conditions"] == ["Heart failure"]
    put_payload = session.calls[-1][1]["json"]
    assert put_payload["resourceType"] == "PlanDefinition"
    assert put_payload["meta"]["tag"][0]["code"] == "best-practice"
    assert put_payload["relatedArtifact"][0]["citation"] == "policy-a#1"


def test_best_practice_search_filters_the_logical_collection_by_topic():
    repository = HealthcareFHIRRepository(
        store_resource=STORE,
        session=FakeSession(
            {
                "PlanDefinition": FakeResponse(
                    200,
                    bundle(
                        {
                            "resourceType": "PlanDefinition",
                            "id": "bp-existing-1234",
                            "title": "Existing best practice",
                            "description": "Administrator-approved guidance for future cases.",
                            "status": "active",
                            "date": "2026-12-06T12:00:00Z",
                            "extension": [
                                {
                                    "url": (
                                        "https://carepath.example/fhir/StructureDefinition/"
                                        "best-practice-topic"
                                    ),
                                    "valueString": "followup_routing_or_timing",
                                },
                                {
                                    "url": (
                                        "https://carepath.example/fhir/StructureDefinition/"
                                        "conflict-signature"
                                    ),
                                    "valueString": "conflict-12345678",
                                },
                                {
                                    "url": (
                                        "https://carepath.example/fhir/StructureDefinition/"
                                        "generated-by-model"
                                    ),
                                    "valueString": "gemini-flash-lite",
                                },
                                {
                                    "url": (
                                        "https://carepath.example/fhir/StructureDefinition/"
                                        "approved-by"
                                    ),
                                    "valueString": "test-administrator",
                                },
                            ],
                            "useContext": [
                                {"valueCodeableConcept": {"text": "Heart failure"}}
                            ],
                            "relatedArtifact": [
                                {"type": "documentation", "citation": "policy-a#1"},
                                {"type": "documentation", "citation": "policy-b#2"},
                            ],
                            "action": [
                                {
                                    "title": "Use primary care follow-up.",
                                    "description": "Approved conflict resolution.",
                                }
                            ],
                        }
                    ),
                )
            }
        ),
    )
    matches = repository.search_best_practices("followup_routing_or_timing")
    assert len(matches) == 1
    assert matches[0]["recommendation"] == "Use primary care follow-up."


def test_best_practice_reads_use_the_dedicated_fhir_store_when_configured():
    session = FakeSession({"PlanDefinition": FakeResponse(200, bundle())})
    repository = HealthcareFHIRRepository(
        store_resource=STORE,
        best_practice_store_resource=BEST_PRACTICE_STORE,
        session=session,
    )
    assert repository.search_best_practices("followup_routing_or_timing") == []
    assert f"/{BEST_PRACTICE_STORE}/fhir/PlanDefinition" in session.calls[0][0]
