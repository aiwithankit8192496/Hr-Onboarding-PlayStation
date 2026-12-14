#!/usr/bin/env bash
# Point one Lambda function at an image already in ECR, then wait until the update is Successful.
#
# Updates the function's CODE ONLY (update-function-code): never its configuration, environment,
# role or start command. Used both for a normal deploy and for the manual Rollback workflow - a
# rollback is just this same call with an older image URI.
#
# Usage: deploy_function.sh <function-name> <image-uri>
set -euo pipefail

FUNCTION_NAME="$1"
IMAGE_URI="$2"

echo "Updating $FUNCTION_NAME to $IMAGE_URI ..."
aws lambda update-function-code \
  --function-name "$FUNCTION_NAME" \
  --image-uri "$IMAGE_URI" \
  --no-cli-pager >/dev/null

echo "Waiting for the update to finish ..."
for _ in $(seq 1 30); do
  STATUS=$(aws lambda get-function --function-name "$FUNCTION_NAME" \
    --query 'Configuration.LastUpdateStatus' --output text)

  case "$STATUS" in
    Successful)
      echo "$FUNCTION_NAME: update Successful."
      exit 0
      ;;
    Failed)
      echo "::error::$FUNCTION_NAME: the update itself reports Failed."
      exit 1
      ;;
    *)
      sleep 5
      ;;
  esac
done

echo "::error::$FUNCTION_NAME: still $STATUS after 150s - treating this as a failure."
exit 1
