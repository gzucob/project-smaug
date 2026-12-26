"""A failed suite or coverage check fails closed and cleans its resources."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
from coverage import Coverage, CoverageData
from scripts.quality import pre_push, python_coverage, python_gate


def test_node_runtime_versions_are_aligned() -> None:
    version = pre_push.NODE_IMAGE.removeprefix("smaug-quality-node:")
    for name in (
        "frontend/Dockerfile",
        "website/Dockerfile",
        "scripts/quality/node.Dockerfile",
    ):
        text = (pre_push.ROOT / name).read_text(encoding="utf-8")
        assert re.findall(r"(?m)^FROM node:([^\s]+)", text) == [
            f"{version}-bookworm-slim"
        ] * (2 if name == "frontend/Dockerfile" else 1)
    for name in (".github/workflows/ci.yml", ".github/workflows/release.yml"):
        text = (pre_push.ROOT / name).read_text(encoding="utf-8")
        versions = re.findall(r"node-version: ['\"]([^'\"]+)", text)
        assert versions
        assert set(versions) == {version}
    compose = (pre_push.ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert f"image: smaug-frontend:node-{version}" in compose
    assert f"image: smaug-website:node-{version}" in compose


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
    assert calls[-1] == [*calls[0][:6], "down"]
    services = Path(calls[0][5]).read_text(encoding="utf-8")
    for path in ("/data/db", "/data/configdb", "/var/lib/postgresql/data"):
        assert f"      - {path}\n" in services
    assert calls[0][3].startswith("smaug-quality-")
    assert calls[0][:6] == calls[-1][:6]


@pytest.mark.parametrize(
    ("failed_script", "expected"),
    [
        ("", 0),
        ("scripts/quality/python_gate.py", 1),
        ("run", 1),
        ("build", 1),
    ],
)
def test_push_requires_success_from_every_suite(
    failed_script: str,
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

    monkeypatch.setattr(pre_push.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(subprocess, "run", run)

    assert pre_push.main() == expected
    assert observed[0] == [
        sys.executable,
        "scripts/quality/python_gate.py",
        "--coverage",
    ]
    assert observed[1] == [
        "docker",
        "build",
        "--file",
        "scripts/quality/node.Dockerfile",
        "--tag",
        pre_push.NODE_IMAGE,
        ".",
    ]
    if failed_script == "build":
        assert len(observed) == 2
    else:
        assert observed[2] == [
            "docker",
            "run",
            "--rm",
            "--mount",
            f"type=bind,source={pre_push.ROOT},target=/source,readonly",
            pre_push.NODE_IMAGE,
            "sh",
            "/source/scripts/quality/node_gate.sh",
        ]


def test_gate_reports_missing_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pre_push.shutil, "which", lambda _: None)
    assert pre_push.main() == 1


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
