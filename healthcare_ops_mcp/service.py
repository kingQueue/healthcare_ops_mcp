from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, date, datetime, time, timedelta

from .data import ACTIVE_APPOINTMENT_STATUSES, FOLLOWUP_RULES, MEDICATION_GROUPS
from .repository import RepositoryError, get_patient_repository
from .schemas import (
    AppointmentDateRange,
    AvailableAppointment,
    AvailableAppointmentsResult,
    BestPracticeSearchResult,
    MedicationAllergyConflict,
    MedicationAllergyResult,
    PatientSummaryResult,
    RequiredFollowup,
    RequiredFollowupsResult,
    SaveBestPracticeInput,
    SaveBestPracticeResult,
    ToolFailure,
)
from .security import record_signature, signing_enabled, verified

logger = logging.getLogger("healthcare_ops_mcp")


class DomainError(Exception):
    def __init__(self, failure: ToolFailure):
        super().__init__(failure.message)
        self.failure = failure


def patient_or_error(patient_id: str) -> dict:
    try:
        patient = get_patient_repository().get_patient(patient_id)
    except RepositoryError as exc:
        raise DomainError(exc.failure) from exc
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


def _has_condition(keyword: str, conditions: str) -> bool:
    """Whole words only, so "prediabetes" (also "pre-diabetes") is not taken for diabetes."""
    return bool(re.search(rf"(?<!pre-)(?<!pre )\b{re.escape(keyword)}\b", conditions))


def with_age_visit(rules: list[tuple], birth_date: date | str | None, today: date) -> list[tuple]:
    """Add the visit policy requires for everyone: primary care for adults, a pediatrician for
    children. The adult rule replaces the one for hypertension, which a child must not get."""
    try:
        born = date.fromisoformat(str(birth_date)[:10])
    except ValueError:
        return rules
    if born > today:
        return rules
    others = [rule for rule in rules if rule[0] != "Primary Care"]
    if today.year - born.year - ((today.month, today.day) < (born.month, born.day)) >= 18:
        reason = "Policy requires a primary care visit for every adult discharged home."
        return [*others, ("Primary Care", 14, "[HVHS-DISCH-2026.1]", reason)]
    days = 2 if (today - born).days < 28 else 3
    reason = "Policy requires a primary pediatrician visit after every pediatric discharge."
    return [*others, ("Pediatrics", days, "[HVHS-PEDS-2025.1 §3.3]", reason)]


def required_followups(patient_id: str, *, now: datetime | None = None) -> RequiredFollowupsResult:
    patient = patient_or_error(patient_id)
    now = now or datetime.now(UTC)
    conditions = " ".join(patient["conditions"]).casefold()
    appointments = [
        {
            **item,
            "starts_at": (
                datetime.fromisoformat(item["starts_at"].replace("Z", "+00:00"))
                if item.get("starts_at")
                else None
            ),
        }
        for item in patient["appointments"]
    ]
    followups: list[RequiredFollowup] = []
    rules = [
        (specialty, days, citation, f"Follow-up rule matched condition keyword '{keyword}'.")
        for keyword, specialty, days, citation in FOLLOWUP_RULES
        if _has_condition(keyword, conditions)
    ]
    rules = with_age_visit(rules, patient.get("birth_date"), now.date())
    for specialty, days, citation, reason in rules:
        if any(item.specialty == specialty for item in followups):
            continue  # two names for one condition need one visit
        active = next(
            (
                item
                for item in appointments
                if item["specialty"].casefold() == specialty.casefold()
                and item["status"].casefold() in ACTIVE_APPOINTMENT_STATUSES
                and (item["starts_at"] is None or item["starts_at"] >= now)
            ),
            None,
        )
        followups.append(
            RequiredFollowup(
                specialty=specialty,
                timeframe_days=days,
                status="scheduled" if active else "missing",
                source=citation,
                reason=reason,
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
            and (
                appointment["starts_at"] is None or appointment["starts_at"] >= now
            )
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
    occupied = get_patient_repository().occupied_appointment_starts(specialty)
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


def search_best_practices(topic: str) -> BestPracticeSearchResult:
    try:
        found = get_patient_repository().search_best_practices(topic)
    except RepositoryError as exc:
        raise DomainError(exc.failure) from exc
    # Only content whose approval signature verifies is shown (signing is on in cloud).
    matches = [_unsigned(item) for item in found if verified(item)]
    if len(matches) < len(found):
        logger.warning(
            "best_practice_signature_rejected topic=%s rejected=%d",
            topic,
            len(found) - len(matches),
        )
    return BestPracticeSearchResult(topic=topic, matches=matches, count=len(matches))


def save_best_practice(
    best_practice: SaveBestPracticeInput, *, approved_by: str
) -> SaveBestPracticeResult:
    resource_id = "bp-" + hashlib.sha256(
        best_practice.idempotency_key.encode("utf-8")
    ).hexdigest()[:32]
    payload = {
        **best_practice.model_dump(mode="json"),
        "best_practice_id": resource_id,
        "approved_by": approved_by,
    }
    if signing_enabled():
        payload["approval_signature"] = record_signature(payload)
    try:
        stored, created = get_patient_repository().save_best_practice(payload)
    except RepositoryError as exc:
        raise DomainError(exc.failure) from exc
    return SaveBestPracticeResult(best_practice=_unsigned(stored), created=created)


def _unsigned(record: dict) -> dict:
    return {k: v for k, v in record.items() if k != "approval_signature"}
