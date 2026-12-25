from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from functools import lru_cache
from typing import Protocol
from urllib.parse import parse_qs, quote, urlsplit

import google.auth
from google.auth.transport.requests import AuthorizedSession

from .data import PATIENTS
from .schemas import ToolFailure

FHIR_STORE_PATTERN = re.compile(
    r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/locations/[a-z0-9-]+/"
    r"datasets/[A-Za-z0-9._-]+/fhirStores/[A-Za-z0-9._-]+$"
)
FHIR_API_ORIGIN = "https://healthcare.googleapis.com/v1"
BEST_PRACTICE_TAG_SYSTEM = "https://carepath.example/fhir/tags"
BEST_PRACTICE_EXTENSION_ROOT = "https://carepath.example/fhir/StructureDefinition"
MAX_RELATED_PAGES = 20
RECENT_OBSERVATIONS = 10
_LOCAL_BEST_PRACTICES: dict[str, dict] = {}


class RepositoryError(Exception):
    def __init__(self, failure: ToolFailure):
        super().__init__(failure.message)
        self.failure = failure


class PatientRepository(Protocol):
    def get_patient(self, patient_id: str) -> dict | None: ...

    def occupied_appointment_starts(self, specialty: str) -> set[datetime]: ...

    def search_best_practices(self, topic: str) -> list[dict]: ...

    def save_best_practice(self, payload: dict) -> tuple[dict, bool]: ...


class LocalPatientRepository:
    def get_patient(self, patient_id: str) -> dict | None:
        return PATIENTS.get(patient_id)

    def occupied_appointment_starts(self, specialty: str) -> set[datetime]:
        return {
            datetime.fromisoformat(item["starts_at"])
            for patient in PATIENTS.values()
            for item in patient["appointments"]
            if item.get("starts_at")
            and item["specialty"].casefold() == specialty.casefold()
        }

    def search_best_practices(self, topic: str) -> list[dict]:
        return [
            dict(item)
            for item in _LOCAL_BEST_PRACTICES.values()
            if item["topic"] == topic and item["status"] == "active"
        ]

    def save_best_practice(self, payload: dict) -> tuple[dict, bool]:
        best_practice_id = payload["best_practice_id"]
        existing = _LOCAL_BEST_PRACTICES.get(best_practice_id)
        if existing:
            return dict(existing), False
        stored = {**payload, "status": "active", "created_at": datetime.now(UTC)}
        _LOCAL_BEST_PRACTICES[best_practice_id] = stored
        return dict(stored), True


class HealthcareFHIRRepository:
    """Read one authorized patient and bounded related R4 resources from Cloud Healthcare."""

    resource_types = (
        "Condition",
        "AllergyIntolerance",
        "MedicationRequest",
        "Observation",
        "Appointment",
    )

    def __init__(
        self,
        *,
        store_resource: str,
        best_practice_store_resource: str | None = None,
        session=None,
        timeout_seconds: float = 3.0,
        max_related_resources: int = 100,
    ):
        if not FHIR_STORE_PATTERN.fullmatch(store_resource):
            raise ValueError("FHIR_STORE_RESOURCE is not a valid Cloud Healthcare FHIR store.")
        best_practice_store_resource = best_practice_store_resource or store_resource
        if not FHIR_STORE_PATTERN.fullmatch(best_practice_store_resource):
            raise ValueError(
                "BEST_PRACTICE_FHIR_STORE_RESOURCE is not a valid Cloud Healthcare FHIR store."
            )
        if not 1 <= max_related_resources <= 200:
            raise ValueError("FHIR_MAX_RELATED_RESOURCES must be between 1 and 200.")
        self.store_resource = store_resource
        self.base_url = f"{FHIR_API_ORIGIN}/{store_resource}/fhir"
        self.best_practice_store_resource = best_practice_store_resource
        self.best_practice_base_url = (
            f"{FHIR_API_ORIGIN}/{best_practice_store_resource}/fhir"
        )
        self.timeout_seconds = timeout_seconds
        self.max_related_resources = max_related_resources
        if session is None:
            credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-healthcare"]
            )
            session = AuthorizedSession(credentials)
        self.session = session

    def _get_json(
        self,
        path: str,
        *,
        params: dict | None = None,
        base_url: str | None = None,
    ) -> dict | None:
        response = self.session.get(
            f"{base_url or self.base_url}/{path}",
            params=params,
            timeout=self.timeout_seconds,
            headers={"Accept": "application/fhir+json"},
        )
        if response.status_code == 404:
            return None
        if response.status_code in {408, 429} or response.status_code >= 500:
            raise RepositoryError(
                ToolFailure(
                    code="upstream_temporarily_unavailable",
                    message="The patient data service is temporarily unavailable.",
                    retryable=True,
                )
            )
        if response.status_code >= 400:
            raise RepositoryError(
                ToolFailure(
                    code="upstream_request_failed",
                    message="The patient data service rejected the request.",
                )
            )
        return response.json()

    def _put_json(
        self, path: str, payload: dict, *, base_url: str | None = None
    ) -> tuple[dict, bool]:
        response = self.session.put(
            f"{base_url or self.base_url}/{path}",
            json=payload,
            timeout=self.timeout_seconds,
            headers={
                "Accept": "application/fhir+json",
                "Content-Type": "application/fhir+json",
            },
        )
        if response.status_code in {408, 429} or response.status_code >= 500:
            raise RepositoryError(
                ToolFailure(
                    code="upstream_temporarily_unavailable",
                    message="The best-practice store is temporarily unavailable.",
                    retryable=True,
                )
            )
        if response.status_code >= 400:
            raise RepositoryError(
                ToolFailure(
                    code="upstream_request_failed",
                    message="The best-practice store rejected the request.",
                )
            )
        return response.json(), response.status_code == 201

    @staticmethod
    def _next_page_token(bundle: dict) -> str | None:
        """Return the next page's token, "" if the link has none, or None on the last page."""
        for link in bundle.get("link", []):
            if link.get("relation") == "next":
                query = parse_qs(urlsplit(str(link.get("url", ""))).query)
                return query.get("_page_token", [""])[0]
        return None

    def _related(
        self, resource_type: str, patient_id: str, *, enough: int | None = None
    ) -> list[dict]:
        """Read every page, or stop once `enough` resources are found.

        A page can be short even when more follow, so only a missing next link ends the list.
        An incomplete record is an error: a partial chart must never look like a whole one.
        """
        params = {"patient": patient_id, "_count": self.max_related_resources}
        resources: list[dict] = []
        for _ in range(MAX_RELATED_PAGES):
            bundle = self._get_json(resource_type, params=dict(params)) or {}
            resources.extend(
                entry["resource"]
                for entry in bundle.get("entry", [])
                if isinstance(entry, dict) and isinstance(entry.get("resource"), dict)
            )
            token = self._next_page_token(bundle)
            if token is None or (enough is not None and len(resources) >= enough):
                return resources
            if not token:
                break
            # Only the token is taken from the link, so it cannot redirect the request.
            params["_page_token"] = token
        raise RepositoryError(
            ToolFailure(
                code="patient_record_incomplete",
                message="The patient record could not be read completely.",
            )
        )

    @staticmethod
    def _coding_display(value: dict | None, default: str = "Unknown") -> str:
        value = value or {}
        if value.get("text"):
            return str(value["text"])
        for coding in value.get("coding", []):
            if coding.get("display") or coding.get("code"):
                return str(coding.get("display") or coding["code"])
        return default

    @staticmethod
    def _patient_name(resource: dict) -> str:
        names = resource.get("name", [])
        official = next((item for item in names if item.get("use") == "official"), None)
        name = official or (names[0] if names else {})
        parts = [*name.get("given", []), name.get("family", "")]
        return " ".join(str(item) for item in parts if item).strip() or "Unknown Patient"

    def _normalize(self, patient: dict, related: dict[str, list[dict]]) -> dict:
        medications = []
        for item in related["MedicationRequest"]:
            medication = item.get("medicationCodeableConcept") or {}
            if not medication and item.get("medicationReference"):
                medication = {"text": item["medicationReference"].get("display", "Unknown")}
            dosage = item.get("dosageInstruction", [])
            medications.append(
                {
                    "name": self._coding_display(medication),
                    "dosage": str(dosage[0].get("text", "")) if dosage else "",
                    "status": str(item.get("status", "unknown")),
                }
            )

        observations = []
        for item in related["Observation"][:RECENT_OBSERVATIONS]:
            value = item.get("valueQuantity") or {}
            display_value = value.get("value")
            if display_value is None:
                display_value = item.get("valueString") or self._coding_display(
                    item.get("valueCodeableConcept"), ""
                )
            observations.append(
                {
                    "display_name": self._coding_display(item.get("code")),
                    "value": str(display_value or ""),
                    "unit": str(value.get("unit", "")),
                }
            )

        appointments = []
        for item in related["Appointment"]:
            service_types = item.get("serviceType", [])
            specialty = self._coding_display(service_types[0] if service_types else None)
            appointments.append(
                {
                    "appointment_id": str(item.get("id", "")),
                    "specialty": specialty,
                    "status": str(item.get("status", "unknown")),
                    "starts_at": item.get("start"),
                }
            )

        return {
            "patient_id": str(patient["id"]),
            "full_name": self._patient_name(patient),
            "birth_date": patient.get("birthDate"),
            "conditions": [
                self._coding_display(item.get("code")) for item in related["Condition"]
            ],
            "allergies": [
                self._coding_display(item.get("code"))
                for item in related["AllergyIntolerance"]
            ],
            "medications": medications,
            "recent_observations": observations,
            "appointments": appointments,
            "is_synthetic": True,
        }

    def get_patient(self, patient_id: str) -> dict | None:
        safe_id = quote(patient_id, safe="")
        patient = self._get_json(f"Patient/{safe_id}")
        if patient is None:
            return None
        related = {
            resource_type: self._related(
                resource_type,
                patient_id,
                enough=RECENT_OBSERVATIONS if resource_type == "Observation" else None,
            )
            for resource_type in self.resource_types
        }
        return self._normalize(patient, related)

    def occupied_appointment_starts(self, specialty: str) -> set[datetime]:
        # Never scan unrelated patients. Availability remains synthetic until a dedicated,
        # non-patient scheduling store is connected.
        return set()

    @staticmethod
    def _extension(resource: dict, name: str) -> str:
        url = f"{BEST_PRACTICE_EXTENSION_ROOT}/{name}"
        item = next(
            (
                entry
                for entry in resource.get("extension", [])
                if entry.get("url") == url
            ),
            {},
        )
        return str(item.get("valueString", ""))

    def _best_practice_record(self, resource: dict) -> dict:
        action = (resource.get("action") or [{}])[0]
        conditions = [
            str(item.get("valueCodeableConcept", {}).get("text", ""))
            for item in resource.get("useContext", [])
            if item.get("valueCodeableConcept", {}).get("text")
        ]
        citations = [
            str(item.get("citation", ""))
            for item in resource.get("relatedArtifact", [])
            if item.get("citation")
        ]
        return {
            "best_practice_id": str(resource["id"]),
            "topic": self._extension(resource, "best-practice-topic"),
            "conflict_signature": self._extension(resource, "conflict-signature"),
            "title": str(resource.get("title", "")),
            "summary": str(resource.get("description", "")),
            "recommendation": str(action.get("title", "")),
            "rationale": str(action.get("description", "")),
            "applicability_conditions": conditions,
            "source_policy_citations": citations,
            "generated_by_model": self._extension(resource, "generated-by-model"),
            "approved_by": self._extension(resource, "approved-by"),
            "approval_signature": self._extension(resource, "approval-signature"),
            "status": "active",
            "created_at": resource.get("date") or datetime.now(UTC).isoformat(),
        }

    def search_best_practices(self, topic: str) -> list[dict]:
        bundle = self._get_json(
            "PlanDefinition",
            params={
                "_tag": f"{BEST_PRACTICE_TAG_SYSTEM}|best-practice",
                "status": "active",
                "_count": 50,
            },
            base_url=self.best_practice_base_url,
        )
        resources = [
            entry["resource"]
            for entry in (bundle or {}).get("entry", [])
            if entry.get("resource", {}).get("resourceType") == "PlanDefinition"
        ]
        return [
            self._best_practice_record(resource)
            for resource in resources
            if self._extension(resource, "best-practice-topic") == topic
        ]

    def save_best_practice(self, payload: dict) -> tuple[dict, bool]:
        resource_id = payload["best_practice_id"]
        existing = self._get_json(
            f"PlanDefinition/{quote(resource_id, safe='')}",
            base_url=self.best_practice_base_url,
        )
        if existing:
            return self._best_practice_record(existing), False
        resource = {
            "resourceType": "PlanDefinition",
            "id": resource_id,
            "meta": {
                "tag": [
                    {
                        "system": BEST_PRACTICE_TAG_SYSTEM,
                        "code": "best-practice",
                        "display": "CarePath Best Practices",
                    }
                ]
            },
            "url": f"https://carepath.example/fhir/best-practices/{resource_id}",
            "identifier": [
                {
                    "system": "https://carepath.example/fhir/best-practice-id",
                    "value": resource_id,
                }
            ],
            "version": "1.0",
            "name": f"CarePathBestPractice{resource_id.replace('-', '')}",
            "title": payload["title"],
            "status": "active",
            "experimental": True,
            "type": {
                "coding": [
                    {
                        "system": "https://carepath.example/fhir/plan-definition-type",
                        "code": "best-practice",
                    }
                ]
            },
            "date": datetime.now(UTC).isoformat(),
            "publisher": "CarePath AI",
            "description": payload["summary"],
            "usage": "Administrator-approved decision support; requires review in every case.",
            "useContext": [
                {
                    "code": {
                        "system": "http://terminology.hl7.org/CodeSystem/usage-context-type",
                        "code": "focus",
                    },
                    "valueCodeableConcept": {"text": condition},
                }
                for condition in payload["applicability_conditions"]
            ],
            "relatedArtifact": [
                {"type": "documentation", "citation": citation}
                for citation in payload["source_policy_citations"]
            ],
            "action": [
                {
                    "title": payload["recommendation"],
                    "description": payload["rationale"],
                }
            ],
            "extension": [
                {
                    "url": f"{BEST_PRACTICE_EXTENSION_ROOT}/best-practice-topic",
                    "valueString": payload["topic"],
                },
                {
                    "url": f"{BEST_PRACTICE_EXTENSION_ROOT}/conflict-signature",
                    "valueString": payload["conflict_signature"],
                },
                {
                    "url": f"{BEST_PRACTICE_EXTENSION_ROOT}/generated-by-model",
                    "valueString": payload["generated_by_model"],
                },
                {
                    "url": f"{BEST_PRACTICE_EXTENSION_ROOT}/approved-by",
                    "valueString": payload["approved_by"],
                },
            ]
            + (
                [
                    {
                        "url": f"{BEST_PRACTICE_EXTENSION_ROOT}/approval-signature",
                        "valueString": payload["approval_signature"],
                    }
                ]
                if payload.get("approval_signature")
                else []
            ),
        }
        stored, created = self._put_json(
            f"PlanDefinition/{resource_id}",
            resource,
            base_url=self.best_practice_base_url,
        )
        return self._best_practice_record(stored), created


@lru_cache(maxsize=1)
def get_patient_repository() -> PatientRepository:
    backend = os.environ.get("PATIENT_DATA_BACKEND", "local").strip().lower()
    if backend == "local":
        return LocalPatientRepository()
    if backend != "gcp_fhir":
        raise ValueError("PATIENT_DATA_BACKEND must be 'local' or 'gcp_fhir'.")
    if os.environ.get("FHIR_DATA_CLASSIFICATION", "").strip().lower() != "synthetic":
        raise ValueError(
            "FHIR_DATA_CLASSIFICATION=synthetic is required by this synthetic-only service."
        )
    return HealthcareFHIRRepository(
        store_resource=os.environ.get("FHIR_STORE_RESOURCE", "").strip(),
        best_practice_store_resource=(
            os.environ.get("BEST_PRACTICE_FHIR_STORE_RESOURCE", "").strip() or None
        ),
        timeout_seconds=float(os.environ.get("FHIR_REQUEST_TIMEOUT_SECONDS", "3")),
        max_related_resources=int(os.environ.get("FHIR_MAX_RELATED_RESOURCES", "100")),
    )
