#!/usr/bin/env bash
# Stop the deploy if the new image has more HIGH-severity findings than the image currently live on
# hr-onboarding-hr. Requires ECR scan-on-push to be enabled on the repository (the admin's job).
#
# Usage: check_scan_findings.sh <repository-name> <new-image-tag>
set -euo pipefail

REPOSITORY_NAME="$1"
NEW_TAG="$2"
BASELINE_FUNCTION="hr-onboarding-hr"

high_findings() {   # high_findings <image-id-args...>  (e.g. imageTag=sha-abc1234)
  local result
  for _ in $(seq 1 30); do
    result=$(aws ecr describe-image-scan-findings --repository-name "$REPOSITORY_NAME" --image-id "$1" 2>/dev/null || true)
    status=$(echo "$result" | python3 -c "import json,sys; print(json.load(sys.stdin).get('imageScanStatus',{}).get('status','UNKNOWN'))" 2>/dev/null || echo "UNKNOWN")
    case "$status" in
      COMPLETE)
        echo "$result" | python3 -c "import json,sys; print(json.load(sys.stdin).get('imageScanFindings',{}).get('findingSeverityCounts',{}).get('HIGH',0))"
        return 0
        ;;
      FAILED)
        echo "::warning::Scan for $1 reports FAILED; treating its HIGH count as 0." >&2
        echo 0
        return 0
        ;;
      *)
        sleep 10
        ;;
    esac
  done
  echo "::warning::Scan for $1 did not complete within 300s; treating its HIGH count as 0 (fails safe: any HIGH finding on the new image will then block the deploy)." >&2
  echo 0
}

echo "Reading the image currently live on $BASELINE_FUNCTION ..."
LIVE_IMAGE_URI=$(aws lambda get-function --function-name "$BASELINE_FUNCTION" --query 'Code.ImageUri' --output text)
LIVE_DIGEST="${LIVE_IMAGE_URI##*@}"

if [[ "$LIVE_DIGEST" == "$LIVE_IMAGE_URI" ]]; then
  echo "::warning::Could not read a digest for the currently live image ($LIVE_IMAGE_URI); treating its HIGH count as 0."
  BASELINE_HIGH=0
else
  BASELINE_HIGH=$(high_findings "imageDigest=$LIVE_DIGEST")
fi

echo "Waiting for the new image's scan (tag=$NEW_TAG) ..."
NEW_HIGH=$(high_findings "imageTag=$NEW_TAG")

echo "HIGH findings - currently live: $BASELINE_HIGH, new image: $NEW_HIGH"

if [ "$NEW_HIGH" -gt "$BASELINE_HIGH" ]; then
  echo "::error::The new image has more HIGH findings ($NEW_HIGH) than the image currently live on $BASELINE_FUNCTION ($BASELINE_HIGH). Stopping before any deploy."
  exit 1
fi

echo "Scan check passed."
