"""Run the local pre-push quality gate."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    """Require successful suites and report per-file coverage for review."""
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None:
        print("Install Node.js 24 with npm to run the pre-push gate.")
        return 1
    commands = [
        (
            ROOT,
            [sys.executable, "scripts/quality/python_gate.py", "--coverage"],
        ),
        (ROOT / "frontend", [npm, "run", "typecheck"]),
        (ROOT / "frontend", [npm, "run", "build"]),
        (ROOT / "website", [npm, "run", "build"]),
        (ROOT, ["node", "scripts/quality/js_coverage.mjs"]),
    ]
    failed = False
    for directory, command in commands:
        result = subprocess.run(command, cwd=directory, check=False)
        if result.returncode:
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
