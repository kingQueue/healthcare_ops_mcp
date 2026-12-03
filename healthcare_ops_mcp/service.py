from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

from .data import ACTIVE_APPOINTMENT_STATUSES, FOLLOWUP_RULES, MEDICATION_GROUPS, PATIENTS
from .schemas import (
    AppointmentDateRange,
    AvailableAppointment,
    AvailableAppointmentsResult,
    MedicationAllergyConflict,
    MedicationAllergyResult,
    PatientSummaryResult,
    RequiredFollowup,
    RequiredFollowupsResult,
    ToolFailure,
)


class DomainError(Exception):
    def __init__(self, failure: ToolFailure):
        super().__init__(failure.message)
        self.failure = failure


def patient_or_error(patient_id: str) -> dict:
    patient = PATIENTS.get(patient_id)
    if patient is None:
        raise DomainError(
            ToolFailure(code="resource_not_found", message="Synthetic patient was not found.")
        )
    return patient


def patient_summary(patient_id: str) -> PatientSummaryResult:
    patient = patient_or_error(patient_id)
    return PatientSummaryResult.model_validate(
        {k: v for k, v in patient.items() if k != "appointments"}
    )


def medication_allergies(patient_id: str) -> MedicationAllergyResult:
    patient = patient_or_error(patient_id)
    active = [m for m in patient["medications"] if m["status"].casefold() == "active"]
    conflicts = []
    for allergy in patient["allergies"]:
        names = MEDICATION_GROUPS.get(allergy.casefold().strip(), {allergy.casefold().strip()})
        for medication in active:
            if any(name in medication["name"].casefold() for name in names):
                conflicts.append(
                    MedicationAllergyConflict(
                        medication=medication["name"],
                        allergy=allergy,
                        rule="deterministic synthetic-name cross-check",
                    )
                )
    return MedicationAllergyResult(
        patient_id=patient_id,
        checked_medications=len(active),
        documented_allergies=patient["allergies"],
        conflicts=conflicts,
        has_conflicts=bool(conflicts),
        disclaimer="Synthetic training check only; a clinician or pharmacist must verify it.",
    )


def required_followups(patient_id: str, *, now: datetime | None = None) -> RequiredFollowupsResult:
    patient = patient_or_error(patient_id)
    now = now or datetime.now(UTC)
    conditions = " ".join(patient["conditions"]).casefold()
    appointments = [
        {**item, "starts_at": datetime.fromisoformat(item["starts_at"])}
        for item in patient["appointments"]
    ]
    followups: list[RequiredFollowup] = []
    for keyword, specialty, days, citation in FOLLOWUP_RULES:
        if keyword not in conditions:
            continue
        active = next(
            (
                item
                for item in appointments
                if item["specialty"].casefold() == specialty.casefold()
                and item["status"].casefold() in ACTIVE_APPOINTMENT_STATUSES
                and item["starts_at"] >= now
            ),
            None,
        )
        followups.append(
            RequiredFollowup(
                specialty=specialty,
                timeframe_days=days,
                status="scheduled" if active else "missing",
                source=citation,
                reason=f"Synthetic follow-up rule matched condition keyword '{keyword}'.",
                appointment_id=active["appointment_id"] if active else None,
                scheduled_start=active["starts_at"] if active else None,
                appointment_status=active["status"] if active else None,
            )
        )
    for appointment in appointments:
        if any(
            item.specialty.casefold() == appointment["specialty"].casefold() for item in followups
        ):
            continue
        if (
            appointment["status"].casefold() in ACTIVE_APPOINTMENT_STATUSES
            and appointment["starts_at"] >= now
        ):
            followups.append(
                RequiredFollowup(
                    specialty=appointment["specialty"],
                    status="scheduled",
                    source="patient appointment record",
                    reason=f"Existing appointment status is '{appointment['status']}'.",
                    appointment_id=appointment["appointment_id"],
                    scheduled_start=appointment["starts_at"],
                    appointment_status=appointment["status"],
                )
            )
    return RequiredFollowupsResult(
        patient_id=patient_id,
        followups=followups,
        missing_count=sum(item.status == "missing" for item in followups),
    )


def available_appointments(
    specialty: str, date_range: AppointmentDateRange, max_results: int
) -> AvailableAppointmentsResult:
    occupied = {
        datetime.fromisoformat(item["starts_at"])
        for patient in PATIENTS.values()
        for item in patient["appointments"]
        if item["specialty"].casefold() == specialty.casefold()
        and item["status"].casefold() in ACTIVE_APPOINTMENT_STATUSES
    }
    slots: list[AvailableAppointment] = []
    current = date_range.start_date
    while current <= date_range.end_date and len(slots) < max_results:
        if current.weekday() < 5:
            for clinic_time in (time(9), time(13)):
                candidate = datetime.combine(current, clinic_time, tzinfo=UTC)
                if candidate not in occupied:
                    slots.append(
                        AvailableAppointment(specialty=specialty.strip(), starts_at=candidate)
                    )
                    if len(slots) >= max_results:
                        break
        current += timedelta(days=1)
    return AvailableAppointmentsResult(
        specialty=specialty.strip(),
        date_range=date_range,
        slots=slots,
        count=len(slots),
        disclaimer="Synthetic training availability only; a human must verify before booking.",
    )
