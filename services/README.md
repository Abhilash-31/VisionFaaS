# Services

| Folder | What | Milestone |
|---|---|---|
| `platform/` | Node.js (Express 5): REST API (`src/main-api.js`) and event gateway (`src/main-gateway.js`) | O1 |
| `dashboard/` | React + Vite dashboard; built into the platform image and served by the API | O1 (metrics in O4) |
| `policy-controller/` | Policy C controller: EWMA of inter-arrival gaps -> patch `cooldownPeriod` | O5 (not built yet) |

## REST API (http://localhost:18080)

| Method and path | Purpose |
|---|---|
| `GET /api/functions` | list functions with live pod counts and queue length |
| `POST /api/functions` | register: `{name, code, memoryMb, timeoutS, policy, cooldownS, maxReplicas, trigger: {type, bucket, prefix, suffix}}` |
| `GET /api/functions/:name` | one function, with its pods (and pod errors) |
| `PUT /api/functions/:name` | change settings or code (rolls the pods) |
| `POST /api/functions/:name/redeploy` | apply again |
| `DELETE /api/functions/:name` | remove the function and its Kubernetes objects |
| `GET /api/functions/:name/invocations` | recent invocations, newest first |
| `POST /api/upload?bucket=&key=` | upload a file (body = file) like any S3 client |
| `GET /api/objects?bucket=&key=` | read an object back (thumbnails, JSON results) |

## Gateway (http://localhost:18081, in-cluster `gateway:8080`)

| Method and path | Purpose |
|---|---|
| `POST /events/storage` | object-store webhook (S3 event format, bearer token) |
| `POST /invoke/:name[?wait=true]` | HTTP trigger: body = image, or JSON `{bucket, key}` |
| `GET /results/:jobId` | a job's result |

## Shared protocol (Redis)

* queue per function: list `fn:<name>`; job `{"job_id", "function", "bucket", "key", "trigger", "received_at", "enqueued_at"}`
* result: `SET result:<job_id>` (JSON) and `RPUSH done:<job_id>`
* history: `LPUSH invocations:<name>` (last 200)
* arrivals for Policy C: sorted set `arrivals:<name>` (last hour)
* `job_by_object:<name>:<bucket>/<key>` -> job id (lets the benchmarks find the job an upload created)
