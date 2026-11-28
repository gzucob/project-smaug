"""Native package staging preserves the desktop entry, license and payload."""

import hashlib
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.installer import package_desktop

VERSION = "2026.11.28-aaaaaaaaaaaa"


@pytest.mark.parametrize("prepared", [False, True])
def test_linux_package_stages_the_graphical_launcher_without_an_install_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prepared: bool
) -> None:
    prefix = "smaug-backend-installer"
    binary = b"fixture launcher"
    (tmp_path / f"{prefix}-linux-amd64").write_bytes(binary)

    def dpkg(command: list[str], *, check: bool) -> subprocess.CompletedProcess[str]:
        assert check
        assert command[:2] == ["dpkg-deb", "--root-owner-group"]
        assert ("-Znone" in command) is prepared
        root = Path(command[-2])
        assert (root / "usr/lib" / prefix / prefix).read_bytes() == binary
        control = (root / "DEBIAN/control").read_text("utf-8")
        assert "Architecture: amd64" in control
        assert f"Version: {VERSION}" in control
        assert not (root / "DEBIAN/postinst").exists()
        entry = root / "usr/share/applications" / f"{prefix}.desktop"
        desktop = entry.read_text("utf-8")
        assert "Name=Instalar Smaug Backend" in desktop
        assert f"Exec=/usr/lib/{prefix}/{prefix} gui" in desktop
        assert (root / "usr/share/doc" / prefix / "copyright").is_file()
        Path(command[-1]).write_bytes(binary)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", dpkg)
    output = package_desktop.linux_package(
        tmp_path, prefix, "amd64", VERSION, prepared=prepared
    )

    assert output.name == f"{prefix}-linux-amd64.deb"
    digest = hashlib.sha256(binary).hexdigest()
    assert output.with_suffix(".deb.sha256").read_text() == f"{digest}  {output.name}\n"


@pytest.mark.skipif(os.name == "nt", reason="macOS staging uses a POSIX symbolic link")
@pytest.mark.parametrize("prepared", [False, True])
def test_macos_package_builds_an_app_bundle_and_keeps_prepared_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prepared: bool
) -> None:
    prefix = "smaug-installer"
    (tmp_path / f"{prefix}-macos-arm64").write_bytes(b"fixture launcher")
    payload = tmp_path / "source.zip"
    payload.write_bytes(b"fixture prepared data")

    def hdiutil(command: list[str], *, check: bool) -> subprocess.CompletedProcess[str]:
        assert check
        assert command[:2] == ["hdiutil", "create"]
        assert command[command.index("-format") + 1] == ("UDRO" if prepared else "UDZO")
        root = Path(command[-2])
        app = root / "Smaug Installer.app/Contents"
        info = plistlib.loads((app / "Info.plist").read_bytes())
        assert info["CFBundleExecutable"] == "Smaug"
        assert info["CFBundleShortVersionString"] == "2026.11.28"
        assert (app / "MacOS/Smaug").read_bytes() == b"fixture launcher"
        assert (app / "Resources/LICENSE").is_file()
        assert (root / "Applications").readlink() == Path("/Applications")
        bundled = app / "Resources/prepared.zip"
        if prepared:
            assert bundled.read_bytes() == payload.read_bytes()
        else:
            assert not bundled.exists()
        Path(command[-1]).write_bytes(b"fixture disk image")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", hdiutil)
    output = package_desktop.macos_package(
        tmp_path, prefix, "arm64", VERSION, payload=payload if prepared else None
    )

    assert output.name == f"{prefix}-macos-arm64.dmg"
    assert output.with_suffix(".dmg.sha256").is_file()


def test_package_command_builds_both_editions_on_both_architectures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    def build(output: Path, prefix: str, arch: str, version: str) -> Path:
        assert output == tmp_path
        assert version == VERSION
        calls.append((prefix, arch))
        return output / f"{prefix}-{arch}.deb"

    monkeypatch.setattr(package_desktop, "linux_package", build)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "package_desktop.py",
            "--input",
            str(tmp_path),
            "--version",
            VERSION,
            "--system",
            "linux",
        ],
    )

    package_desktop.main()

    assert calls == [
        ("smaug-installer", "amd64"),
        ("smaug-installer", "arm64"),
        ("smaug-backend-installer", "amd64"),
        ("smaug-backend-installer", "arm64"),
    ]
