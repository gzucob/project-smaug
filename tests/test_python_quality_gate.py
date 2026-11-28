"""A failed suite or coverage check fails closed and cleans its resources."""

import subprocess
import sys
from pathlib import Path

import pytest
from coverage import Coverage, CoverageData
from scripts.quality import pre_commit, python_coverage, python_gate


@pytest.mark.parametrize("failure", [0, 1])
def test_quality_gate_always_cleans_its_disposable_databases(
    failure: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def run(
        command: list[str], *, cwd: Path, check: bool
    ) -> subprocess.CompletedProcess[str]:
        assert cwd == python_gate.ROOT
        calls.append(command)
        if "run" in command:
            assert check
            assert command[-2] == "-ec"
            assert command[-1].index("pytest") < command[-1].index("python_coverage")
            if failure:
                raise subprocess.CalledProcessError(failure, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["python_gate", "--coverage"])

    assert python_gate.main() == failure
    assert len(calls) == 3
    assert calls[-1][-3:] == ["down", "--volumes", "--remove-orphans"]
    assert calls[0][3].startswith("smaug-quality-")
    assert calls[0][:6] == calls[-1][:6]


@pytest.mark.parametrize(
    ("failed_script", "go_passed", "expected"),
    [
        ("", True, 0),
        ("scripts/quality/python_gate.py", True, 1),
        ("scripts/quality/js_coverage.mjs", True, 1),
        ("", False, 1),
    ],
)
def test_commit_requires_success_from_every_suite(
    failed_script: str,
    go_passed: bool,
    expected: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[list[str]] = []

    def run(
        command: list[str], *, cwd: Path, check: bool
    ) -> subprocess.CompletedProcess[str]:
        assert not check
        assert cwd.is_dir()
        observed.append(command)
        return subprocess.CompletedProcess(command, int(failed_script in command))

    monkeypatch.setattr(pre_commit.shutil, "which", lambda _: "npm")
    monkeypatch.setattr(pre_commit, "staged_sources", lambda: True)
    monkeypatch.setattr(pre_commit, "check_go", lambda: go_passed)
    monkeypatch.setattr(subprocess, "run", run)

    assert pre_commit.main() == expected
    assert ["node", "scripts/quality/js_coverage.mjs"] in observed
    assert ["go", "vet", "./..."] in observed


@pytest.mark.parametrize(
    ("unstaged", "untracked", "expected"),
    [(0, b"", True), (1, b"", False), (0, b"scripts/new.py\n", False)],
)
def test_gate_only_measures_staged_sources(
    unstaged: int, untracked: bytes, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    def compare(
        command: list[str], *, cwd: Path, check: bool
    ) -> subprocess.CompletedProcess[str]:
        assert cwd == pre_commit.ROOT
        assert not check
        assert command[:2] == ["git", "diff"]
        assert "tests" in command
        return subprocess.CompletedProcess(command, unstaged)

    def inventory(command: list[str], *, cwd: Path) -> bytes:
        assert cwd == pre_commit.ROOT
        assert command[:3] == ["git", "ls-files", "--others"]
        assert "scripts" in command
        return untracked

    monkeypatch.setattr(subprocess, "run", compare)
    monkeypatch.setattr(subprocess, "check_output", inventory)
    assert pre_commit.staged_sources() is expected


@pytest.mark.parametrize(("test_status", "coverage_status"), [(0, 0), (0, 1), (1, 0)])
def test_go_gate_checks_tests_before_coverage(
    test_status: int, coverage_status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(
        command: list[str], *, cwd: Path, check: bool, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert cwd == pre_commit.INSTALLER
        assert not check
        if command[1] == "test":
            assert "-coverpkg=./..." in command
            return subprocess.CompletedProcess(command, test_status)
        assert test_status == 0
        assert command[:3] == ["go", "run", "./cmd/linecoverage"]
        assert kwargs["input"] == "example/main.go\t/path/main.go\n"
        return subprocess.CompletedProcess(command, coverage_status)

    def inventory(command: list[str], *, cwd: Path, text: bool) -> str:
        assert test_status == 0
        assert cwd == pre_commit.INSTALLER
        assert text
        assert command[:2] == ["go", "list"]
        return "example/main.go\t/path/main.go\n"

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_output", inventory)
    assert pre_commit.check_go() is (test_status == coverage_status == 0)


def test_gate_reports_missing_npm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pre_commit.shutil, "which", lambda _: None)
    assert pre_commit.main() == 1


def test_python_coverage_reports_partial_and_unloaded_sources_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    threshold = source / "threshold.py"
    rounded = source / "rounds_to_ninety.py"
    unused = source / "unloaded.py"
    for path, line_count in ((threshold, 10), (rounded, 1001), (unused, 1)):
        path.write_text("value = 1\n" * line_count, encoding="utf-8")
    (source / "empty.py").write_text("# only a comment\n", encoding="utf-8")
    data_path = str(tmp_path / ".coverage")
    data = CoverageData(basename=data_path)
    data.add_lines(
        {str(threshold): set(range(1, 10)), str(rounded): set(range(1, 901))}
    )
    data.write()
    monkeypatch.setattr(python_coverage, "ROOT", tmp_path)
    monkeypatch.setattr(python_coverage, "SOURCE_DIRECTORIES", ("src",))
    monkeypatch.setattr(
        python_coverage, "Coverage", lambda: Coverage(data_file=data_path)
    )

    assert python_coverage.main() == 0
    assert capsys.readouterr().out.splitlines() == [
        "src/rounds_to_ninety.py: 900/1001 executable lines (89.91%)",
        "src/threshold.py: 9/10 executable lines (90.00%)",
        "src/unloaded.py: 0/1 executable lines (0.00%)",
    ]
