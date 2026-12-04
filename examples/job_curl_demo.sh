#!/usr/bin/env bash
# Background job API walkthrough. Start the service first:
#   docker compose up --build        (or)   python -m cc_cache
# The CI client can disconnect after 202 and poll for the result later.
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
JOB_ID="ci-run-$(date +%s)"

echo "--- submit background job $JOB_ID (expect 202)"
curl -fsS -X POST "$BASE/jobs" \
  -H 'Content-Type: application/json' \
  --data @examples/job_request.json | python3 -m json.tool

# Patch the example body's job_id to the unique one generated above.
BODY="$(python3 - "$JOB_ID" <<'PY'
import json, sys
body = json.load(open("examples/job_request.json"))
body["job_id"] = sys.argv[1]
print(json.dumps(body))
PY
)"

echo "--- submit again with the unique id"
echo "$BODY" | curl -fsS -X POST "$BASE/jobs" \
  -H 'Content-Type: application/json' --data @- | python3 -m json.tool

echo "--- poll until terminal"
STATE=""
for _ in $(seq 1 50); do
  VIEW="$(curl -fsS "$BASE/jobs/$JOB_ID")"
  NEW_STATE="$(echo "$VIEW" | python3 -c 'import json,sys;print(json.load(sys.stdin)["state"])')"
  if [ "$NEW_STATE" != "$STATE" ]; then echo "state: $NEW_STATE"; STATE="$NEW_STATE"; fi
  [ "$NEW_STATE" = "succeeded" ] || [ "$NEW_STATE" = "failed" ] && break
  sleep 0.3
done
echo "$VIEW" | python3 -m json.tool

if [ "$STATE" = "succeeded" ]; then
  KEY="$(echo "$VIEW" | python3 -c 'import json,sys;print(json.load(sys.stdin)["cache_key"])')"
  echo "--- download the published artifact"
  curl -fsS "$BASE/objects/$KEY/download" -o job_firmware_target.o
  file job_firmware_target.o 2>/dev/null || ls -l job_firmware_target.o
fi

echo "--- identical resubmission: same job, status=resubmitted"
echo "$BODY" | curl -fsS -X POST "$BASE/jobs" \
  -H 'Content-Type: application/json' --data @- | python3 -m json.tool

echo "--- changed content under the same id: expect HTTP 409"
echo "$BODY" | python3 -c '
import json, sys
body = json.load(sys.stdin)
body["common_headers"][0]["content"] = "#define PLATFORM_BASE_CLK 42\n"
print(json.dumps(body))
' | curl -sS -o /tmp/cc_conflict.json -w "http_status=%{http_code}\n" -X POST "$BASE/jobs" \
  -H 'Content-Type: application/json' --data @-
python3 -m json.tool /tmp/cc_conflict.json

echo "--- list all jobs"
curl -fsS "$BASE/jobs" | python3 -m json.tool
