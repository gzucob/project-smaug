# project-smaug

Personal stock portfolio analysis tool. Phase 1: faithful ingestion of
fundamental data (CVM/B3) into MongoDB (raw mirror, no calculation). Phase 2:
analysis — fundamental + market indicators derived and persisted in
PostgreSQL, served by a read API. Both phases are already implemented (see
`src/smaug/analysis/` and the PR history).

## Stack
- Python 3.13 · uv · mypy strict · ruff · pytest
- Phase 1 (ingestion, raw mirror): MongoDB (Docker) + Beanie. Trigger is CLI
  (`smaug.ingest`, `smaug.report`), not the API.
- Phase 2 (analysis, derived data): PostgreSQL + SQLAlchemy + Alembic
  (migrations in `alembic/versions/`). The calculation trigger is CLI
  (`smaug.analyze`); FastAPI (`smaug.entrypoints.api`) serves already-persisted
  results. It also stores favorite tickers and, with `AUTO_PRICE_REFRESH`,
  schedules the CLI update worker; it never calculates in a request.
- Price source for Phase 2 — B3's own published series
  (`COTAHIST_A{year}.ZIP`, free and unauthenticated). B3 publishes the
  price **as traded** while the share counts are restated onto the current base;
  the two must sit on the same base or every company that ever split
  is mispriced (BBAS3 by 2×), so the reader is wrapped in
  `RestatedPriceProvider`, which divides each **session** by the actions that
  postdate it. **The ratio and the date come from different places.**
  The ratio is always anchored on a filed share count: CVM declares it with the
  counts on both sides (`CAPITAL_EVENT`) but stops after the 2023 FRE, and the
  inference off two filed counts is the fallback. The date comes from B3 — the
  event feed where it exists (`CAPITAL_EVENT_B3`), and otherwise from
  COTAHIST itself, which numbers each paper's rights state (`DISMES`) and marks
  the ex session in `ESPECI`. The tape is the complete one: over 60
  companies it names all 47 actions B3's feed lists, plus 43 the feed omits.
  **B3 is the only price source and CVM the only filing source** — the vendor
  chain (Yahoo/brapi) and its last credential were deleted:
  every source is public and unauthenticated. There is no fallback, by design:
  an absent price reads as a null with a named cause instead of as somebody
  else's number on another basis. Because B3 files each year under the code that
  traded then, **a year is read under every code the security has traded as**:
  the FCA names the codes one registrant filed for a share class, and
  two of them join only where the price crosses the seam between them — which is
  what keeps a merger's extinguished side (ALLL3, BRML3, LAME4) out of the
  survivor's series — **or where the restatement has dated the action that seam
  carries** (B3 restarts a renamed code's rights state, so the seam is
  the only witness to an action executed on it). A code retired before the FCA
  began naming codes (2018) is recovered from the tape instead — one code stops,
  the next starts at the same price — and confirmed against the names CVM filed
  from 2010 on; neither witness is trusted alone. A year the named
  codes cannot cover is a null with a cause, never a partial average.
  **Three price bases
  exist and must never be
  mixed**: as traded · adjusted for splits/groupings/bonuses (what indicators
  use) · adjusted for dividends (total return only).
- The cap is derived, not fetched: it sums the company's listed share classes,
  each at its own price (`Σ class_price × class_shares`), counting only the
  shares actually **outstanding** — issued less treasury.

Always restate the stack before proposing architecture or dependencies.

## Data Storage Boundary

- MongoDB is the auxiliary store for raw source data. Keep CVM and B3 records
  and their ingestion provenance there for validation, updates, and analysis.
- PostgreSQL is the source of truth for consolidated data. Persist selected,
  normalized, and derived results there, with their source provenance.
- Product reads of consolidated data, including FastAPI responses used by the
  frontend and MCP, read from PostgreSQL. Build and update those results through
  the existing CLI workflows.

## Source of Truth
- The code is the source of truth for implemented behavior.
- Tests state the invariants the implementation must preserve.
- GitHub issues — what is left. A follow-up lives here, never in prose.
- Pull requests and Git history preserve why implemented behavior changed.
- The `AGENTS.md` hierarchy contains only durable engineering rules.
- Do not make assumptions. Base every response on concrete evidence. Be
  prepared to provide proof of your claims if asked.

### Design rule for indicator changes

- Existing implementation and migration history describe behavior at their
  revision; they do not by themselves define future product policy.
- CVM and B3 provide the underlying public data. Disclosures under accounting
  standards such as CPC 41 can contribute evidence and inputs where relevant.
- Keep one public name and one selected result per indicator. Resolve applicable
  evidence in a deterministic calculation and preserve that resolution path as
  internal provenance.
- Present the indicator result without asking the user to choose its source or
  calculation basis.
- Return a named null when available evidence cannot resolve the calculation.
  Keep `not_applicable` and mathematical impossibility distinct from missing or
  unresolved evidence.

External aggregator platforms are not sources of truth. They may inform a
disposable investigation, but their published values are never fixtures,
acceptance criteria, automated gates, or authorities for selecting an accounting
or market-data basis. Correctness gates reconcile CVM/B3 inputs, declared formulas,
and domain invariants.

What is true about the *data* right now is never a document — it comes from a
command (`smaug doctor`) and from the tests.

## Agent Instructions Index

`AGENTS.md` is the vendor-neutral source of truth. Instructions are layered by
directory. When a task starts at the repository root, read the applicable
nested file before changing that scope.

| File | Covers |
|---|---|
| `AGENTS.md` | Project context, source-of-truth model, global boundaries |
| `.github/AGENTS.md` | Branching, issues, quality gate, commits, push, PR |
| `src/smaug/AGENTS.md` | Backend architecture, entities, ports, typing and Ruff |
| `tests/AGENTS.md` | Test layout, naming convention and battery selection |
| `frontend/AGENTS.md` | Next.js stack, Smaug design system, data boundary and workflow |
| `alembic/AGENTS.md` | PostgreSQL migration boundaries |
| `scripts/AGENTS.md` | Repository scripts and generated artifacts |

## Architecture (DDD Lite)
Isolated contexts under `src/smaug/`: `ingestion`, `analysis`, `portfolio`,
`shared`, `entrypoints`. Layers: domain → application → infrastructure →
entrypoints. Cross-context communication only via events (in-process EventBus).
Details in `src/smaug/AGENTS.md`.

## Working Tree Safety

- Preserve unrelated user changes; never overwrite or revert them as part of
  another task.
- Before Git or GitHub operations, read `.github/AGENTS.md`.
- Before editing a scoped area, read its nearest `AGENTS.md` in full.
- If a sandbox cannot write to the default uv cache, set a temporary cache for
  the command, for example
  `UV_CACHE_DIR=/tmp/project-smaug-uv-cache uv run pytest`.

## Test Artifacts and Disk Use

- Keep the inputs required for the next run and concise evidence of completed
  checks. Delete generated installers, extracted payloads, rejected dumps,
  duplicate builds, and disposable test volumes when their run ends or is
  abandoned. Preserve developer data, user installations, and certified inputs.
- Before running a real-data installation or benchmark, estimate peak disk use
  and check free space on the filesystem that hosts the data. On WSL, check
  the Windows drive that contains the virtual disk as well as the Linux guest.
  Run full restores sequentially unless concurrency is what the test measures.
- Use a dedicated project and scratch directory for each disposable run. Arrange
  cleanup on success, failure, and interruption. After an abrupt termination,
  reconcile only the recorded test resources before starting another run.
- Keep diagnostic logs bounded. Keep database archives and other binary streams
  out of logs, including Docker's stdout logging.

## What NOT to Do
- Don't push directly to `develop` or `main`. Squash work PRs into `develop`;
  promote `develop` to `main` through a release PR with a merge commit.
- Don't add a credentialed source. Every source today is public and
  unauthenticated, so nothing in `.env` is a secret — keep it that way; the
  repo is public.
- Don't write business logic in entrypoints (CLI/API) — they call use cases.
- Don't put calculation/indicator logic in the `ingestion` context — that's
  `analysis`'s job (ingestion stays a raw mirror, with no interpretation).
- Don't turn the API (`entrypoints/api.py`) into a write surface —
  calculation and its persistence remain exclusive to the CLI. The favorite
  toggle is the only write route.
- Code, commits, and PRs in English.
