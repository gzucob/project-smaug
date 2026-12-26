#!/bin/sh
set -eu

# Keep builds and platform-specific node_modules out of the host checkout.
mkdir -p /work
tar -C /source --exclude=node_modules --exclude=.next --exclude=.next-local \
    --exclude='*.tsbuildinfo' --exclude=dist -cf /tmp/smaug-node-sources.tar \
    frontend website scripts/quality
tar -C /work -xf /tmp/smaug-node-sources.tar
rm /tmp/smaug-node-sources.tar
for directory in frontend website scripts/quality; do
    cp -a "/opt/smaug/$directory/node_modules" "/work/$directory/node_modules"
done

status=0
(cd /work/frontend && npm run typecheck) || status=1
(cd /work/frontend && npm run build) || status=1
(cd /work/website && npm run build) || status=1
(cd /work && node scripts/quality/js_coverage.mjs) || status=1
exit "$status"
