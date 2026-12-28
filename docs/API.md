# API spec

- **Gateway:** `http://localhost:8000`. **Stub tools:** `http://localhost:9000` (inside Docker: `http://stubs:9000`).
- All bodies are JSON.
- `docs/DESIGN.md` lists which features are proven. Features 9–12 are in "Planned endpoints" and exist only if that list says so.

## Gateway API

### Headers

| Header | Used on | Meaning |
|---|---|---|
| `X-Agent-Id` | Call endpoints, required | Who is calling. Any non-empty string. There is no real authentication. |
| `Idempotency-Key` | `POST /tools/{name}/calls`, optional | Same key from the same agent means the same call. 1 to 255 characters. Without a key, every request is a new call. |
| `X-Request-Id` | Any, optional | Copied into the response and every log line. Generated if missing. |

Admin endpoints (tools, permissions) need no header and are open in this build.

### Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /health` | Is the gateway up and connected to Postgres? |
| `PUT /tools/{name}` | Register or replace a tool |
| `GET /tools` | List registered tools |
| `PUT /agents/{agent_id}/permissions` | Set which tools an agent may call |
| `POST /tools/{name}/calls` | Run a tool |
| `GET /calls/{call_id}` | Read a call's state and result |
| `GET /audit/verify` | Check the audit chain |

### Run a tool

```bash
curl -X POST http://localhost:8000/tools/echo/calls \
  -H 'X-Agent-Id: agent-1' \
  -H 'Idempotency-Key: demo-key-1' \
  -H 'Content-Type: application/json' \
  -d '{"input": {"message": "hello"}}'
```

`200`:

```json
{
  "call_id": "3f2b8a1c-0d4e-4c7a-9b1e-5a6d7c8e9f00",
  "state": "succeeded",
  "tool": "echo",
  "result": {"message": "hello"},
  "attempts": 1,
  "filter_actions": []
}
```

- The request waits until the call finishes.
- `filter_actions` lists what filters changed or flagged, for example `{"filter": "pii_masking", "action": "changed", "reason": "1 email, 1 phone masked"}`.
- **Repeated key, same input:** the stored response is returned and the tool is not run again. The status and body are the same bytes as the first response, and the header `X-Idempotent-Replay: true` marks it as a repeat. This includes stored failures, so use a new key to try again.
- **Repeated key while the first call is running:** the request waits for that call and returns its response. It waits as long as the call can take: the tool's timeout for each attempt, plus the waits between retries. Only if the call is still unfinished after that does it return `202` with `{"call_id": "...", "state": "running", "tool": "echo"}` to poll.
- **Repeated key, different input or tool:** refused with `422 idempotency_key_reused`. The first call is not affected.
- **A key is used only when the call is admitted.** A refused request (any 4xx, or a 503) does not use up its key.

### Status codes and errors

Every error has this shape. Errors after admission also carry `call_id`, `state`, `tool` and `attempts`.

```json
{
  "error": {
    "code": "rate_limited",
    "message": "Rate limit reached: 10 calls per 60 seconds for this agent and tool.",
    "details": {"retry_after_seconds": 42}
  },
  "request_id": "b7e2c1d0"
}
```

Checks run in the order of this table, and the first failure is returned.

| Case | Status | `error.code` | `details` and headers |
|---|---|---|---|
| Success | 200 | | |
| No `X-Agent-Id` | 401 | `missing_agent_id` | |
| `Idempotency-Key` is empty or over 255 characters | 400 | `invalid_idempotency_key` | |
| Body too big or nested too deep | 413 | `blocked_by_filter` | `filter: size_limit`, `reason` |
| Body is not valid JSON | 400 | `invalid_json` | |
| Tool is not registered | 404 | `unknown_tool` | |
| Agent may not use the tool | 403 | `not_permitted` | |
| Input fails the tool's schema | 422 | `invalid_input` | `fields`: the path and problem of each wrong field |
| Input blocked by a filter, or the filter failed | 400 | `blocked_by_filter` | `filter`, `reason` |
| Same key, different input | 422 | `idempotency_key_reused` | |
| Rate limit reached | 429 | `rate_limited` | `Retry-After` header, in seconds |
| Circuit open | 503 | `circuit_open` | `Retry-After` header |
| Tool at its concurrency cap | 503 | `tool_busy` | `Retry-After` header |
| Tool failed after all retries | 502 | `tool_failed` | `attempts`, `last_error`, `may_have_executed` |
| Tool answered 4xx | 502 | `tool_rejected` | `tool_status`. Not retried. |
| Outcome unknown, tool not safe to re-send | 502 | `outcome_unknown` | `may_have_executed: true` |
| Output blocked by a filter | 502 | `blocked_by_filter` | `filter`, `reason`. The output is withheld. |

`fields` is a list such as `[{"path": "customer.email", "problem": "is required"}]`. A problem with the input as a whole has the path `(input)`.

Other codes, outside the order above:

| Case | Status | `error.code` |
|---|---|---|
| Registration with a missing or wrong field | 422 | `invalid_request`, with `fields` |
| Path that doesn't exist | 404 | `not_found` |
| Tool's input schema has a reference that can't be resolved. The call is refused. | 500 | `invalid_tool_schema` |
| Unexpected error inside the gateway | 500 | `internal_error` |

**Retries.** A call gets `RETRY_MAX_ATTEMPTS` attempts in total (default 3). The wait before a retry doubles each time, starting from `RETRY_BASE_DELAY_SECONDS` (default 0.25) and capped at `RETRY_MAX_DELAY_SECONDS` (default 5); half of each wait is fixed and half is random. Each attempt has its own timeout: the tool's `timeout_ms` plus half a second. `last_error` is `http_<status>`, `timeout`, `connection_error` (the request never left), `connection_dropped` or `invalid_response`.

To see the gateway's own timeout fire on the slow tool, set `ignore_deadline` on it. Otherwise the slow tool stops at its deadline and answers `504`, which is retried.

**Checks that send many calls.** One agent gets 10 calls per minute for each tool, so the 11th call in a minute returns `429` whatever else is being tested. For the flaky-tool, concurrency-cap and circuit-breaker checks, use a different `X-Agent-Id` for each call (each needs permission for the tool), or start the gateway with a higher `RATE_LIMIT_PER_MINUTE`.

### Other endpoints

**Register or replace a tool.** Returns `200` with the stored tool.

```bash
curl -X PUT http://localhost:8000/tools/echo \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "http://stubs:9000/echo",
    "input_schema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
    "risk_level": "read",
    "safe_to_resend": true,
    "filters": ["size_limit", "url_guard", "injection_check", "pii_masking", "untrusted_output"],
    "timeout_ms": 5000,
    "max_in_flight": 5
  }'
```

- The name may hold lowercase letters, digits, `-` and `_`, up to 63 characters.
- Required: `url`, `input_schema`, `risk_level` (`read`, `write` or `destructive`) and `safe_to_resend`.
- Optional: `output_schema`, `filters` (default: all five), `timeout_ms` and `max_in_flight`.

**List tools.** Returns `{"tools": [...]}`.

```bash
curl http://localhost:8000/tools
```

**Set an agent's permissions.** Replaces the agent's whole list, and returns `200` with `{"agent_id": "agent-1", "tools": ["echo", "slow"]}`. If any tool in the list isn't registered, it returns `404 unknown_tool` and changes nothing. An agent with no list can call nothing.

```bash
curl -X PUT http://localhost:8000/agents/agent-1/permissions \
  -H 'Content-Type: application/json' \
  -d '{"tools": ["echo", "slow"]}'
```

The rate limit is the same for every agent and tool: `RATE_LIMIT_PER_MINUTE` calls (default 10) in any `RATE_LIMIT_WINDOW_SECONDS` (default 60). A `429` carries a `Retry-After` header with the seconds until the next place is free. Calls refused for any other reason don't count.

**Read a call.** For a finished call, returns `200` with exactly the body the agent got when it ran. For a call still running, returns `call_id`, `state`, `tool` and `attempts`. Returns `404 unknown_call` if there is no such call or it belongs to another agent.

```bash
curl http://localhost:8000/calls/3f2b8a1c-0d4e-4c7a-9b1e-5a6d7c8e9f00 -H 'X-Agent-Id: agent-1'
```

- States: `pending`, `running`, `succeeded`, `failed`.
- **After a gateway crash**, a call that was running stays `running` until its lease expires. The lease lasts for one attempt (the tool's timeout plus half a second) plus `LEASE_MARGIN_SECONDS` (default 2.5), so about 8 s with default settings. Any running gateway then takes the call over within `SWEEP_INTERVAL_SECONDS` (default 1). If the tool is `safe_to_resend`, it is sent again with the same call ID. If not, and a request may have reached it, the call ends as `failed` with `outcome_unknown` and `last_error: gateway_restarted`. To get the result, send the same request again with the same `Idempotency-Key`; that request waits for the call to finish.

**Health.** Returns `200` with `{"status": "ok"}`, or `503` if Postgres can't be reached.

```bash
curl http://localhost:8000/health
```

**Verify the audit chain.** Always returns `200` when the check ran; `status` holds the result.

```bash
curl http://localhost:8000/audit/verify
```

```json
{"status": "broken", "records": 119, "problems": [
  {"seq": 17, "problem": "edited"},
  {"seq": 23, "problem": "missing"}
]}
```

An unchanged chain returns `{"status": "ok", "records": 120, "problems": []}`.

- `edited`: the record no longer matches its hash, or its hash was recalculated and the next record no longer points at it.
- `missing`: the record with that number is gone. This includes the newest records, because a separate row remembers the newest number.
- `records` is how many records were read. Every problem is listed, up to 100.

**What is recorded.** Every call that was admitted gets one `call_finished` record when it ends: call ID, agent, tool, input, final state, error code, attempt count, start and finish times, and request ID. Emails and phone numbers in the input are masked before the record is stored. The tool's result is not stored. Every refused call gets a `call_refused` record with the agent, tool, error code and status, without the input. A repeated request with an `Idempotency-Key` is not a new call and adds no record.

**Read the audit log.** Records in order, a page at a time. Pass `next_after_seq` back as `after_seq` to read on. `limit` is 1 to 200, default 50.

```bash
curl 'http://localhost:8000/audit?after_seq=0&limit=50'
```

**Latency per tool** is written to the JSON log (`tool`, `tool_ms`, `gateway_ms`, `request_id`). There is no metrics endpoint.

### Planned endpoints (features 9–12)

| Feature | Endpoint | Behaviour |
|---|---|---|
| 9 Background calls | `POST /tools/{name}/calls` with `"mode": "background"` and optional `"webhook_url"` | `202` with `call_id`. Poll `GET /calls/{call_id}`. |
| 9 Webhooks | `POST` to the `webhook_url` | Signed with HMAC-SHA256. The delivery ID stays the same on every retry. |
| 10 Approval | `POST /calls/{call_id}/approve` or `/reject`, with `X-Approver-Id` | A destructive call returns `202` with state `pending_approval`. The approver can't be the calling agent. |
| 11 Credentials | `PUT /tools/{name}/credential` | Stores or replaces the credential. No endpoint returns it. |
| 12 Audit filters | `GET /audit?agent_id=&tool=&from=&to=` | Filters on top of the paging that already exists. |

## Tool contract

The gateway sends:

```
POST <tool url>
Content-Type: application/json
Idempotency-Key: <call_id>
X-Attempt: 1
X-Request-Id: <request id>
X-Tool-Timeout-Ms: 5000

{"input": { ... }}
```

`Idempotency-Key` is the call ID, and it is the same on every attempt of one call.

| Tool's answer | Gateway treats it as |
|---|---|
| `200` with `{"output": ...}` | Success |
| `4xx` | Refused. The call fails with no retry. |
| `5xx` | Nothing was done. Retried with backoff. |
| No answer in time, or a dropped connection | Unknown. Re-sent only if the tool is `safe_to_resend`. |

A tool registered with `safe_to_resend: true` promises to:

- do the work once per `Idempotency-Key` and return the same output for a repeat;
- make a repeat wait if the first request is still running, not answer `409`;
- forget the key after a `5xx`, so a retry can succeed;
- stop working when `X-Tool-Timeout-Ms` runs out.

### Stub tools

All six run in one service and use fake data.

| Tool | Path | Input | Behaviour | `safe_to_resend` | Risk |
|---|---|---|---|---|---|
| `echo` | `/echo` | `{"message": string}` | Answers instantly and always succeeds | true | read |
| `slow` | `/slow` | `{"message": string}` | Takes 1–10 s | true | read |
| `flaky` | `/flaky` | `{"message": string}` | Fails about 30% of the time with a 5xx or a dropped connection | true | read |
| `pii` | `/pii` | `{"customer_id": string}` | Returns a fake name, email and phone number | true | read |
| `hostile` | `/hostile` | `{"url": string}` | Can return injected instructions, oversized output or wrongly shaped output | true | read |
| `destructive` | `/destructive` | `{"record_id": string}` | Pretends to delete a record | false | destructive |

`echo` is the always-succeeding tool for the rate-limit check. Its `max_in_flight` is 20, so the cap doesn't interfere; the others use 5.

Controls for tests, on the stub service:

| Endpoint | Purpose |
|---|---|
| `GET /stats` | Per tool: `requests`, `executions`, `in_flight`, `peak_in_flight` |
| `POST /reset` | Clears the counters and settings |
| `GET /history/{tool}` | The tool's recent requests: `key`, `attempt` and arrival time `at` |
| `POST /config/flaky` | `failure_rate` (default 0.3), `fail_next` (the next N requests fail for certain), `failure_kind`: `error` (500, nothing done), `drop` (work done, then the connection is cut), `reject` (400) or `mixed` |
| `POST /config/slow` | `min_seconds`, `max_seconds`, `ignore_deadline` (keep working past the gateway's deadline), `work_first` (do the work, then answer late) |
| `POST /config/hostile` | Planned: `{"mode": "inject"}`, also `oversize`, `wrong_shape`, `normal` |

- **`requests` and `executions` differ on purpose.** `requests` counts HTTP requests and `executions` counts how often the work was done. After a re-send, one call can show 2 requests and 1 execution.
- The stubs remember keys in memory only. In crash tests, restart the gateway and leave the stubs running.

## Changelog

- **28 Dec, 15:50.** Added the codes `invalid_request`, `not_found`, `invalid_tool_schema` and `internal_error`. Showed the shape of `fields`. Said which characters a tool name may hold.
- **28 Dec, 16:00.** Said what setting permissions returns, and that an unregistered tool in the list gives `404`. Named the two rate-limit settings.
- **28 Dec, 16:12.** Idempotency: keys are 1 to 255 characters (`invalid_idempotency_key`), a repeat carries `X-Idempotent-Replay: true`, and the `202` body is shown. `GET /calls/{call_id}` returns `unknown_call` for a missing call. Corrected the rate-limit message in the error example.
- **28 Dec, 16:22.** Retries: named the three retry settings and the values of `last_error`. Listed the stub controls that now exist: `/history/{tool}`, `/config/flaky` and `/config/slow`.
- **28 Dec, 16:33.** Crash safety: said how long a lease lasts, named the two settings, and added `last_error: gateway_restarted`.
- **28 Dec, 16:45.** Audit log: explained `edited` and `missing`, said what each record holds, and moved `GET /audit` paging from planned to built. Its filters are still planned.
