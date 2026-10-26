# Protocol v1 (summary)

Authoritative contract: the live OpenAPI document at `GET /openapi.json` (generated from `kita/protocol.py`). JSON over HTTP; auth `Authorization: Bearer <token>`; errors `{"error": {"code", "message"}}`.

| Who | Endpoint | Purpose |
|---|---|---|
| any | `GET /v1/health` (no auth) | liveness, protocol and software version |
| client | `PUT /v1/artifacts?name=` + headers `Content-Length`, `X-Kita-Sha256` | upload an input (verified, atomic) |
| client | `POST /v1/jobs` | submit a `TaskSpec`; 201 new, 200 same idempotency key and spec, 409 same key different spec |
| client/admin | `GET /v1/jobs`, `GET /v1/jobs/{id}`, `POST /v1/jobs/{id}/cancel` | status (includes attempts and the latest placement decision), cancel |
| client/worker/admin | `GET /v1/artifacts/{id}` | download (owner, or the worker holding an attempt that needs it); returns `X-Kita-Sha256` |
| worker | `POST /v1/workers/register` | capabilities: platform, arch, handlers+schema versions, tags, slots |
| worker | `POST /v1/workers/claim` `{accepting, free_slots}` | liveness + ask for work; 200 `Assignment` or 204 |
| worker | `POST /v1/attempts/{id}/heartbeat` `{lease_token}` | renew lease; response `{cancel}` |
| worker | `PUT /v1/attempts/{id}/outputs/{name}` + `X-Kita-Lease` | upload an output for this attempt |
| worker | `POST /v1/attempts/{id}/complete` | `succeeded` (output refs) / `failed` (structured error) / `cancelled`, plus measurements |
| worker | `POST /v1/attempts/{id}/reject` | admission control said no; no retry consumed |
| any | `GET /v1/workers` | visibility |
| admin | `POST /v1/workers/{id}/disable` / `enable` | take a worker out of / back into rotation |

`TaskSpec` fields: `task_type`, `task_schema`, `idempotency_key`, `inputs[{name, artifact_id}]`, `params` (JSON, <= 64 KB, no secrets), `outputs[names]`, `requirements{platforms, archs, tags, placement}`, `priority` (-10..10), `timeout_s`, `max_attempts`, `scheduling{objective, max_deferral_s, local_fallback, est_exec_s, est_output_bytes}`. Client identity comes from the token, not the body. Worker identity and local/remote location come from the coordinator's config for its token.

`Assignment` (all a worker ever receives): `attempt_id`, `lease_token`, `lease_ttl_s`, `job_id`, `task_type`, `task_schema`, `params`, `inputs[{name, artifact_id, sha256, size}]`, `outputs`, `timeout_s`.

Versioning: `PROTOCOL_VERSION = 1`, reported by `/v1/health`. Breaking changes get `/v2/`. Task payloads version independently via `task_schema`.
