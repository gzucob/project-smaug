"""Select CI jobs from the candidate diff and enforce their results."""

import json
import os
import subprocess
import sys

JOBS = frozenset(
    {
        "quality",
        "node-quality",
        "frontend",
        "website",
        "generated-docs",
        "workflows",
        "installer",
    }
)
# Include the owners of response fields and serialized values, even when the
# route's Pydantic model maps those values to plain strings or numbers.
CONTRACT_FILES = frozenset(
    {
        "src/smaug/entrypoints/api.py",
        "src/smaug/analysis/domain/dividends.py",
        "src/smaug/analysis/domain/entities.py",
        "src/smaug/analysis/domain/financials.py",
        "src/smaug/analysis/domain/formulas.py",
        "src/smaug/analysis/domain/governance.py",
        "src/smaug/analysis/domain/indicators.py",
        "src/smaug/analysis/domain/outcomes.py",
        "src/smaug/analysis/domain/price_history.py",
        "src/smaug/analysis/domain/price_refresh.py",
        "src/smaug/analysis/domain/shareholding.py",
        "src/smaug/analysis/domain/summary.py",
        "src/smaug/analysis/infrastructure/formula_catalog.json",
        "src/smaug/analysis/infrastructure/formulas.py",
        "src/smaug/portfolio/domain/entities.py",
        "src/smaug/portfolio/domain/share_classes.py",
        "src/smaug/portfolio/domain/taxonomy.py",
        "frontend/src/lib/api.ts",
        "frontend/src/lib/api-result.ts",
        "frontend/src/lib/data-revision-api.ts",
        "frontend/src/lib/favorites-api.ts",
        "frontend/src/lib/indicator-docs.ts",
        "frontend/src/lib/types.ts",
        "frontend/tests/installed-browser.mjs",
    }
)
GUIDE_FILES = frozenset(
    {
        "docs/installation.md",
        "docs/mcp.md",
        "scripts/render_setup_guide.py",
        "src/smaug/shared/mcp_setup.py",
        "src/smaug/shared/setup_guide.md",
    }
)


def select(paths: list[str], *, full: bool, promotion: bool) -> dict[str, str]:
    """Return job conditions, the installation matrix, and browser coverage."""
    required: set[str] = set()
    compose = full
    browser = full
    if full:
        # The full pytest suite already checks the generated setup guides.
        required.update(JOBS - {"generated-docs"})
    if promotion:
        required.add("workflows")
    for path in paths:
        if path in GUIDE_FILES:
            required.add("generated-docs")
        if path.lower().endswith((".md", ".rst", ".adoc")):
            continue

        if path in {".github/workflows/ci.yml", "scripts/quality/ci_selection.py"}:
            required.update(JOBS)
            compose = browser = True
        elif path.startswith(".github/workflows/"):
            required.add("workflows")
            if path in {
                ".github/workflows/release-candidate.yml",
                ".github/workflows/release.yml",
                ".github/workflows/prepared-snapshot.yml",
            }:
                required.add("quality")
            if path == ".github/workflows/release.yml":
                required.add("website")
        elif path == "scripts/quality/promotion_intent.jq":
            required.update(("quality", "workflows"))

        if path in CONTRACT_FILES or path.startswith("frontend/src/app/api/"):
            required.update(("quality", "frontend"))
            browser = True
        if path.startswith(
            ("src/", "tests/", "alembic/", "scripts/compose-release/")
        ) or path in {
            ".importlinter",
            ".python-version",
            "alembic.ini",
            "pyproject.toml",
            "uv.lock",
            "scripts/ingest_reps.sh",
            "scripts/profile_analysis.py",
            "scripts/quality/compose.yaml",
            "scripts/quality/node.Dockerfile",
            "scripts/quality/node.Dockerfile.dockerignore",
            "scripts/quality/node_gate.sh",
            "scripts/quality/pre_push.py",
            "scripts/quality/python_coverage.py",
            "scripts/quality/python_gate.py",
            "scripts/quality/restore_release.sh",
            "scripts/quality/select_promotion.sh",
        }:
            required.add("quality")
        if path.startswith("frontend/"):
            required.add("frontend")
        if path.startswith("website/"):
            required.add("website")
        if path in {
            "scripts/quality/node.Dockerfile",
            "scripts/quality/node.Dockerfile.dockerignore",
            "scripts/quality/node_gate.sh",
            "scripts/quality/node_gate.test.mjs",
            "scripts/quality/pre_push.py",
            "scripts/quality/js_coverage.mjs",
            "scripts/quality/js_coverage.test.mjs",
            "scripts/quality/package.json",
            "scripts/quality/package-lock.json",
            "frontend/package.json",
            "frontend/package-lock.json",
            "website/package.json",
            "website/package-lock.json",
        }:
            required.add("node-quality")

        if path in {
            "scripts/compose-release/images.json",
            "scripts/compose-release/compose.yaml",
        }:
            compose = True
        if path.startswith(("scripts/installer/", "scripts/snapshot/")):
            required.add("quality")
        if path == "scripts/quality/stage_release.sh":
            required.update(("quality", "website"))
        elif path == "scripts/distribution_snapshot.py":
            required.add("quality")
        elif path in {
            "scripts/installer/ci-regression.sh",
            "scripts/installer/installation_regression.py",
            "scripts/installer/source_fixture.py",
            "frontend/Dockerfile",
            "frontend/.dockerignore",
        }:
            compose = True
        if path in {
            "Dockerfile",
            ".dockerignore",
            "LICENSE",
            "scripts/code_digest.py",
        }:
            required.add("quality")
            compose = True
        if path in {"docker-compose.yml", ".env.example"}:
            required.update(("quality", "frontend"))

    if "quality" in required:
        # test_mcp_setup checks the generated sections against the source guide.
        required.discard("generated-docs")
    if compose or browser:
        required.add("installer")
    workflow_tests = []
    if "quality" not in required:
        if ".github/workflows/promotion.yml" in paths:
            workflow_tests.append(
                "tests/test_release_promotion.py::"
                "test_main_promotion_requires_the_selected_checks"
            )
        if ".github/workflows/test-installers.yml" in paths:
            workflow_tests.append(
                "tests/test_installer_verifiers.py::"
                "test_manual_dispatch_builds_one_compose_package"
            )
    runners = ["ubuntu-22.04"]
    if full:
        runners.append("ubuntu-22.04-arm")
    return {
        **{job: str(job in required).lower() for job in sorted(JOBS)},
        "required": json.dumps(sorted(required)),
        "workflow-tests": " ".join(workflow_tests),
        "installer-runners": json.dumps(runners),
        "browser": str(browser).lower(),
    }


def verify(required: list[str], results: dict[str, str]) -> list[str]:
    """Require success for selected jobs and a skip for every other job."""
    if results.get("changes") != "success":
        return ["Change detection failed"]
    if set(required) - JOBS or set(results) != JOBS | {"changes"}:
        return ["Job results do not match the CI selection"]
    errors = []
    for job in sorted(JOBS):
        expected = "success" if job in required else "skipped"
        if results[job] != expected:
            errors.append(f"{job}: expected {expected}, got {results[job]}")
    return errors


def _changed_paths(base: str, head: str) -> list[str]:
    raw = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"]
    )
    return [os.fsdecode(path) for path in raw.split(b"\0") if path]


def main() -> int:
    """Write workflow outputs or validate the completed jobs."""
    if sys.argv[1:] == ["select"]:
        full = os.environ.get("FULL") == "true"
        paths = (
            []
            if full
            else _changed_paths(os.environ["BASE_SHA"], os.environ["GITHUB_SHA"])
        )
        selection = select(paths, full=full, promotion=os.environ["BASE_REF"] == "main")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as outputs:
            for key, value in selection.items():
                print(f"{key}={value}", file=outputs)
        return 0
    if sys.argv[1:] == ["verify"]:
        results = {
            job: detail["result"]
            for job, detail in json.loads(os.environ["NEEDS"]).items()
        }
        required = (
            json.loads(os.environ["REQUIRED"])
            if results.get("changes") == "success"
            else []
        )
        errors = verify(required, results)
        for error in errors:
            print(error, file=sys.stderr)
        return int(bool(errors))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
