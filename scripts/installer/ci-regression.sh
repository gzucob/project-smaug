#!/usr/bin/env bash
set -euo pipefail
# Keep timings visible even when the regression runs outside Actions.
measure() {
  local label=$1 start=$SECONDS
  shift
  "$@"
  local elapsed=$((SECONDS - start))
  printf '%s took %ss\n' "$label" "$elapsed"
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    printf -- '- %s took %ss\n' "$label" "$elapsed" >> "$GITHUB_STEP_SUMMARY"
  fi
}

export SMAUG_BACKEND_IMAGE=smaug-backend:ci
export SMAUG_FRONTEND_IMAGE=smaug-frontend:ci
measure "Backend build" docker build --build-arg "APPLICATION_COMMIT=$GITHUB_SHA" -t "$SMAUG_BACKEND_IMAGE" .
measure "Installation regression" python3 scripts/installer/installation_regression.py
