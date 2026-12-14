#!/usr/bin/env bash
# Refuse to proceed unless the ECR repository has image tag immutability ON. Unique sha-xxxxxxx tags
# already make an accidental overwrite unlikely, but only an IMMUTABLE repo makes ECR itself refuse a
# second push to the same tag (for example a re-run of the same commit's workflow) - this is what
# actually guarantees "never reuse or overwrite a tag", not the naming convention alone.
#
# Usage: check_tag_immutability.sh <repository-name>
set -euo pipefail

REPOSITORY_NAME="$1"

MUTABILITY=$(aws ecr describe-repositories --repository-names "$REPOSITORY_NAME" \
  --query 'repositories[0].imageTagMutability' --output text)

echo "ECR repository '$REPOSITORY_NAME' image tag mutability: $MUTABILITY"

if [ "$MUTABILITY" != "IMMUTABLE" ]; then
  echo "::error::'$REPOSITORY_NAME' must have image tag immutability ON before this pipeline can safely guarantee a tag is never reused. Ask the admin to run: aws ecr put-image-tag-mutability --repository-name $REPOSITORY_NAME --image-tag-mutability IMMUTABLE"
  exit 1
fi
