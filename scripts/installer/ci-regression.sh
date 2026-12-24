#!/usr/bin/env bash
# CI loads the frontend image and syncs the locked Python environment first.
# Both images still pass through the local registry for digest-based installs.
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
measure "Backend push" docker push 127.0.0.1:5501/smaug-backend:ci
measure "Frontend push" docker push 127.0.0.1:5501/smaug-frontend:ci
backend=$(docker image inspect 127.0.0.1:5501/smaug-backend:ci --format '{{index .RepoDigests 0}}')
frontend=$(docker image inspect 127.0.0.1:5501/smaug-frontend:ci --format '{{index .RepoDigests 0}}')
version="$(date -u +%Y.%m.%d)-${GITHUB_SHA:0:12}"
case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64|arm64) arch=arm64 ;;
  *) echo "Unsupported regression runner" >&2; exit 1 ;;
esac
build=(uv run --no-sync python scripts/installer/build_release.py --test-fixture
       --commit "$GITHUB_SHA" --version "$version" --backend "$backend" --frontend "$frontend")
measure "Linux runtime" "${build[@]}" --test-runtime --runtime-only --system linux --arch "$arch"
if [[ "${SMAUG_TEST_PACKAGES:-true}" == true ]]; then
  measure "Linux packages" "${build[@]}" --native-only --system linux --arch "$arch"
  # Only the amd64 runner hands off desktop fixtures. These launchers have
  # no embedded runtime and exercise both architectures on their native OS.
  if [[ "$arch" == amd64 ]]; then
    for system in windows darwin; do
      for target in amd64 arm64; do
        measure "$system $target" "${build[@]}" --native-only --system "$system" --arch "$target"
      done
    done
  fi
fi
measure "Installation regression" uv run --no-sync python scripts/installer/installation_regression.py --bundles dist/installers
