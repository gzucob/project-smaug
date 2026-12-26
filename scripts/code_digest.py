"""Fingerprint the runtime sources used by snapshot certification."""

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def code_digest(root: Path = ROOT) -> str:
    """Bind runtime code, taxonomy, schema and locked dependencies to the snapshot."""
    digest = hashlib.sha256()
    paths = [root / "pyproject.toml", root / "uv.lock"]
    paths += sorted((root / "src").rglob("*.py"))
    paths += sorted((root / "src").rglob("*.json"))
    paths += sorted((root / "alembic").rglob("*.py"))
    for path in sorted(paths, key=lambda item: item.relative_to(root).parts):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


if __name__ == "__main__":
    print(
        code_digest(
            Path(sys.argv[1])
            if len(sys.argv) > 1
            else Path(__file__).resolve().parents[1]
        )
    )
