#!/usr/bin/env bash
# CI-only registry and images for the packaged installation regression.
set -euo pipefail
registry="smaug-installer-ci-registry-$RANDOM-$RANDOM"
if docker container inspect "$registry" >/dev/null 2>&1; then
  echo "Refusing to replace an existing container: $registry" >&2
  exit 1
fi
trap 'docker rm -f "$registry" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$registry" -p 127.0.0.1:5501:5000 registry:2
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

measure "Backend build" docker build --build-arg "APPLICATION_COMMIT=$GITHUB_SHA" -t 127.0.0.1:5501/smaug-backend:ci .
measure "Frontend build" docker build -t 127.0.0.1:5501/smaug-frontend:ci frontend
measure "Backend push" docker push 127.0.0.1:5501/smaug-backend:ci
measure "Frontend push" docker push 127.0.0.1:5501/smaug-frontend:ci
backend=$(docker image inspect 127.0.0.1:5501/smaug-backend:ci --format '{{index .RepoDigests 0}}')
frontend=$(docker image inspect 127.0.0.1:5501/smaug-frontend:ci --format '{{index .RepoDigests 0}}')
version="$(date -u +%Y.%m.%d)-${GITHUB_SHA:0:12}"
measure "Packaging" uv run python scripts/installer/build_release.py --test-fixture --commit "$GITHUB_SHA" --version "$version" --backend "$backend" --frontend "$frontend"
measure "Installation regression" uv run python scripts/installer/installation_regression.py --bundles dist/installers
