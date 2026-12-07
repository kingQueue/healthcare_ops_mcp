# Healthcare Operations MCP

A standalone MCP service for CarePath's synthetic patient, medication-allergy, scheduling, and
governed best-practice operations. Patient tools are read-only; the single best-practice write is
administrator-only, explicitly confirmed, and idempotent. It is intentionally deployed separately
from the CarePath Django app.

## Security boundary

- Cloud Run does **not** grant `allUsers` permission.
- Only CarePath's Cloud Run service account receives `roles/run.invoker` on this service.
- CarePath sends a Google-signed ID token with the MCP service URL as its audience.
- A Secret Manager-backed `MCP_INTERNAL_SECRET` is also required in MCP request metadata.
- Patient IDs and roles are checked again inside every tool.
- Patient tools are read-only. `save_best_practice` is the only write and requires an administrator,
  an explicit confirmation marker, and an idempotency key. No arbitrary SQL or outbound URL tool exists.
- The repository contains synthetic fixtures only.

Cloud-only checks; each is off when its variable is unset, so local runs are unchanged:

- `MCP_ACTOR_ASSERTION_SIGNER` (the CarePath service-account email): every call must carry a
  JWT of at most 10 minutes signed by that account through IAM `signJwt`. Its actor, roles,
  patient scope, confirmed actions and request ID must match the call metadata, so the shared
  secret alone cannot impersonate a user.
- `BEST_PRACTICE_SIGNING_KEY` (at least 32 characters): saved best practices carry an HMAC of
  their content in a FHIR extension, and search returns only records whose signature verifies.
  Records written directly to the FHIR store, or edited after approval, are never shown.
- In the CarePath cheap stack the service uses internal-only ingress, so it is reached only
  through CarePath's Direct VPC egress.

## Local run

```powershell
$env:MCP_INTERNAL_SECRET = "replace-with-a-local-secret-at-least-16-chars"
python -m healthcare_ops_mcp.server
```

The default `PATIENT_DATA_BACKEND=local` uses the compact synthetic fixtures. To read the Synthea
patients from Cloud Healthcare API instead, first configure local Application Default Credentials
and then set the environment shown in `.env.example`:

```powershell
gcloud auth application-default login
$env:PATIENT_DATA_BACKEND = "gcp_fhir"
$env:FHIR_STORE_RESOURCE = "projects/carepathai-516523/locations/us-central1/datasets/carepath_ai_datastore/fhirStores/carepath_ai"
$env:BEST_PRACTICE_FHIR_STORE_RESOURCE = "projects/carepathai-516523/locations/us-central1/datasets/carepath_ai_datastore/fhirStores/best-practices"
$env:FHIR_DATA_CLASSIFICATION = "synthetic"
```

On Cloud Run, do not mount a service-account key. The MCP service identity receives
`roles/healthcare.fhirResourceReader` on the patient store and
`roles/healthcare.fhirResourceEditor` only on the dedicated best-practice store. Application
Default Credentials supplies short-lived credentials. Patient IDs are URL-encoded, the API origin is
fixed to `healthcare.googleapis.com`, related-resource searches are patient-scoped and bounded,
and upstream errors are translated without returning Healthcare API response bodies.

Human-readable schemas are at `/`; the MCP transport is `/mcp`; the minimal health check is
`/healthz`.

## Container

```powershell
docker build -t healthcare-ops-mcp:local .
```

The image uses a Chainguard build stage and a non-root, shell-free Chainguard runtime.

