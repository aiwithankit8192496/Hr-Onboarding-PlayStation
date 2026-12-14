#!/usr/bin/env bash
# Prove a function starts and answers its /health route - by invoking it directly (lambda:InvokeFunction),
# never through a Function URL or any public address, so this never creates a new public entry point and
# never touches CloudFront's office-IP or night-time rules (a different layer, untouched by this call).
#
# /health is exempt from the HR portal's origin-secret check (HrOriginGuard), so this plain GET event
# is all that's needed - the same path the Lambda Web Adapter itself uses to decide the function is ready.
#
# Usage: smoke_test.sh <function-name>
set -euo pipefail

FUNCTION_NAME="$1"
EVENT_FILE="$(dirname "$0")/health-check-event.json"
RESPONSE_FILE="$(mktemp)"

aws lambda invoke \
  --function-name "$FUNCTION_NAME" \
  --payload "file://$EVENT_FILE" \
  --cli-binary-format raw-in-base64-out \
  "$RESPONSE_FILE" >/dev/null

STATUS_CODE=$(python3 -c "import json; print(json.load(open('$RESPONSE_FILE')).get('statusCode'))" 2>/dev/null || echo "unreadable")

echo "$FUNCTION_NAME /health -> statusCode=$STATUS_CODE"

if [ "$STATUS_CODE" != "200" ]; then
  echo "::error::$FUNCTION_NAME failed its smoke test (/health did not return 200). Response:"
  cat "$RESPONSE_FILE"
  exit 1
fi

echo "$FUNCTION_NAME: smoke test passed."
