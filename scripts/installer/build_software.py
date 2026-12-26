"""Build the software-only Compose asset from repository and image metadata."""

import argparse
import hashlib
import json
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from scripts.code_digest import code_digest
from scripts.installer.build_compose_release import ASSETS, ROOT, validate_image

from smaug.analysis.domain.indicators import CALCULATION_CONTRACT_VERSION
from smaug.analysis.infrastructure.software_recalculation import TRANSITIONS
from smaug.shared.runtime_release import Runtime


def build_software(
    output: Path, version: str, commit: str, backend: str, frontend: str
) -> Path:
    """Produce a pinned runtime independently of the initial database pair."""
    images = json.loads((ROOT / "scripts/compose-release/images.json").read_bytes())
    images.update(backend=backend, frontend=frontend)
    compose = (ASSETS / "compose.yaml").read_text(encoding="utf-8")
    for name, image in images.items():
        validate_image(image)
        compose = compose.replace(
            "${SMAUG_" + name.upper() + "_IMAGE:?manifest required}", image
        )
    if "_IMAGE:?manifest required}" in compose:
        raise ValueError("Unresolved Compose image")
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    manifest = {
        "version": version,
        "commit": commit,
        "schema": scripts.get_current_head(),
        "images": images,
        "files": {"compose.yaml": hashlib.sha256(compose.encode()).hexdigest()},
        "software": {
            "transitions": [step.model_dump() for step in TRANSITIONS],
            "mongo_major": 8,
            "postgres_major": 17,
            "mongo_image": images["mongo"],
            "postgres_image": images["postgres"],
            "source_parser": "source-inputs-v1",
            "calculation_contract": CALCULATION_CONTRACT_VERSION,
            "code_sha256": code_digest(),
        },
    }
    runtime = Runtime(manifest=json.dumps(manifest, sort_keys=True), compose=compose)
    runtime.template()
    output.mkdir(exist_ok=True, parents=True)
    asset = output / "smaug-runtime.json"
    asset.write_bytes(runtime.model_dump_json().encode())
    return asset


def main() -> None:
    """Build an independently publishable software asset."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    for key in ("version", "commit", "backend", "frontend"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    print(build_software(**vars(args)))


if __name__ == "__main__":
    main()
