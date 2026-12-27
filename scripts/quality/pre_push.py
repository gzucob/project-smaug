"""Run the local pre-push quality gate in disposable containers."""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NODE_IMAGE = "smaug-quality-node:26.15.1"


def main() -> int:
    """Require successful Python and JavaScript checks without host Node."""
    docker = shutil.which("docker")
    if docker is None:
        print("Install Docker to run the pre-push gate.")
        return 1
    python = subprocess.run(
        [sys.executable, "scripts/quality/python_gate.py", "--coverage"],
        cwd=ROOT,
        check=False,
    )
    build = subprocess.run(
        [
            docker,
            "build",
            "--file",
            "scripts/quality/node.Dockerfile",
            "--tag",
            NODE_IMAGE,
            ".",
        ],
        cwd=ROOT,
        check=False,
    )
    if build.returncode:
        return 1
    javascript = subprocess.run(
        [
            docker,
            "run",
            "--rm",
            "--mount",
            f"type=bind,source={ROOT},target=/source,readonly",
            NODE_IMAGE,
            "sh",
            "/source/scripts/quality/node_gate.sh",
        ],
        cwd=ROOT,
        check=False,
    )
    return int(bool(python.returncode or javascript.returncode))


if __name__ == "__main__":
    raise SystemExit(main())
