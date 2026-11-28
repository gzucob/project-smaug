"""The launcher verifier checks forwarded arguments and rejects modified payloads."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from scripts.quality import verify_launchers


@pytest.mark.parametrize("system", ["linux", "windows"])
def test_launcher_verifier_checks_platform_commands_and_checksum(
    system: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows = system == "windows"
    binary_name = f"smaugctl-{system}-amd64" + (".exe" if windows else "")
    commands: list[str] = []
    monkeypatch.setenv("PSModulePath", "fixture modules")

    def go_env(command: list[str], *, text: bool) -> str:
        assert text
        assert command[:2] == ["go", "env"]
        return system if command[2] == "GOOS" else "amd64"

    def run(
        command: list[str | Path], **options: object
    ) -> subprocess.CompletedProcess[str]:
        tool = str(command[0])
        if tool == "go":
            source = Path(command[4])
            binary = Path(command[3])
            assert "json.NewEncoder(os.Stdout).Encode(os.Args[1:])" in source.read_text(
                "utf-8"
            )
            assert binary.name == binary_name
            binary.write_bytes(b"fixture manager")
            commands.append("build")
            return subprocess.CompletedProcess(command, 0)
        if command[:2] == ["bash", "-n"]:
            commands.append("syntax")
            return subprocess.CompletedProcess(command, 0)

        script = Path(command[-4])
        assert script.name == ("install.ps1" if windows else "install.sh")
        assert tool == ("powershell" if windows else "bash")
        env = options["env"]
        assert isinstance(env, dict)
        assert any(key.upper() == "PSMODULEPATH" for key in env) == (not windows)
        binary = script.with_name(binary_name)
        checksum = script.with_name("checksums.txt").read_text("ascii").split()[0]
        if checksum != hashlib.sha256(binary.read_bytes()).hexdigest():
            commands.append("reject")
            return subprocess.CompletedProcess(command, 1, "", "checksum mismatch")
        commands.append("forward")
        args = [*command[-3:-1], "mcp", "setup", "--source", script.parent, "--help"]
        return subprocess.CompletedProcess(command, 0, json.dumps(list(map(str, args))))

    monkeypatch.setattr(subprocess, "check_output", go_env)
    monkeypatch.setattr(subprocess, "run", run)

    verify_launchers.main()

    expected = ["build", "forward", "reject"]
    assert commands == (expected if windows else ["syntax", *expected])
