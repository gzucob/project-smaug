"""Release commands bind the runtime and the embedded native payload by digest."""

import argparse
import json
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from scripts.installer import build_release, package_desktop

COMMIT = "a" * 40
VERSION = "2026.11.28-aaaaaaaaaaaa"
BACKEND = "backend@sha256:" + "b" * 64
FRONTEND = "frontend@sha256:" + "c" * 64


def test_release_build_preserves_contract_and_platform_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    metadata = {
        "data_revision": "certified-revision",
        "compatibility": {
            "code_sha256": "checkout",
            "calculation_contract": "calculation-v1",
            "source_parser": "source-v1",
            "mongo_major": 8,
            "postgres_major": 17,
        },
        "validation": {
            "database_images": {
                "mongo": "sha256:" + "m" * 64,
                "postgres": "sha256:" + "a" * 64,
            },
        },
    }
    manifest = snapshot / "manifest.json"
    manifest.write_text(json.dumps(metadata), encoding="utf-8")
    (snapshot / "mongo.archive.xz").write_bytes(b"compressed Mongo fixture")
    (snapshot / "postgres.dump").write_bytes(b"PostgreSQL fixture")
    output = tmp_path / "runtime"
    output.mkdir()
    builds: list[tuple[str, str, str]] = []
    checked: list[str] = []

    def run(
        cmd: list[str], *, cwd: Path, check: bool, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        assert check
        if cmd[0] == "go":
            assert env is not None
            assert cwd == build_release.ROOT / "installer"
            destination = Path(cmd[cmd.index("-o") + 1])
            assert not destination.exists()
            flags = next(arg for arg in cmd if arg.startswith("-ldflags="))
            builds.append((env["GOOS"], env["GOARCH"], flags))
            destination.write_bytes(b"fixture executable")
        elif cmd[2] == "verify-manifest":
            assert cmd[3:5] == [str(snapshot), "--manifest-sha256"]
            checked.append("manifest")
        else:
            assert cmd[-2:] == ["verify", str(snapshot)]
            checked.append(str(snapshot))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError, match="Missing certified database image digest"):
        build_release.snapshot_contract(snapshot)
    metadata["validation"]["database_images"]["mongo"] = "sha256:" + "b" * 64
    manifest.write_text(json.dumps(metadata), encoding="utf-8")
    contract = build_release.snapshot_contract(snapshot)
    assert checked == [str(snapshot), str(snapshot)]
    assert contract["manifest_sha256"] == build_release.sha256(manifest)
    assert contract["mongo_image"] == "mongo@sha256:" + "b" * 64

    args = argparse.Namespace(
        version=VERSION,
        commit=COMMIT,
        backend=BACKEND,
        frontend=FRONTEND,
        test_runtime=False,
    )
    build_release.build_runtime(args, output, contract)
    assert {(system, arch) for system, arch, _ in builds} == set(build_release.TARGETS)
    assert sum("-H=windowsgui" in flags for _, _, flags in builds) == 2
    for edition in build_release.EDITIONS:
        stem = f"smaug-{edition}-{VERSION}"
        bundle = output / edition
        runtime = json.loads((bundle / "manifest.json").read_text("utf-8"))
        assert runtime["snapshot"] == contract
        assert runtime["files"]["compose.yaml"] == build_release.sha256(
            bundle / "compose.yaml"
        )
        assert "SETUP.md" not in runtime["files"]
        assert (bundle / "edition.txt").read_text("utf-8").strip() == edition
        with zipfile.ZipFile(output / f"{stem}.zip") as archive:
            assert "postgres.dump" not in archive.namelist()
            assert json.loads(archive.read("manifest.json")) == runtime
        with tarfile.open(output / f"{stem}.tar.gz") as tar:
            assert "mongo.archive.xz" not in tar.getnames()
            assert "SETUP.md" in tar.getnames()

    builds.clear()
    preview = tmp_path / "preview"
    preview.mkdir()
    preview_args = argparse.Namespace(**vars(args))
    preview_args.test_runtime = True
    preview_args.system = "windows"
    preview_args.arch = "amd64"
    build_release.build_runtime(preview_args, preview, contract)
    assert [(system, arch) for system, arch, _ in builds] == [("windows", "amd64")] * 2
    assert not list(preview.glob("smaug-*"))
    for edition in build_release.EDITIONS:
        files = json.loads((preview / edition / "manifest.json").read_text())["files"]
        assert {name for name in files if name.startswith("smaug")} == {
            "smaugctl-windows-amd64.exe",
            "smaug-desktop-windows-amd64.exe",
        }

    split = [
        "build_release.py",
        "--snapshot",
        str(snapshot),
        "--commit",
        COMMIT,
        "--version",
        VERSION,
        "--backend",
        BACKEND,
        "--frontend",
        FRONTEND,
        "--manifest-sha256",
        str(contract["manifest_sha256"]),
        "--output",
        str(tmp_path / "split"),
        "--runtime-only",
    ]
    monkeypatch.setattr(sys, "argv", split)
    build_release.build()
    assert checked == [str(snapshot), str(snapshot), "manifest"]
    monkeypatch.setattr(sys, "argv", [*split, "--manifest-sha256", "0" * 64])
    with pytest.raises(ValueError, match="differs from the certified snapshot"):
        build_release.build()

    def linux_package(*_args: object, **options: object) -> Path:
        assert options["prepared"] is True
        package = tmp_path / "test.deb"
        package.write_bytes(b"fixture package")
        return package

    def macos_package(*_args: object, payload: Path) -> Path:
        with zipfile.ZipFile(payload) as bundle:
            assert bundle.read("postgres.dump") == b"PostgreSQL fixture"
        assert payload.read_bytes().endswith(build_release.PREPARED_FOOTER)
        package = tmp_path / "test.dmg"
        package.write_bytes(b"fixture package")
        return package

    monkeypatch.setitem(sys.modules, "package_desktop", package_desktop)
    monkeypatch.setattr(package_desktop, "linux_package", linux_package)
    monkeypatch.setattr(package_desktop, "macos_package", macos_package)
    for system in ("linux", "darwin", "windows"):
        build_release.build_native(args, output, system, "arm64", snapshot, contract)
    assert not list(output.glob("*.prepared.zip"))
    assert not list(output.glob("*-macos-arm64"))
    for file in [
        output / "smaug-installer-arm64.exe",
        output / "smaug-installer-linux-arm64",
    ]:
        assert file.read_bytes().startswith(b"fixture executable")
        assert file.read_bytes().endswith(build_release.PREPARED_FOOTER)
        with zipfile.ZipFile(file) as bundle:
            dump = bundle.getinfo("postgres.dump")
            assert dump.compress_type == zipfile.ZIP_STORED
            assert bundle.read(dump) == b"PostgreSQL fixture"
            assert bundle.read("snapshot-manifest.json") == manifest.read_bytes()
    with pytest.raises(ValueError, match="Runtime bundle differs"):
        build_release.build_native(args, output, "windows", "arm64", None, None)
    monkeypatch.setattr(build_release, "NATIVE_LIMIT", 2)
    with pytest.raises(ValueError, match="exceeds the release asset limit"):
        build_release.check_native_size(output / "smaug-installer-arm64.exe")


def test_selective_build_reuses_output_without_inheriting_other_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = argparse.Namespace(
        version=VERSION,
        commit=COMMIT,
        backend=BACKEND,
        frontend=FRONTEND,
        test_runtime=False,
        system="windows",
        arch="amd64",
    )

    def compile_go(cmd: list[str], **_kwargs: object) -> None:
        assert cmd[:2] == ["go", "build"]
        destination = Path(cmd[cmd.index("-o") + 1])
        destination.write_bytes(b"preview" if args.test_runtime else b"original")

    monkeypatch.setattr(subprocess, "run", compile_go)
    build_release.build_runtime(args, tmp_path, None)
    assert (tmp_path / "full" / "smaugctl-linux-arm64").is_file()
    # A previous version kept compiler outputs in this shared directory.
    legacy = tmp_path / "binaries"
    legacy.mkdir(exist_ok=True)
    (legacy / "smaugctl-darwin-amd64").write_bytes(b"old")
    args.test_runtime = True
    build_release.build_runtime(args, tmp_path, None)
    expected = {"smaugctl-windows-amd64.exe", "smaug-desktop-windows-amd64.exe"}
    for edition in build_release.EDITIONS:
        bundle = tmp_path / edition
        manifest = json.loads((bundle / "manifest.json").read_text())
        assert {p.name for p in bundle.glob("smaug*")} == expected
        assert {
            name for name in manifest["files"] if name.startswith("smaug")
        } == expected
        for name in expected:
            assert (bundle / name).read_bytes() == b"preview"
        checksums = (bundle / "checksums.txt").read_text()
        assert "smaugctl-linux" not in checksums
        assert "smaugctl-darwin" not in checksums
    assert (legacy / "smaugctl-darwin-amd64").read_bytes() == b"old"
    unrelated = tmp_path / "full" / "notes.txt"
    unrelated.write_text("keep")
    with pytest.raises(ValueError, match="Unexpected files"):
        build_release.build_runtime(args, tmp_path, None)
    assert unrelated.read_text() == "keep"
    assert not list(tmp_path.glob(".runtime-*"))


def test_release_cli_selects_runtime_or_one_native_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = [
        "build_release.py",
        "--commit",
        COMMIT,
        "--version",
        VERSION,
        "--backend",
        BACKEND,
        "--frontend",
        FRONTEND,
        "--output",
        str(tmp_path),
        "--test-fixture",
    ]
    runtime: list[Path] = []
    native: list[tuple[str, str]] = []

    def build_runtime(
        _args: argparse.Namespace, output: Path, contract: object
    ) -> None:
        assert contract is None
        runtime.append(output)

    def build_native(
        _args: argparse.Namespace,
        output: Path,
        system: str,
        arch: str,
        snapshot: object,
        contract: object,
    ) -> None:
        assert output == tmp_path
        assert snapshot is None
        assert contract is None
        native.append((system, arch))

    monkeypatch.setattr(build_release, "build_runtime", build_runtime)
    monkeypatch.setattr(build_release, "build_native", build_native)
    monkeypatch.setattr(sys, "argv", [*argv, "--runtime-only"])
    build_release.build()
    assert runtime == [tmp_path]
    assert not native

    monkeypatch.setattr(
        sys, "argv", [*argv, "--native-only", "--system", "linux", "--arch", "arm64"]
    )
    build_release.build()
    assert native == [("linux", "arm64")]
    assert runtime == [tmp_path]

    for invalid in (
        [*argv, "--native-only"],
        [*argv, "--test-runtime"],
        [*argv, "--test-runtime", "--runtime-only", "--system", "linux"],
        [*argv, "--version", "latest"],
        [*argv, "--commit", "d" * 40],
        [*argv, "--frontend", "frontend:latest"],
        argv[:-1],
    ):
        monkeypatch.setattr(sys, "argv", invalid)
        with pytest.raises(SystemExit) as result:
            build_release.build()
        assert result.value.code == 2
