"""CI selection preserves module boundaries and the release battery."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from scripts.quality import ci_selection
from scripts.quality.ci_selection import JOBS, select, verify

COMPOSE_JOBS = {"installer"}
CONTRACT_JOBS = {"quality", "frontend", "installer"}


@pytest.mark.parametrize(
    ("paths", "jobs", "browser"),
    [
        (["README.md", ".github/AGENTS.md", "docs/guia técnico.md"], set(), False),
        (["docs/installation.md"], {"generated-docs"}, False),
        (["docs/mcp.md"], {"generated-docs"}, False),
        (
            ["src/smaug/shared/setup_guide.md"],
            {"generated-docs"},
            False,
        ),
        (["src/smaug/ingestion/domain/repositories.py"], {"quality"}, False),
        (["src/smaug/analysis/domain/calculator.py"], {"quality"}, False),
        (["src/smaug/analysis/infrastructure/sql_repository.py"], {"quality"}, False),
        (["pyproject.toml", "uv.lock"], {"quality"}, False),
        (["scripts/quality/pre_push.py"], {"quality", "node-quality"}, False),
        (["scripts/quality/node.Dockerfile"], {"quality", "node-quality"}, False),
        (
            ["scripts/quality/node.Dockerfile.dockerignore"],
            {"quality", "node-quality"},
            False,
        ),
        (["scripts/quality/node_gate.sh"], {"quality", "node-quality"}, False),
        (["scripts/quality/node_gate.test.mjs"], {"node-quality"}, False),
        (["scripts/quality/js_coverage.mjs"], {"node-quality"}, False),
        (["scripts/quality/package.json"], {"node-quality"}, False),
        (["scripts/quality/package-lock.json"], {"node-quality"}, False),
        (["frontend/package.json"], {"frontend", "node-quality"}, False),
        (["website/package-lock.json"], {"website", "node-quality"}, False),
        (["frontend/src/components/TickerCard.tsx"], {"frontend"}, False),
        (["website/src/App.tsx"], {"website"}, False),
        (["scripts/installer/build_software.py"], {"quality"}, False),
        (
            ["scripts/compose-release/images.json"],
            {"quality"} | COMPOSE_JOBS,
            False,
        ),
        (
            ["scripts/compose-release/run.ps1"],
            {"quality"},
            False,
        ),
        (["scripts/installer/build_compose_release.py"], {"quality"}, False),
        (["scripts/distribution_snapshot.py"], {"quality"}, False),
        (["scripts/snapshot/certify.sh"], {"quality"}, False),
        (["scripts/installer/stage_snapshot.py"], {"quality"}, False),
        (["scripts/quality/stage_release.sh"], {"quality", "website"}, False),
        (["docs/mcp.md", "tests/test_mcp_setup.py"], {"quality"}, False),
        ([".github/workflows/prepared-snapshot.yml"], {"quality", "workflows"}, False),
        (["src/smaug/entrypoints/api.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/dividends.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/entities.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/financials.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/formulas.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/governance.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/indicators.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/outcomes.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/price_history.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/price_refresh.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/shareholding.py"], CONTRACT_JOBS, True),
        (["src/smaug/analysis/domain/summary.py"], CONTRACT_JOBS, True),
        (
            ["src/smaug/analysis/infrastructure/formula_catalog.json"],
            CONTRACT_JOBS,
            True,
        ),
        (["src/smaug/analysis/infrastructure/formulas.py"], CONTRACT_JOBS, True),
        (["src/smaug/portfolio/domain/entities.py"], CONTRACT_JOBS, True),
        (["src/smaug/portfolio/domain/share_classes.py"], CONTRACT_JOBS, True),
        (["src/smaug/portfolio/domain/taxonomy.py"], CONTRACT_JOBS, True),
        (["frontend/src/lib/types.ts"], CONTRACT_JOBS, True),
        (["frontend/src/app/api/portfolio/[ticker]/route.ts"], CONTRACT_JOBS, True),
        (["frontend/Dockerfile"], {"frontend"} | COMPOSE_JOBS, False),
        (["Dockerfile"], {"quality"} | COMPOSE_JOBS, False),
        (["scripts/code_digest.py"], {"quality"} | COMPOSE_JOBS, False),
        (["scripts/compose-release/run.sh"], {"quality"}, False),
        (["scripts/compose-release/compose.yaml"], {"quality"} | COMPOSE_JOBS, False),
        (
            ["scripts/installer/installation_regression.py"],
            {"quality"} | COMPOSE_JOBS,
            False,
        ),
        (["docker-compose.yml"], {"quality", "frontend"}, False),
        ([".github/workflows/promotion.yml"], {"workflows"}, False),
        ([".github/workflows/test-installers.yml"], {"workflows"}, False),
        (
            [".github/workflows/release-candidate.yml"],
            {"quality", "workflows"},
            False,
        ),
        (["scripts/quality/promotion_intent.jq"], {"quality", "workflows"}, False),
        (
            [".github/workflows/release.yml"],
            {"workflows", "website", "quality"},
            False,
        ),
        ([".github/workflows/ci.yml"], JOBS - {"generated-docs"}, True),
        (
            ["src/smaug/shared/db.py", "frontend/src/lib/format.ts", "README.md"],
            {"quality", "frontend"},
            False,
        ),
    ],
)
def test_selected_jobs_for_develop_changes(
    paths: list[str], jobs: set[str], browser: bool
) -> None:
    selection = select(paths, full=False, promotion=False)

    assert json.loads(selection["required"]) == sorted(jobs)
    assert {job for job in JOBS if selection[job] == "true"} == jobs
    assert (selection["browser"] == "true") is browser
    expected_runners = ["ubuntu-22.04"]
    assert json.loads(selection["installer-runners"]) == expected_runners


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["promotion.yml"], ["promotion"]),
        (["test-installers.yml"], ["manual"]),
        (["test-installers.yml", "promotion.yml"], ["promotion", "manual"]),
        (["release-candidate.yml", "test-installers.yml"], []),
        (["release-candidate.yml", "promotion.yml"], []),
        (["ci.yml", "test-installers.yml", "promotion.yml"], []),
    ],
)
def test_workflow_job_runs_only_contracts_not_covered_elsewhere(
    paths: list[str], expected: list[str]
) -> None:
    selection = select(
        [f".github/workflows/{name}" for name in paths], full=False, promotion=False
    )
    tests = {
        "promotion": (
            "tests/test_release_promotion.py::"
            "test_main_promotion_requires_the_selected_checks"
        ),
        "manual": (
            "tests/test_installer_verifiers.py::"
            "test_manual_dispatch_builds_one_compose_package"
        ),
    }
    assert selection["workflow-tests"].split() == [tests[key] for key in expected]
    if set(paths) <= {"promotion.yml", "test-installers.yml"}:
        assert json.loads(selection["required"]) == ["workflows"]
        assert selection["browser"] == "false"


def test_workflow_contracts_are_wired_into_the_required_lint_job() -> None:
    path = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
    jobs = yaml.safe_load(path.read_text())["jobs"]
    assert jobs["changes"]["outputs"]["workflow-tests"] == (
        "${{ steps.detect.outputs.workflow-tests }}"
    )
    steps = jobs["workflows"]["steps"]
    check = next(step for step in steps if "CONTRACT_TESTS" in step.get("env", {}))
    assert (
        check["env"]["CONTRACT_TESTS"] == "${{ needs.changes.outputs.workflow-tests }}"
    )
    assert "pytest" in check["run"]
    assert "jq --version" in check["run"]
    assert "workflows" in jobs["regressions"]["needs"]


def test_node_gate_is_run_and_required_when_selected() -> None:
    path = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
    jobs = yaml.safe_load(path.read_text())["jobs"]
    assert jobs["changes"]["outputs"]["node-quality"] == (
        "${{ steps.detect.outputs.node-quality }}"
    )
    gate = jobs["node-quality"]
    assert gate["if"] == "needs.changes.outputs.node-quality == 'true'"
    assert any("node_gate.sh" in step.get("run", "") for step in gate["steps"])
    assert "node-quality" in jobs["regressions"]["needs"]


def test_release_requires_all_jobs_even_for_documentation() -> None:
    selection = select(["README.md"], full=True, promotion=True)

    assert json.loads(selection["required"]) == sorted(JOBS - {"generated-docs"})
    assert selection["browser"] == "true"
    assert json.loads(selection["installer-runners"]) == [
        "ubuntu-22.04",
        "ubuntu-22.04-arm",
    ]


def test_no_release_promotion_still_validates_workflows() -> None:
    selection = select(["README.md"], full=False, promotion=True)

    assert json.loads(selection["required"]) == ["workflows"]


@pytest.mark.parametrize(
    ("job", "actual"),
    [
        ("frontend", "failure"),
        ("frontend", "skipped"),
        ("frontend", "cancelled"),
        ("quality", "success"),
    ],
)
def test_aggregate_rejects_incorrect_job_results(job: str, actual: str) -> None:
    required = ["frontend"]
    results = dict.fromkeys(JOBS, "skipped")
    results.update(changes="success", frontend="success")
    assert verify(required, results) == []

    results[job] = actual

    assert len(verify(required, results)) == 1


def test_aggregate_rejects_a_failed_classifier() -> None:
    results = dict.fromkeys(JOBS, "skipped")
    results["changes"] = "failure"

    assert verify([], results) == ["Change detection failed"]


def test_classifier_cli_writes_outputs_from_git_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def diff(command: list[str]) -> bytes:
        assert command == [
            "git",
            "diff",
            "--name-only",
            "--no-renames",
            "-z",
            "base",
            "head",
            "--",
        ]
        return "docs/guia técnico.md\0frontend/src/components/TickerCard.tsx\0".encode()

    output = tmp_path / "output"
    monkeypatch.setattr(subprocess, "check_output", diff)
    monkeypatch.setattr(sys, "argv", ["ci_selection.py", "select"])
    monkeypatch.setenv("FULL", "false")
    monkeypatch.setenv("BASE_SHA", "base")
    monkeypatch.setenv("GITHUB_SHA", "head")
    monkeypatch.setenv("BASE_REF", "develop")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    assert ci_selection.main() == 0
    fields = dict(line.split("=", 1) for line in output.read_text("utf-8").splitlines())
    assert json.loads(fields["required"]) == ["frontend"]
    assert fields["browser"] == "false"


def test_aggregate_cli_fails_when_a_required_check_is_skipped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    jobs = {job: {"result": "skipped"} for job in JOBS}
    jobs["changes"] = {"result": "success"}
    monkeypatch.setattr(sys, "argv", ["ci_selection.py", "verify"])
    monkeypatch.setenv("NEEDS", json.dumps(jobs))
    monkeypatch.setenv("REQUIRED", '["quality"]')

    assert ci_selection.main() == 1
    assert capsys.readouterr().err.strip() == "quality: expected success, got skipped"

    jobs["quality"] = {"result": "success"}
    monkeypatch.setenv("NEEDS", json.dumps(jobs))
    assert ci_selection.main() == 0

    monkeypatch.setattr(sys, "argv", ["ci_selection.py", "unknown"])
    assert ci_selection.main() == 2


def test_develop_runs_compose_in_parallel_without_desktop_runners() -> None:
    path = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
    jobs = yaml.safe_load(path.read_text())["jobs"]
    assert set(jobs) == JOBS | {"changes", "regressions"}
    assert set(jobs["regressions"]["needs"]) == JOBS | {"changes"}
    assert jobs["installer"]["needs"] == "changes"
    assert "macos-" not in path.read_text()
    assert "windows-" not in path.read_text()
    assert "setup-go" not in path.read_text()
