# AI log

Where the AI got something wrong or took an approach I rejected, how I caught it, and
what I changed. The brief asks for this; it is also how I keep ownership of code the AI
wrote. I own whether the code is correct, not the AI.

I add an entry, and a commit, as I catch each thing — so this file grows through the
build rather than being written at the end.

**How I caught things, in order of how much I trust each:**

1. **A failing test** — the strongest signal. The entry names the test.
2. **A small simulation or local check** — a throwaway script, no gateway or database, run
   to settle a number before committing to it.
3. **Reading the source or the docs** — Postgres, HTTPX, FastAPI behaviour the AI asserted
   but got wrong, checked against the primary source.
4. **Review** — I read the diff and the approach did not match the spec or would not hold
   under load, a crash or hostile input.

## Summary

| # | Area | What the AI did | How I caught it | Trust |
|---|---|---|---|---|
| 1 | Rate limit | Reached for a fixed-window counter | Simulation: lets 20 through around a reset | Simulation |
| 2 | Rate limit | `SELECT … FOR UPDATE` then count | Review: no row to lock for a new pair, so the first burst races | Review |
| 3 | Rate limit | Used `now()` in the limiter SQL | Read Postgres docs: `now()` is fixed at txn start | Docs |
| 4 | Crash safety | Proposed a separate `call_attempts` table | Review: recovery only needs a count + in-flight flag | Review |
| 5 | Audit chain | Masked personal data after hashing | Review: changes the bytes, so verification fails | Review |

---

## 1. Fixed-window rate limiter lets double the limit through

**Area:** Feature 2, rate limit · **Caught by:** simulation

The first limiter the AI offered was a per-minute counter that resets on the minute. It is
the obvious choice and it is wrong for an *exact* limit: 10 calls in the last second of one
minute and 10 in the first second of the next is 20 in a 60-second window.

I settled it with a small simulation rather than an argument: a burst crossing the reset
boundary admitted up to 20. A token bucket admitted ~19. Only a **sliding-window log** —
the last 10 admitted timestamps per agent-tool pair — never exceeded 10.

**Changed:** switched to the timestamp-log design. At a limit of 10 the "log" is ten
timestamps, so the usual memory objection to it does not apply.

**Proven by:** `tests/test_policy.py` — 50 simultaneous calls give exactly 10 success / 40 × 429,
including the boundary case.

## 2. `FOR UPDATE` races on the first-ever call

**Area:** Feature 2, rate limit · **Caught by:** review

The AI's concurrency fix was "lock the row, then count." `SELECT … FOR UPDATE` only locks
rows that already exist. For a brand-new agent-tool pair there is no row to lock, so the
first simultaneous burst all sees nothing and all proceeds — the exact race the lock was
meant to stop.

**Changed:** do the check and the record as a single `INSERT … ON CONFLICT DO UPDATE`
(upsert) whose `WHERE` admits or refuses. The insert-or-update is atomic even with no prior
row, and a request that waited for the lock re-evaluates its condition against the newest row.

**Proven by:** `tests/test_policy.py` — the 50-at-once test runs against a *brand-new* pair,
and a deliberately naive count-then-insert limiter is included as a control that fails the
same test.

## 3. `now()` records a waiting call at the wrong time

**Area:** Feature 2, rate limit · **Caught by:** reading the Postgres docs

The AI's limiter statement used `now()` for the admission timestamp. Postgres fixes `now()`
at the *start of the transaction*, not the moment the row is written. A request that waited
3 seconds for the row lock would be stamped 3 seconds early, and could then wrongly admit an
11th call.

**Changed:** use `clock_timestamp()`, which is the real wall-clock time at the moment it runs.

**Proven by:** `tests/test_policy.py` — hold the row lock for ~3 s while a call waits; the
stored time is *after* the lock was released.

## 4. A `call_attempts` table that nothing needed

**Area:** Feature 5, crash safety · **Caught by:** review

The AI modelled every retry attempt as its own row in a `call_attempts` table. Reviewing
what crash recovery actually reads, it only needs two things: how many attempts have been
made, and whether the last one is still in flight. A whole table and its joins bought nothing.

**Changed:** dropped the table; two columns on `calls` hold the count and the in-flight flag.
Less to keep consistent after a crash.

**Note:** this is a scope/design call, not a bug the AI shipped — recorded here because the
live session will ask why the schema looks the way it does.

## 5. Masking after hashing breaks the audit chain

**Area:** Feature 6, audit chain · **Caught by:** review

The AI's first pass hashed the audit record and then masked personal data in the stored copy.
That changes the bytes between what was hashed and what is stored, so `/audit/verify` would
report every masked row as tampered.

**Changed:** mask first, then hash the exact text that is stored. The hash covers the masked
bytes, so verification matches. (Related: the raw, unmasked input stays in `calls` because a
crash re-send needs it; only the masked copy goes in the audit log.)

**Proven by:** `tests/test_audit.py` — emails and phone numbers are masked, and a 50-call
chain still verifies clean.

---

## Template for new entries (features 7–13 as I build them)

```
## N. One-line title of what went wrong

**Area:** Feature X, <area> · **Caught by:** test | simulation | docs | review

What the AI produced or proposed, in two or three sentences.

How I caught it — name the test, the script, the doc, or what I saw in review.

**Changed:** what I did instead, and the trade-off if there is one.

**Proven by:** the test that now covers it (or "not yet proven" if it isn't).
```
