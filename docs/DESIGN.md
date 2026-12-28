# Design note

Stack: Python, FastAPI, Postgres, Docker Compose. All state is in Postgres, so it survives a restart.

## 1. Data model

- `tools`: URL, schemas, filters, risk level, `safe_to_resend`, timeout, max in flight
- `agent_permissions`: agent, tool
- `rate_limit_state`: per agent and tool, the last 10 admitted times
- `calls`: agent, tool, idempotency key, input, masked result, state, lease
- `calls` also holds the attempt count and whether an attempt is in flight (see "Changes during the day")
- `tool_slots`: one row per allowed concurrent call. `tool_breakers`: one row per tool
- `audit_log`: sequence number, masked record, `prev_hash` (unique), `hash`. `audit_head`: latest number and hash

## 2. Rate limit

- **Sliding window:** at most 10 admitted calls in any 60 seconds. A fixed window can let 20 through around a reset, and a token bucket about 19.
- **Exact under load:** one SQL statement checks and records the call under a row lock, so simultaneous requests are decided one at a time.
- **Trade-off:** no smoothing. Ten calls at once can mean 60 seconds of 429s.

## 3. No double runs

- **States:** `pending → running → succeeded | failed`.
- **Same key:** return the stored result, waiting if the first call is still running. Different input: 422. No key: a new call.
- **Lease:** `running` is saved with an expiry time before sending, and renewed before each attempt. A sweeper picks up calls whose lease has expired.
- **Crashes and timeouts, one rule:** I can't know whether the tool acted. A tool flagged `safe_to_resend` recognises repeated call IDs, so I re-send with the same ID. Otherwise the call ends as `failed` / `outcome_unknown`.
- **Retries:** 3 attempts with backoff on 5xx, timeouts and connection errors; never on a 4xx.
- **Departure from the brief:** a tool not flagged safe is not retried after a timeout or dropped connection. I put "must not run twice" above "retry timeouts".

## 4. Audit chain

- Each record's hash covers its own text plus the previous record's hash. Refused calls get a record too.
- A writer locks `audit_head`, inserts the record and updates the head in one transaction, so two records can't share a predecessor.
- **Personal data:** emails and phone numbers are masked before hashing. The tool's result isn't logged, because masking misses names.

## 5. Concurrency

- **Cap:** a call claims a free `tool_slots` row, or gets a 503 straight away.
- **Slots:** held for the whole call, retries included. After a timeout or crash they expire with the lease, because the tool may still be working.
- **Breaker:** opens after 10 failures in a row, waits 15 s, then lets one test call through. Five in a row would trip by chance on the 30% flaky tool.
- **Times:** tool deadline 5 s < gateway timeout 5.5 s < lease 8 s < cooldown 15 s.

## 6. Safety filters

Input filters run before the call takes a slot; output filters run before the result is stored or returned. Each tool lists its filters in `tools.filters`, so changing them needs no code. A filter that errors denies the call.

| Filter | Misses |
|---|---|
| Size limit | Small input that is expensive for the tool |
| URL guard | DNS that changes after the check; redirects inward |
| Injection check | Encoded or reworded attacks |
| Personal-data masking | Names, addresses, unusual formats |
| Untrusted output | Reworded or translated instructions |

## 7. Order of checks

Size → permission → schema → input filters → admission (key, rate limit, breaker and slot, in one transaction) → tool call → output filters → final state and audit record.

- Cheap checks come first. Permission comes before schema, so a forbidden agent learns nothing about the tool.
- If any part of admission refuses, all of it is undone. Refused calls, retries and repeated keys use no rate-limit place.

## 8. Features 9–13

- **9:** background calls start as `pending` and reuse the lease and recovery. A `webhook_deliveries` table holds a fixed delivery ID.
- **10:** new states such as `pending_approval`, plus an `approvals` table. The caller can't approve.
- **11:** a `tool_credentials` table, encrypted, one row per version.
- **12:** page by sequence number. `audit_head` reveals deleted newest records.
- **13:** the audit lock is the likely bottleneck, so it is held briefly.

## 9. Not building

- **Order after 1–6:** 8, 7, 12, 11, 10, 9, 13, cutting from the end if time runs out. Filters go first: most points, and each is proven alone.
- **Real authentication:** agents are identified by a header, which can be faked.
- **A real LLM agent or a UI:** a small script plays the agent.

## Changes during the day

- **No `call_attempts` table.** Crash recovery only needs to know how many attempts were made and whether the last one was still in flight. Two columns on `calls` hold that, so I dropped the table.
- **Backoff jitter.** Half of each wait is fixed and half is random, so a test can prove the wait grows.
- **A crash between two attempts is not "unknown".** The last attempt's answer was recorded, so any tool may be retried.
- **Refused calls are audited without their input.** It was never accepted, and it may be huge or hostile.
- **Repeated requests add no audit record.** They run nothing and create no call.

## What I've proven

| Feature | Points | Proof |
|---|---|---|
| 1 Tool registry | 4 | `tests/test_registry.py`. Tools are registered, replaced, listed and still there after a restart. Input that fails the schema gets a 422 naming the wrong field, and the stub's counter shows the tool was never called. |

| 2 Policy engine | 10 | `tests/test_policy.py`. An agent without permission gets a 403 and the tool is never called. With 50 calls at the same moment, exactly 10 get through and 40 get a 429. The limit is still right after a restart, and a control test shows that a count-then-insert limiter fails under the same load. |

| 3 Idempotency | 10 | `tests/test_idempotency.py`. A repeated key gets the same bytes back and the tool runs once: after the call finished, while it is still running, and for 20 requests at the same moment. The same key with different input is refused with a 422. |

| 4 Retries | 6 | `tests/test_retries.py`. Two failures then a success take three attempts with a growing wait. A tool that keeps failing is given up after three attempts, a 4xx is not retried, and a slow tool times out while other requests are still answered. After a timeout, a tool that recognises repeats is sent the same call ID and does the work once; one that doesn't stops with `outcome_unknown`. |

| 5 Crash safety | 10 | `tests/test_crash.py`. A gateway process is killed mid-call. After the restart the call reaches a final state: a tool that recognises repeats is sent the same call ID and does the work once; one that doesn't ends as `outcome_unknown` and gets no second request. A live call is never taken over, including one that retries for longer than a lease. |

| 6 Tamper-evident audit log | 10 | `tests/test_audit.py`. A row edited straight in Postgres is reported as `edited`, even if its hash was recalculated. A deleted row is reported as `missing`, and so are deleted newest rows. Fifty calls at the same moment make one unbroken chain. Emails and phone numbers are masked before a record is stored. |

Features 7–13 are not built yet.
