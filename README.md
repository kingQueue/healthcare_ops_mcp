# Healthcare Operations MCP

A standalone, read-only MCP service for CarePath's synthetic patient, medication-allergy, and
scheduling integrations. It is intentionally deployed separately from the CarePath Django app.

## Security boundary

- Cloud Run does **not** grant `allUsers` permission.
- Only CarePath's Cloud Run service account receives `roles/run.invoker` on this service.
- CarePath sends a Google-signed ID token with the MCP service URL as its audience.
- A Secret Manager-backed `MCP_INTERNAL_SECRET` is also required in MCP request metadata.
- Patient IDs and roles are checked again inside every tool.
- All live tools are read-only; no arbitrary SQL or outbound URL tool exists.
- The repository contains synthetic fixtures only.

## Local run

```powershell
$env:MCP_INTERNAL_SECRET = "replace-with-a-local-secret-at-least-16-chars"
python -m healthcare_ops_mcp.server
```

Human-readable schemas are at `/`; the MCP transport is `/mcp`; the minimal health check is
`/healthz`.

## Container

```powershell
docker build -t healthcare-ops-mcp:local .
```

The image uses a Chainguard build stage and a non-root, shell-free Chainguard runtime.

