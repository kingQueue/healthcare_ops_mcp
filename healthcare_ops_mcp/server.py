from __future__ import annotations

import hmac
import html
import json
import logging
import os
import time
from typing import Annotated, Any

import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field, ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .schemas import (
    AppointmentDateRange,
    AvailableAppointmentsResult,
    BestPracticeSearchResult,
    MedicationAllergyResult,
    PatientSummaryResult,
    RequestMetadata,
    RequiredFollowupsResult,
    SaveBestPracticeInput,
    SaveBestPracticeResult,
    ToolEnvelope,
)
from .security import ActorAssertionError, verify_actor_assertion
from .service import (
    DomainError,
    available_appointments,
    medication_allergies,
    patient_summary,
    required_followups,
)
from .service import (
    save_best_practice as save_best_practice_service,
)
from .service import (
    search_best_practices as search_best_practices_service,
)

logger = logging.getLogger("healthcare_ops_mcp")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(message)s")

AUTH_META = {
    "required": True,
    "transport": "Google Cloud Run IAM ID token",
    "application_layer": "MCP_INTERNAL_SECRET",
    "trusted_client": "CarePath Cloud Run service account",
}

server = MCPServer(
    name="healthcare-ops-mcp",
    title="Healthcare Operations MCP",
    description="Private synthetic patient reads and governed best-practice tools.",
    instructions=(
        "Synthetic data only. Calls require workload identity, scoped metadata, and explicit "
        "confirmation for writes."
    ),
    version="1.1.0",
)


def _failure(code: str, message: str, *, retryable: bool = False) -> ToolError:
    return ToolError(json.dumps({"code": code, "message": message, "retryable": retryable}))


def _metadata(
    ctx: Context, *, allowed_roles: set[str], patient_id: str | None = None
) -> RequestMetadata:
    raw = dict(ctx.request_context.meta or {})
    try:
        metadata = RequestMetadata.model_validate(
            {
                "internal_secret": raw.get("carepath.internal_secret", ""),
                "actor_id": raw.get("carepath.actor_id", ""),
                "roles": raw.get("carepath.roles", []),
                "request_id": raw.get("carepath.request_id", ""),
                "trace_id": raw.get("carepath.trace_id", ""),
                "authorized_patient_ids": raw.get("carepath.authorized_patient_ids", []),
                "confirmed_actions": raw.get("carepath.confirmed_actions", []),
                "correlation_id": raw.get("carepath.correlation_id"),
                "actor_assertion": raw.get("carepath.actor_assertion", ""),
            }
        )
    except ValidationError as exc:
        raise _failure(
            "mcp_invalid_auth_metadata", "Required authentication metadata is invalid."
        ) from exc
    expected = os.environ.get("MCP_INTERNAL_SECRET", "")
    if len(expected) < 16 or not hmac.compare_digest(metadata.internal_secret, expected):
        raise _failure("mcp_unauthorized", "MCP authentication failed.")
    try:
        verify_actor_assertion(metadata.actor_assertion, metadata)
    except ActorAssertionError as exc:
        raise _failure("mcp_unauthorized", "MCP authentication failed.") from exc
    if not metadata.roles.intersection(allowed_roles):
        raise _failure("forbidden", "The actor is not authorized for this tool.")
    if (
        patient_id
        and "*" not in metadata.authorized_patient_ids
        and patient_id not in metadata.authorized_patient_ids
    ):
        raise _failure("patient_scope_forbidden", "The actor is not authorized for this patient.")
    return metadata


def _meta(
    domain: str,
    roles: list[str],
    *,
    timeout_seconds: float = 2.0,
    read_only: bool = True,
    requires_confirmation: bool = False,
) -> dict[str, Any]:
    return {
        "carepath": {
            "domain": domain,
            "authentication": {**AUTH_META, "allowed_roles": roles},
            "timeout_seconds": timeout_seconds,
            "idempotency": (
                "read-only and naturally idempotent"
                if read_only
                else "required idempotency key; exact replay returns the existing resource"
            ),
            "read_only": read_only,
            "requires_confirmation": requires_confirmation,
            "synthetic_data_only": True,
        }
    }


def _execute[ResultT: BaseModel](
    name: str, metadata: RequestMetadata, operation, result_type: type[ResultT]
) -> ToolEnvelope[ResultT]:
    started = time.perf_counter()
    try:
        result = result_type.model_validate(operation())
    except DomainError as exc:
        raise ToolError(exc.failure.model_dump_json()) from exc
    logger.info(
        json.dumps(
            {
                "event": "mcp_tool_call_completed",
                "tool_name": name,
                "trace_id": metadata.trace_id,
                "request_id": metadata.request_id,
                "actor_id": metadata.actor_id,
                "ok": True,
                "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return ToolEnvelope[result_type](trace_id=metadata.trace_id, tool_name=name, data=result)


CLINICAL = {"clinician", "coordinator", "administrator"}
MEDICATION = {"clinician", "administrator", "pharmacist"}


@server.tool(
    description="Read a compact summary for one synthetic patient.",
    meta=_meta("patient", sorted(CLINICAL)),
)
def get_patient_summary(
    patient_id: Annotated[str, Field(min_length=1, max_length=64)], ctx: Context
) -> ToolEnvelope[PatientSummaryResult]:
    metadata = _metadata(ctx, allowed_roles=CLINICAL, patient_id=patient_id)
    return _execute(
        "get_patient_summary", metadata, lambda: patient_summary(patient_id), PatientSummaryResult
    )


@server.tool(
    description="Run a deterministic synthetic medication/allergy cross-check.",
    meta=_meta("formulary", sorted(MEDICATION)),
)
def check_medication_allergies(
    patient_id: Annotated[str, Field(min_length=1, max_length=64)], ctx: Context
) -> ToolEnvelope[MedicationAllergyResult]:
    metadata = _metadata(ctx, allowed_roles=MEDICATION, patient_id=patient_id)
    return _execute(
        "check_medication_allergies",
        metadata,
        lambda: medication_allergies(patient_id),
        MedicationAllergyResult,
    )


@server.tool(
    description="List required and already-booked follow-ups for one synthetic patient.",
    meta=_meta("scheduling", sorted(CLINICAL)),
)
def list_required_followups(
    patient_id: Annotated[str, Field(min_length=1, max_length=64)], ctx: Context
) -> ToolEnvelope[RequiredFollowupsResult]:
    metadata = _metadata(ctx, allowed_roles=CLINICAL, patient_id=patient_id)
    return _execute(
        "list_required_followups",
        metadata,
        lambda: required_followups(patient_id),
        RequiredFollowupsResult,
    )


@server.tool(
    description="Find bounded synthetic appointment slots for a specialty and date range.",
    meta=_meta("scheduling", sorted(CLINICAL)),
)
def find_available_appointments(
    specialty: Annotated[str, Field(min_length=2, max_length=100)],
    date_range: AppointmentDateRange,
    max_results: Annotated[int, Field(ge=1, le=10)] = 5,
    *,
    ctx: Context,
) -> ToolEnvelope[AvailableAppointmentsResult]:
    metadata = _metadata(ctx, allowed_roles=CLINICAL)
    return _execute(
        "find_available_appointments",
        metadata,
        lambda: available_appointments(specialty, date_range, max_results),
        AvailableAppointmentsResult,
    )


@server.tool(
    description="Find active administrator-approved best practices for a conflict topic.",
    meta=_meta("best-practices", sorted(CLINICAL)),
)
def search_best_practices(
    topic: Annotated[str, Field(min_length=3, max_length=100)], ctx: Context
) -> ToolEnvelope[BestPracticeSearchResult]:
    metadata = _metadata(ctx, allowed_roles=CLINICAL)
    return _execute(
        "search_best_practices",
        metadata,
        lambda: search_best_practices_service(topic),
        BestPracticeSearchResult,
    )


@server.tool(
    description=(
        "Store one explicitly approved, generalized best practice as a FHIR PlanDefinition."
    ),
    meta=_meta(
        "best-practices",
        ["administrator"],
        timeout_seconds=5.0,
        read_only=False,
        requires_confirmation=True,
    ),
)
def save_best_practice(
    best_practice: SaveBestPracticeInput, *, ctx: Context
) -> ToolEnvelope[SaveBestPracticeResult]:
    metadata = _metadata(ctx, allowed_roles={"administrator"})
    if "save_best_practice" not in metadata.confirmed_actions:
        raise _failure(
            "confirmation_required",
            "Explicit administrator confirmation is required to store a best practice.",
        )
    return _execute(
        "save_best_practice",
        metadata,
        lambda: save_best_practice_service(best_practice, approved_by=metadata.actor_id),
        SaveBestPracticeResult,
    )


FUTURE_TOOLS = [
    ("get_lab_trends", "Return bounded normalized lab trends."),
    ("check_formulary_coverage", "Check plan-specific coverage and prior authorization."),
    ("find_home_health_agencies", "Find credentialed post-acute providers."),
    ("request_patient_transport", "Draft a transport request after human approval."),
]


async def health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "data_classification": "synthetic-only"})


async def schema_page(_: Request) -> HTMLResponse:
    live = "".join(
        f"<li><code>{html.escape(name)}</code><span>{html.escape(description)}</span></li>"
        for name, description in [
            ("get_patient_summary(patient_id)", "Compact synthetic patient summary"),
            ("check_medication_allergies(patient_id)", "Deterministic allergy cross-check"),
            ("list_required_followups(patient_id)", "Required and scheduled follow-ups"),
            (
                "find_available_appointments(specialty, date_range, max_results)",
                "Bounded synthetic slots",
            ),
            (
                "search_best_practices(topic)",
                "Read administrator-approved FHIR PlanDefinition guidance",
            ),
            (
                "save_best_practice(best_practice)",
                "Administrator-only confirmed FHIR PlanDefinition write",
            ),
        ]
    )
    future = "".join(
        f"<li class='future'><code>{html.escape(name)}</code><span>{html.escape(description)} Not implemented.</span></li>"
        for name, description in FUTURE_TOOLS
    )
    return HTMLResponse(f"""<!doctype html><html lang='en'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'><title>Healthcare Operations MCP</title>
<style>body{{font:15px/1.5 'Google Sans',Roboto,Arial,sans-serif;color:#202124;background:#f8f9fa;margin:0}}
main{{max-width:820px;margin:32px auto;background:#fff;border:1px solid #dadce0;padding:24px}}
h1{{font-size:24px;margin:0 0 8px;color:#1a73e8}}h2{{font-size:18px;margin-top:28px}}
ul{{list-style:none;padding:0}}li{{display:grid;gap:4px;border-top:1px solid #dadce0;padding:12px 0}}
code{{color:#174ea6}}span{{color:#5f6368}}.future{{opacity:.48}}.notice{{border-left:3px solid #1a73e8;padding:8px 12px;background:#e8f0fe}}
</style></head><body><main><h1>Healthcare Operations MCP</h1>
<p class='notice'>Synthetic data only. The MCP endpoint is private and requires Cloud Run IAM plus application authentication.</p>
<h2>Available governed tools</h2><ul>{live}</ul><h2>Potential tools to add in future</h2><ul>{future}</ul>
</main></body></html>""")


def create_app():
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=256 * 1024,
        max_sessions=100,
        host=os.environ.get("MCP_SERVER_HOST", "127.0.0.1"),
    )
    app.routes.insert(0, Route("/", schema_page, methods=["GET"]))
    app.routes.insert(1, Route("/healthz", health, methods=["GET"]))
    return app


def main() -> None:
    if len(os.environ.get("MCP_INTERNAL_SECRET", "")) < 16:
        raise RuntimeError("MCP_INTERNAL_SECRET must be configured with at least 16 characters.")
    signing_key = os.environ.get("BEST_PRACTICE_SIGNING_KEY", "")
    if signing_key and len(signing_key) < 32:
        raise RuntimeError("BEST_PRACTICE_SIGNING_KEY must have at least 32 characters.")
    uvicorn.run(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        server_header=False,
        date_header=False,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
