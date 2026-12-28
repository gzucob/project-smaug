#!/usr/bin/env bash
# Certify one commit of the mounted repository, never its uncommitted files.
set -euo pipefail

commit=$1
shift
git clone --quiet --no-checkout /repository /checkout
cd /checkout
git checkout --quiet --detach "$commit"
uv sync --frozen --no-dev --quiet
exec .venv/bin/python scripts/distribution_snapshot.py certify "$@"
