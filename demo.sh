#!/usr/bin/env bash
# A walk through what the gateway does. Run it from this folder after "docker compose up --build -d --wait":
#
#     bash demo.sh
#
# It needs bash, curl and docker. On Windows, use Git's bash. From PowerShell:
#
#     & "C:\Program Files\Git\bin\bash.exe" demo.sh
set -u
export MSYS_NO_PATHCONV=1

G=http://localhost:8000
S=http://localhost:9000
RUN=$(date +%s)
AGENT="demo-agent-$RUN"
BURST_AGENT="demo-burst-$RUN"
JSON='Content-Type: application/json'
SCHEMA='{"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]}'

step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }
say() { printf '   %s\n' "$1"; }
show() { printf '   %s\n' "$(cut -c1-300)"; }
call() { # call <tool> <agent> <json body> [extra curl options]
  local tool=$1 agent=$2 body=$3
  shift 3
  curl -s -w '\n   HTTP %{http_code}\n' -X POST "$G/tools/$tool/calls" -H "X-Agent-Id: $agent" -H "$JSON" -d "$body" "$@" | show
}
executions() { curl -s "$S/stats" | sed "s/.*\"$1\":{[^}]*\"executions\":\([0-9]*\).*/\1/"; }

step "1. The gateway is up"
curl -s -w '   HTTP %{http_code}\n' "$G/health" | show

step "2. Register three stub tools and give one agent permission"
for tool in echo flaky slow; do
  safe=true
  curl -s -o /dev/null -w "   register $tool: HTTP %{http_code}\n" -X PUT "$G/tools/$tool" -H "$JSON" \
    -d "{\"url\": \"http://stubs:9000/$tool\", \"input_schema\": $SCHEMA, \"risk_level\": \"read\", \"safe_to_resend\": $safe, \"timeout_ms\": 3000}"
done
curl -s -X PUT "$G/agents/$AGENT/permissions" -H "$JSON" -d '{"tools": ["echo", "flaky", "slow"]}' | show
curl -s -o /dev/null -X PUT "$G/agents/$BURST_AGENT/permissions" -H "$JSON" -d '{"tools": ["echo"]}'
curl -s -o /dev/null -X POST "$S/reset"

step "3. A normal call goes through"
call echo "$AGENT" '{"input": {"message": "hello"}}'

step "4. Calls that are refused before any tool runs"
say "A tool that is not registered:"
call no-such-tool "$AGENT" '{"input": {}}'
say "An agent without permission:"
call echo stranger '{"input": {"message": "hello"}}'
say "Input that does not match the tool's schema:"
call echo "$AGENT" '{"input": {"message": 42}}'
say "The echo tool has still run $(executions echo) time."

step "5. Idempotency: the same key twice runs the tool once"
for attempt in first second; do
  say "$attempt request with Idempotency-Key order-$RUN:"
  curl -s -D - -X POST "$G/tools/echo/calls" -H "X-Agent-Id: $AGENT" -H "Idempotency-Key: order-$RUN" -H "$JSON" \
    -d '{"input": {"message": "pay once"}}' | grep -i -E '^\{|x-idempotent-replay' | cut -c1-300 | sed 's/^/   /'
done
say "The echo tool has run $(executions echo) times in total: once for step 3 and once for this key."

step "6. Retries: the flaky tool fails twice, then works"
curl -s -o /dev/null -X POST "$S/config/flaky" -H "$JSON" -d '{"failure_rate": 0, "fail_next": 2, "failure_kind": "error"}'
call flaky "$AGENT" '{"input": {"message": "third time lucky"}}'
say "Look at \"attempts\" above. The tool did its work $(executions flaky) time."

step "7. Rate limit: 50 calls at the same moment, 10 allowed per minute"
seq 50 | xargs -P 50 -I{} curl -s -o /dev/null -w '%{http_code}\n' -X POST "$G/tools/echo/calls" \
  -H "X-Agent-Id: $BURST_AGENT" -H "$JSON" -d '{"input": {"message": "burst"}}' | sort | uniq -c | sed 's/^ *\([0-9]*\) \(.*\)/   \1 calls answered HTTP \2/'

step "8. Crash safety: the gateway is killed in the middle of a call"
curl -s -o /dev/null -X POST "$S/config/slow" -H "$JSON" -d '{"min_seconds": 4, "max_seconds": 4, "work_first": true}'
say "Starting a call to the slow tool, which does its work and then takes 4 s to answer..."
curl -s -o /dev/null -X POST "$G/tools/slow/calls" -H "X-Agent-Id: $AGENT" -H "Idempotency-Key: crash-$RUN" -H "$JSON" \
  -d '{"input": {"message": "survive a crash"}}' &
sleep 1
say "The tool has done its work $(executions slow) time. Killing the gateway now."
docker compose kill gateway >/dev/null 2>&1
wait
docker compose up -d --wait gateway >/dev/null 2>&1
say "Gateway restarted. Sending the same request again with the same key; it waits for the call to be recovered..."
call slow "$AGENT" '{"input": {"message": "survive a crash"}}' -H "Idempotency-Key: crash-$RUN"
say "The call finished after the restart (see \"attempts\" above), and the tool did its work $(executions slow) time."

step "9. Audit log: an edit made straight in Postgres is found"
say "Before:"
curl -s "$G/audit/verify" | show
SEQ=$(docker compose exec -T db psql -U gateway -d gateway -tAc "select max(seq) from audit_log")
docker compose exec -T db psql -U gateway -d gateway -qc "update audit_log set record = replace(record, 'survive a crash', 'something else') where seq = $SEQ"
say "After changing the input stored in record $SEQ with SQL:"
curl -s "$G/audit/verify" | show
docker compose exec -T db psql -U gateway -d gateway -qc "update audit_log set record = replace(record, 'something else', 'survive a crash') where seq = $SEQ"
say "After putting the original text back:"
curl -s "$G/audit/verify" | show

printf '\nDone. Features 1 to 6 are shown here. Features 7 to 13 are not built.\n'
