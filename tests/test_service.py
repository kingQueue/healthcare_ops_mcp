from datetime import UTC, datetime

import pytest

from healthcare_ops_mcp.schemas import AppointmentDateRange
from healthcare_ops_mcp.service import DomainError, available_appointments, required_followups


def test_known_patient_keeps_booked_appointment():
    result = required_followups("synthetic-001", now=datetime(2026, 12, 3, tzinfo=UTC))
    primary = next(item for item in result.followups if item.specialty == "Primary Care")
    assert primary.status == "scheduled"
    assert primary.appointment_id == "synthetic-001-a1"
    assert primary.scheduled_start.isoformat() == "2026-12-05T10:00:00+00:00"
    assert result.missing_count == 0


def test_unknown_patient_fails_without_internal_details():
    with pytest.raises(DomainError) as error:
        required_followups("missing")
    assert error.value.failure.code == "resource_not_found"
    assert "Synthetic patient" in error.value.failure.message


def test_available_appointments_are_bounded_and_skip_occupied_slot():
    result = available_appointments(
        "Primary Care",
        AppointmentDateRange(start_date="2026-12-05", end_date="2026-12-09"),
        3,
    )
    assert result.count == 3
    assert all(slot.starts_at.isoformat() != "2026-12-05T10:00:00+00:00" for slot in result.slots)


def test_invalid_date_range_is_rejected():
    with pytest.raises(ValueError):
        AppointmentDateRange(start_date="2026-12-20", end_date="2026-12-01")
