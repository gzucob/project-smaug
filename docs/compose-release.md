# Experimental Compose release package

The existing downloads remain available during validation. Installation requires
Docker Engine with Compose v2 or later. Docker Desktop with WSL2 is the Windows
reference. The installed machine does not need Git, Python, Go, Node, or Buildx.

## Build a candidate

Build the runtime image and release from identical sources (LF in CI). The
verifier hashes the runtime files byte for byte. Building requires Buildx for
registry inspection. Supply the full certified snapshot directory and the
published multi-platform backend and frontend image references, pinned by
index digest. The builder verifies both payloads against the certified manifest,
checks compatibility with the checkout, inspects all four image indexes for Linux
AMD64 and ARM64, and writes one ZIP, its SHA-256 sidecar and a small
`smaug-runtime.json` release asset. The asset contains the exact release
manifest and Compose file from the ZIP. Publish that asset alongside the ZIP
on the same GitHub release for updates to work. The builder does not publish it.

```sh
uv run --frozen python -m scripts.installer.build_compose_release \
  --snapshot /path/to/certified-snapshot --output /path/to/output \
  --version 2026.12.24-0123456789ab --commit 0123456789abcdef0123456789abcdef01234567 \
  --backend registry.example/backend@sha256:REPLACE_WITH_REAL_INDEX_DIGEST \
  --frontend registry.example/frontend@sha256:REPLACE_WITH_REAL_INDEX_DIGEST
```

Compatible approved snapshots retain their original producer digest and may be
reused across releases. See [export instructions](snapshot-export.md). The separate paired
Mongo archive must be published as `smaug-mongo.archive.xz` before automatic mirror
synchronization can finish. By default it is fetched from the candidate release.
Pass `--mongo-release VERSION` when that certified archive already exists under
another release. This builder does not publish it. Its certified size and hash are
included in the package seed.

## Install and update

Verify the ZIP's SHA-256 sidecar before extracting it. Start Docker, extract the ZIP,
then run the entrypoint for the operating system from a terminal in that directory.

```text
Windows:  install-windows.bat full     (or backend)
macOS:    ./install-macos.command full (or backend)
Linux:    ./install-linux.sh full      (or backend)
```

The first installation defaults to `full`. Backend starts MongoDB, PostgreSQL and
the API without pulling the frontend image. Once the API returns a populated
analysis summary, Full opens http://localhost:3000 and Backend prints the API
address at http://localhost:8000. For occupied ports, free the port or set
`API_PORT` and `WEB_PORT` in the launching shell before retrying. Reuse those
settings when resuming initial preparation. The completed installation records
the ports and refresh settings for subsequent software upgrades.

The temporary preparation task verifies the package and the database targets.
It commits the PostgreSQL restore, schema and coverage checks, initial checkpoints
and installation receipt in one transaction. It registers the paired MongoDB
snapshot before starting the API. Once the images are cached, the bundled SQL
data is usable offline. The background worker downloads the MongoDB archive,
checks its size and digest, restores it and synchronizes B3 and CVM data.
It retries failed initial synchronization with increasing delays up to five
minutes. A complete verified archive can be reused. A partial download restarts
from the beginning.

### Follow an update

In Full, expand the update summary on the home page. The installed revision
remains available while the first synchronization runs. Subsequent updates
show the last successful completion time. The download uses certified bytes
and calculation uses the selected ticker count. Stages without known totals
show their name only.

In either edition, run the following from the extracted ZIP directory:

```sh
docker compose --project-name smaug-compose -f compose.yaml run --rm --no-deps cli refresh-status --watch
```

Omit `--watch` for one reading or add `--json` for the same fields as
`GET /prices/refresh-status`. Closing the terminal with Ctrl+C or leaving
the page stops observation only. Reopen either to read the saved state.
After a failure, check the indicated service and the next scheduled attempt
when available. An interrupted worker can resume on the next startup.

### Resume an interrupted installation

Start Docker and rerun the same `install-*` script from the original package.
The installation volume remembers the edition, so the argument can be omitted.
If another preparation is running, wait for it to finish. The installer checks
the saved identity against both databases. An interrupted SQL transaction rolls
back. A committed import is recognized even if the launcher stopped before
recording completion. Existing favorites and published results are preserved.

Keep the ZIP and the project's volumes. If ownership, edition or release checks
fail, check that the original package and volumes are available. Do not remove
volumes to bypass these checks. Earlier experimental packages without an
installation identity cannot be adopted automatically.

### Upgrade the software

Use Docker Desktop for routine start and stop. To explicitly change the software,
run `update-windows.bat`, `./update-macos.command` or `./update-linux.sh` from
the original extracted package. Keep its launcher files together if you move
the directory. Only installations created with the upgrade-capable Compose
package are supported. Native installations are outside this workflow.

The launcher reports the installed and target versions. It checks the latest
GitHub release, the asset digest, tag and commit ancestry, compatible database
majors, data contracts, Compose layout, backend code and Alembic revision.
It obtains pinned images for the installed edition before stopping the app.
A missing asset, unsupported change or failed download leaves the current
services available. Running an update at the current version checks readiness
without migrating. Software upgrades never import a new seed or dump.

The installation volume holds the active runtime and the recovery journal.
Before a schema change the launcher restores a local PostgreSQL backup to a
temporary database and verifies its revision. The candidate starts with automatic
refresh disabled for the first checks. Both the API and an MCP stdio client must
read persisted analyses. Full also requires a healthy frontend. After validation
with the saved settings the new runtime becomes active. The temporary backup is
removed after successful activation or recovery.

If interrupted, keep all volumes and rerun update. A pending operation first
restores the previous compatible schema and images without consulting GitHub.
After recovery, run update again to request a new attempt. If recovery fails,
retain the installation volume and its backup, correct the reported problem and
retry. Never run `down -v`. Do not start services manually during recovery.

After an upgrade use `-f .smaug/active.yaml` with `--project-name smaug-compose`
for Compose commands such as the refresh observer above. The original
`compose.yaml` remains the bootstrap for the scripts. To connect an MCP client
independently of the package path, use command `docker` with arguments
`exec -i smaug-compose-api-1 smaug-mcp`. Reconnect after service replacement.
The client uses the running API container's version in either edition.

## Windows baseline for #387

On 2026-12-24 the reference machine ran Windows 11 Pro build 26300 on a Ryzen
5 7600X, with a 1 Gbit/s Ethernet link, WSL 2 (3.0.5.0), Docker Desktop
(Engine 29.9.3, Compose 5.7.0), 12 logical CPUs and 15.18 GiB of Docker RAM.
The link speed describes the adapter. Internet throughput varied.

Both paths used the four cached Linux AMD64 images from
`2026.12.13-6f001f1e0863`, schema `0049` and snapshot
`06916648c76f26572b6da7d2724bee1e1082df3896939f0492c645910314235d`.
All four registry indexes included Linux AMD64 and ARM64. The package contained
40,704,827 bytes including the 40,683,242-byte PostgreSQL dump. The paired
1,884,401,072-byte MongoDB archive stayed separate.

The 25 GiB peak estimate allowed for the certified restore peak (about 9 GiB),
local and container archive copies, extraction, indexes and update workspace.
Before the first run, Windows had 197.6 GiB free and the Docker WSL disk had
907.7 GiB free. Each run used fresh volumes and finished cleanup before the
next restore. No shared image cache was cleared.

| Warm run | Extraction | First successful GET /analysis/PETR4 | All selected services healthy |
| --- | ---: | ---: | ---: |
| Native Full import | 0.43 s including verification | 18.11 s | 32.34 s |
| ZIP Backend | 0.034 s | 16.45 s | 20.21 s |
| ZIP Full | 0.032 s | 16.23 s | 30.59 s |

Windows Application Control blocked the downloaded executable (4551). A local
Go test used the native manager from `9300dfb` to stage the embedded payload
and run the initial import. Native timings include staging and exclude desktop
registration. ZIP timings start at the extracted Windows launcher. Both
editions ran from paths with spaces and accents. Backend started only the API
and databases. Full also served the PETR4 page. Same-schema updates passed.

The tested version had no accessible public release asset. Native automatic
synchronization failed without the archive. With the verified MongoDB archive
cached locally, the native repeat reached PETR4 in 17.13 s and completed in
20 min 42 s from import start, excluding 115.7 s of cache preparation. The
worker updated 396 tickers and left 29 unchanged, with a new data revision.
The ZIP tests initially disabled refresh to separate installation from cache
preparation. The first Full synchronization was interrupted after a 137.5 s
local copy and is excluded from the completion timings.

The completed Full run used fresh volumes and the same certified inputs.
Installation took 30.64 s. A temporary container copied the paired archive
from a read-only host mount to the source volume in 8.80 s. The Windows update
launcher re-enabled refresh. The first poll confirming completion came
20 min 31 s after launching the update, or 21 min 11 s after launching the
installation, including the local copy. The worker itself reported 20 min 14 s.
The API reported 396 updated, 29 unchanged and no issues. Its data revision
changed to the same revision as the native run, and PETR4 remained queryable.
These checks compare publication status and counts, not every indicator value.

These measurements exclude a cold image pull, network download of the
installer and paired archive, and a rebuild from CVM/B3 without snapshots.
They do not establish end-to-end release performance. Linux and macOS
launchers were exercised in a Linux shell with a simulated Docker CLI.
