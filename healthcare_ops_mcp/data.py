from __future__ import annotations

from datetime import datetime

# Deliberately synthetic and compact. No contact details, addresses, identifiers from real people,
# or free-text clinical notes are stored in this portfolio service.
PATIENTS = {
    "synthetic-001": {
        "patient_id": "synthetic-001",
        "full_name": "Avery Morgan",
        "birth_date": "1964-05-18",
        "conditions": ["Hypertension"],
        "allergies": [],
        "medications": [{"name": "Lisinopril", "dosage": "10 mg daily", "status": "active"}],
        "recent_observations": [{"display_name": "Blood Pressure", "value": "124/82", "unit": ""}],
        "appointments": [
            {
                "appointment_id": "synthetic-001-a1",
                "specialty": "Primary Care",
                "status": "booked",
                "starts_at": "2026-12-05T10:00:00+00:00",
            }
        ],
    },
    "workflow-patient": {
        "patient_id": "workflow-patient",
        "full_name": "Synthetic Workflow Patient",
        "birth_date": None,
        "conditions": ["Hypertension"],
        "allergies": [],
        "medications": [],
        "recent_observations": [],
        "appointments": [],
    },
}

FOLLOWUP_RULES = (
    ("heart failure", "Cardiology", 7, "[HVHS-CARD-2025.1 §6.2]"),
    ("diabetes", "Endocrinology", 14, "[HVHS-DIAB-2026.1]"),
    ("hypertension", "Primary Care", 14, "[HVHS-DISCH-2026.1]"),
    ("stroke", "Neurology", 7, "[HVHS-STROKE-2024.4 §3.5]"),
    ("copd", "Pulmonology", 14, "[HVHS-COPD-2025.1 §5.1]"),
    ("emphysema", "Pulmonology", 14, "[HVHS-COPD-2025.1 §5.1]"),
    ("chronic obstructive", "Pulmonology", 14, "[HVHS-COPD-2025.1 §5.1]"),
)
ACTIVE_APPOINTMENT_STATUSES = {"booked", "pending", "proposed", "scheduled", "waitlist"}
MEDICATION_GROUPS = {
    "penicillin": {"penicillin", "amoxicillin", "ampicillin"},
    "sulfonamides": {"sulfonamide", "sulfamethoxazole", "trimethoprim-sulfamethoxazole"},
}


def parsed_appointments(patient: dict) -> list[dict]:
    return [
        {**item, "starts_at": datetime.fromisoformat(item["starts_at"])}
        for item in patient["appointments"]
    ]
