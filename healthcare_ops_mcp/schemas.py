from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RequestMetadata(StrictModel):
    internal_secret: str = Field(min_length=16, max_length=256)
    actor_id: str = Field(min_length=2, max_length=150)
    roles: frozenset[str] = Field(min_length=1)
    request_id: str = Field(min_length=8, max_length=128)
    trace_id: str = Field(min_length=8, max_length=128)
    authorized_patient_ids: frozenset[str] = Field(min_length=1)
    confirmed_actions: frozenset[str] = Field(default_factory=frozenset)
    correlation_id: str | None = Field(default=None, max_length=128)
    actor_assertion: str = Field(default="", max_length=4096)


class MedicationSummary(StrictModel):
    name: str
    dosage: str
    status: str


class ObservationSummary(StrictModel):
    display_name: str
    value: str
    unit: str = ""


class PatientSummaryResult(StrictModel):
    patient_id: str
    full_name: str
    birth_date: date | None
    conditions: list[str]
    allergies: list[str]
    medications: list[MedicationSummary]
    recent_observations: list[ObservationSummary]
    is_synthetic: Literal[True] = True


class MedicationAllergyConflict(StrictModel):
    medication: str
    allergy: str
    rule: str
    severity: Literal["potential_conflict"] = "potential_conflict"


class MedicationAllergyResult(StrictModel):
    patient_id: str
    checked_medications: int = Field(ge=0)
    documented_allergies: list[str]
    conflicts: list[MedicationAllergyConflict]
    has_conflicts: bool
    disclaimer: str


class RequiredFollowup(StrictModel):
    specialty: str
    timeframe_days: int | None = Field(default=None, ge=1)
    status: Literal["scheduled", "missing"]
    source: str
    reason: str
    appointment_id: str | None = None
    scheduled_start: datetime | None = None
    appointment_status: str | None = None


class RequiredFollowupsResult(StrictModel):
    patient_id: str
    followups: list[RequiredFollowup]
    missing_count: int = Field(ge=0)


class AppointmentDateRange(StrictModel):
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def bounded(self):
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        if (self.end_date - self.start_date).days > 31:
            raise ValueError("date range cannot exceed 31 days")
        return self


class AvailableAppointment(StrictModel):
    specialty: str
    starts_at: datetime
    source: Literal["synthetic_local_schedule"] = "synthetic_local_schedule"


class AvailableAppointmentsResult(StrictModel):
    specialty: str
    date_range: AppointmentDateRange
    slots: list[AvailableAppointment]
    count: int = Field(ge=0)
    is_synthetic: Literal[True] = True
    disclaimer: str


class BestPracticeRecord(StrictModel):
    best_practice_id: str = Field(min_length=8, max_length=64)
    topic: str = Field(min_length=3, max_length=100)
    conflict_signature: str = Field(min_length=8, max_length=128)
    title: str = Field(min_length=5, max_length=160)
    summary: str = Field(min_length=10, max_length=2000)
    recommendation: str = Field(min_length=10, max_length=3000)
    rationale: str = Field(min_length=10, max_length=3000)
    applicability_conditions: list[str] = Field(max_length=30)
    source_policy_citations: list[str] = Field(min_length=2, max_length=20)
    generated_by_model: str = Field(min_length=3, max_length=150)
    approved_by: str = Field(min_length=2, max_length=150)
    status: Literal["active"] = "active"
    created_at: datetime


class BestPracticeSearchResult(StrictModel):
    topic: str
    matches: list[BestPracticeRecord]
    count: int = Field(ge=0)


class SaveBestPracticeInput(StrictModel):
    idempotency_key: str = Field(min_length=16, max_length=128)
    topic: str = Field(min_length=3, max_length=100)
    conflict_signature: str = Field(min_length=8, max_length=128)
    title: str = Field(min_length=5, max_length=160)
    summary: str = Field(min_length=10, max_length=2000)
    recommendation: str = Field(min_length=10, max_length=3000)
    rationale: str = Field(min_length=10, max_length=3000)
    applicability_conditions: list[str] = Field(max_length=30)
    source_policy_citations: list[str] = Field(min_length=2, max_length=20)
    generated_by_model: str = Field(min_length=3, max_length=150)


class SaveBestPracticeResult(StrictModel):
    best_practice: BestPracticeRecord
    created: bool
    collection: Literal["best-practices"] = "best-practices"


class ToolEnvelope[ResultT: BaseModel](StrictModel):
    trace_id: str
    tool_name: str
    data: ResultT


class ToolFailure(StrictModel):
    code: str
    message: str
    retryable: bool = False
