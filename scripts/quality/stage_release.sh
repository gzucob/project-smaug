#!/usr/bin/env bash
# Stage the validated candidate and keep exact Pages bundles for activation and rollback.
set -euo pipefail

repo="repos/$GITHUB_REPOSITORY"
stage=$(mktemp -d "$RUNNER_TEMP/smaug-publication.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
latest=$(gh api "$repo/releases/latest")
previous=$(jq -er '.tag_name' <<< "$latest")
previous_sha=$(jq -er '.target_commitish | select(test("^[a-f0-9]{40}$"))' <<< "$latest")
site_url=$(gh api "$repo/pages" --jq '.html_url')
[[ "$site_url" == https://* ]]
echo "previous=$previous" >> "$GITHUB_OUTPUT"
echo "site_url=$site_url" >> "$GITHUB_OUTPUT"

if [[ "$previous" == "$VERSION" && "$previous_sha" == "$GITHUB_SHA" ]]; then
  curl -fsSL --retry 3 "${site_url%/}/release.json" |
    jq -e --arg version "$VERSION" '.version == $version' >/dev/null
  echo 'published=true' >> "$GITHUB_OUTPUT"
  exit 0
fi
git merge-base --is-ancestor "$previous_sha" "$GITHUB_SHA"
[[ "$previous_sha" != "$GITHUB_SHA" ]]

if jq -e 'any(.assets[]; .name == "smaug-pages.tar.gz")' <<< "$latest" >/dev/null; then
  checksum=$(jq -er '.assets[] | select(.name == "smaug-pages.tar.gz") |
    .digest | select(test("^sha256:[a-f0-9]{64}$"))' <<< "$latest")
  gh release download "$previous" --pattern smaug-pages.tar.gz --dir "$stage"
  printf '%s  %s\n' "${checksum#sha256:}" "$stage/smaug-pages.tar.gz" | sha256sum --check
  mkdir -p "$RUNNER_TEMP/smaug-pages-previous"
  tar -xzf "$stage/smaug-pages.tar.gz" -C "$RUNNER_TEMP/smaug-pages-previous"
else
  # Bootstrap the rollback bundle from the deployed Pages revision and its published data.
  page_version=$(curl -fsSL --retry 3 "${site_url%/}/release.json" | jq -er .version)
  [[ "$page_version" == "$previous" ]]
  deployed=''
  while IFS=$'\t' read -r id sha; do
    if gh api "$repo/deployments/$id/statuses" |
      jq -e '.[0].state == "success"' >/dev/null; then
      deployed="$sha"
      break
    fi
  done < <(gh api "$repo/deployments?environment=github-pages&per_page=30" |
    jq -r '.[] | [.id, .sha] | @tsv')
  [[ "$deployed" =~ ^[a-f0-9]{40}$ ]]
  git merge-base --is-ancestor "$deployed" "$GITHUB_SHA"
  git archive "$deployed" website | tar -x -C "$stage"
  (
    cd "$stage/website"
    npm ci
    npm run prepare:release
    jq -e --arg version "$previous" '.version == $version' public/release.json >/dev/null
    npm run build
    mv dist "$RUNNER_TEMP/smaug-pages-previous"
  )
fi
jq -e --arg version "$previous" '.version == $version' \
  "$RUNNER_TEMP/smaug-pages-previous/release.json" >/dev/null

release_record() {
  gh api --paginate "$repo/releases?per_page=100" |
    jq -sc --arg version "$VERSION" 'add | map(select(.tag_name == $version)) | first // empty'
}

existing=$(release_record)
if [[ -n "$existing" ]]; then
  jq -e --arg sha "$GITHUB_SHA" '.draft == true and .target_commitish == $sha' \
    <<< "$existing" >/dev/null
else
  tested=$(jq -er .head "$CANDIDATE")
  cat > "$stage/release-notes.md" <<EOF
Smaug for Docker Compose on Windows, macOS and Linux. Validated candidate $tested.

Download smaug-compose-$VERSION.zip and extract it. Start Docker and run the install script for your operating system. Keep the folder for future updates. The ZIP includes PostgreSQL data. MongoDB is retrieved separately in the background.
EOF
  gh release create "$VERSION" --draft --target "$GITHUB_SHA" \
    --title "Smaug $VERSION" --notes-file "$stage/release-notes.md"
fi
draft_id=$(release_record | jq -er 'select(.draft == true) | .id')

upload_verified() (
  cd "$1"
  shopt -s nullglob
  local checksums=(*.sha256) assets=()
  (( ${#checksums[@]} > 0 ))
  for checksum in "${checksums[@]}"; do
    binary=${checksum%.sha256}
    [[ "$binary" =~ ^smaug-[a-zA-Z0-9.-]+$ && -s "$binary" ]]
    IFS= read -r entry < "$checksum"
    [[ "${entry:0:64}" =~ ^[a-f0-9]{64}$ && "${entry:64}" == "  $binary" ]]
    sha256sum --strict --check -- "$checksum"
    assets+=("$binary" "$checksum")
  done
  gh release upload "$VERSION" "${assets[@]}" --clobber
)

runtime="$stage/compose"
gh run download "$CANDIDATE_RUN" --name installer-compose --dir "$runtime"
zip="$runtime/smaug-compose-$VERSION.zip"
package="smaug-compose-$VERSION/app"
[[ -s "$zip.sha256" && -s "$runtime/smaug-runtime.json.sha256" ]]
unzip -p "$zip" "$package/release-manifest.json" > "$stage/manifest.json"
jq -e --slurpfile record "$CANDIDATE" '
  .version == $record[0].version and .commit == $record[0].head
  and .images.backend == $record[0].backend and .images.frontend == $record[0].frontend
  and .snapshot != null' "$stage/manifest.json" >/dev/null
jq -e --slurpfile manifest "$stage/manifest.json" \
  '(.manifest | fromjson) == $manifest[0]' "$runtime/smaug-runtime.json" >/dev/null
unzip -p "$zip" "$package/compose.yaml" > "$stage/compose.yaml"
jq -ej .compose "$runtime/smaug-runtime.json" | cmp - "$stage/compose.yaml"
# Installed copies download the MongoDB archive from the snapshot's own release.
unzip -p "$zip" "$package/mongo-seed.json" > "$stage/seed.json"
snapshot=$(jq -er .snapshot "$CANDIDATE")
gh api "$repo/releases/tags/$snapshot" | jq -e --slurpfile seed "$stage/seed.json" '
  .draft == false and .tag_name == $seed[0].release and any(.assets[];
    .name == "smaug-mongo.archive.xz" and .size == $seed[0].payload.size_bytes
    and .digest == "sha256:" + $seed[0].payload.sha256)' >/dev/null
upload_verified "$runtime"

(
  cd website
  npm ci
  SMAUG_RELEASE_TAG="$VERSION" SMAUG_RELEASE_DRAFT_ID="$draft_id" npm run prepare:release
  npm run build
  mv dist "$RUNNER_TEMP/smaug-pages-current"
)
tar -czf "$stage/smaug-pages.tar.gz" -C "$RUNNER_TEMP/smaug-pages-current" .
gh release upload "$VERSION" "$stage/smaug-pages.tar.gz" --clobber
echo 'published=false' >> "$GITHUB_OUTPUT"
