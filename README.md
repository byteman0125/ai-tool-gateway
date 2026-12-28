# Agent Tool Gateway

A gateway that sits between AI agents and the tools they call. The design is in [docs/DESIGN.md](docs/DESIGN.md) and the API in [docs/API.md](docs/API.md).

**Built and proven: features 1 to 6, 50 points.** Features 7 to 13 are not built. The list with the test for each feature is at the end of the design note.

## How to run

Docker Desktop must be running.

```bash
docker compose up --build
```

This starts the gateway on `http://localhost:8000`, the stub tools on `http://localhost:9000`, and Postgres. To run it in the background and return only when it is ready, add `-d --wait`.

```bash
curl http://localhost:8000/health
```

Settings come from environment variables. To change one, copy `.env.example` to `.env` and edit it.

**Demo.** With the gateway running, this walks through all six features in about a minute, including killing the gateway in the middle of a call:

```bash
bash demo.sh
```

It needs bash, curl and docker. On Windows, use the bash that comes with Git. In PowerShell, plain `bash` starts WSL instead, so give the full path:

```powershell
& "C:\Program Files\Git\bin\bash.exe" demo.sh
```

## How to test

```bash
docker compose run --rm --build tests
```

126 tests, about one minute.

- The tests start their own gateway and stub tools as separate processes, and use a throwaway Postgres (`db-test`). They never touch the data of the running gateway.
- The stub tools are started by the same command as the gateway for normal use, and by the tests themselves for testing.
- The crash tests kill a real gateway process in the middle of a call.

## Decisions and trade-offs

- **All state in Postgres, no Redis.** Rate limits, calls, leases and the audit chain survive a restart and work across several gateway processes. The cost is a database round trip for each step.
- **Sliding-window rate limit.** One SQL statement checks and records a call under a row lock, so it never admits more than 10 in any 60 seconds. A fixed window could admit 20 around a reset. The cost is no smoothing: 10 calls at once can mean 60 seconds of 429s.
- **One rule for timeouts and crashes.** When the gateway can't know whether a tool did the work, it sends the call again only if the tool is registered as `safe_to_resend`, with the same call ID. Otherwise the call ends as `outcome_unknown`. This departs from "retry timeouts" in the brief for tools that can't recognise a repeat; I put "must not run twice" first.
- **Leases, not a start-up sweep.** A running call belongs to one process until its lease expires, so a second gateway never takes over a live call. The cost is that a call cut off by a crash waits about 8 seconds before it is recovered.
- **Admission is one transaction.** The idempotency key and the rate-limit place are claimed together or not at all, so a refused request uses neither.
- **Audit record and final state in one transaction.** They can't disagree after a crash. Every call therefore waits briefly for the one lock on the audit chain.
- **Masking before hashing.** Emails and phone numbers are masked before an audit record is stored, because masking later would break the chain. The tool's result is not stored in the audit log, because masking can't find names.
- **Plain SQL through asyncpg, no ORM.** The statements that matter for correctness are in the code as written.

## What I cut, and why

- **Features 7 to 13** (concurrency cap and circuit breaker, safety filters, background calls and webhooks, human approval, tool credentials, audit log at scale, performance target). I prioritized the first six, which the brief ranks first, and built each with proof rather than starting a seventh I couldn't stand behind.
- **Output masking.** Personal data is masked in the audit log only. A tool's response still reaches the agent unmasked; that belongs to the safety filters.
- **Three of the five stub tools.** `echo`, `slow` and `flaky` exist. The personal-data, hostile and destructive tools belong to features that are not built.
- **Real authentication.** Agents are identified by a header, and the admin endpoints are open.
- **A metrics endpoint.** Latency per tool is in the JSON log.
- **A partial start on feature 12.** `GET /audit` pages by record number, and `/audit/verify` already reports deleted newest records. Filters and fast verification are not built, so I claim no points for it.

## Performance numbers

Not measured — I ran no load test, so I report no numbers rather than ones I can't stand behind, and I make no claim about the 200 calls per second target.

What I expect to slow down first, untested: every call appends to one audit chain, so every call waits for the same lock while Postgres writes to disk.

## What I'd do before production

- **Authenticate agents and admins.** Today anyone can claim any agent ID or change permissions.
- **Keep a copy of the newest audit hash outside the database.** Someone who can rewrite the whole chain and the head row is not caught today.
- **Delete stored inputs after a set time.** `calls` keeps the raw input so a call can be sent again after a crash.
- **Build the concurrency cap and circuit breaker,** so a slow or broken tool can't tie up the gateway.
- **Build the safety filters,** including masking of tool output and blocking of internal URLs.
- **Run a load test** and batch audit writes if the chain lock is the bottleneck.
- **Limit audit records for refused calls.** Each refusal writes a record, so a flood of bad requests is also a flood of writes.
- **Run the container checks I skipped:** the image runs as a non-root user, but it has not been scanned.
