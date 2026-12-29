"""Build a certified single-ZIP Compose release."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from scripts.installer.release_snapshot import ROOT, sha256, snapshot_contract

from smaug.analysis.infrastructure.software_recalculation import TRANSITIONS

ASSETS = ROOT / "scripts" / "compose-release"
PIN = re.compile(r"^[a-z0-9./:_-]+@sha256:[a-f0-9]{64}$")
TABLES = ("analysis_outcomes", "price_histories", "ticker_analysis", "ticker_sections")
# Users see only the launchers; everything they run lives in this subfolder.
APP = "app"
ASSET_NAMES = ("compose.yaml", "run.sh", "run.ps1")
LAUNCHER_NAMES = (
    "install-windows.bat",
    "install-macos.command",
    "install-linux.sh",
    "update-windows.bat",
    "update-macos.command",
    "update-linux.sh",
)


def validate_image(image: str) -> None:
    """Require a registry index with both supported Linux platforms."""
    if not PIN.fullmatch(image):
        raise ValueError(f"Image must be pinned by digest: {image}")
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", "--raw", image],
        check=True,
        capture_output=True,
        text=True,
    )
    manifest = json.loads(result.stdout)
    platforms = {
        (
            entry.get("platform", {}).get("os"),
            entry.get("platform", {}).get("architecture"),
        )
        for entry in manifest.get("manifests", [])
    }
    if not {("linux", "amd64"), ("linux", "arm64")} <= platforms:
        raise ValueError(f"Image does not support both Linux architectures: {image}")


def build_package(
    snapshot: Path,
    output: Path,
    version: str,
    commit: str,
    backend: str,
    frontend: str,
    snapshot_tag: str,
    *,
    verified_manifest_sha256: str | None = None,
) -> Path:
    """Verify inputs and create the ZIP and its SHA-256 sidecar."""
    if not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}", version):
        raise ValueError("Invalid release version")
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or not version.endswith(commit[:12]):
        raise ValueError("Version must identify the commit")
    if not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}", snapshot_tag):
        raise ValueError("Invalid snapshot tag")
    contract = snapshot_contract(
        snapshot, verified_manifest_sha256=verified_manifest_sha256
    )
    images = {
        "mongo": contract["mongo_image"],
        "postgres": contract["postgres_image"],
        "backend": backend,
        "frontend": frontend,
    }
    for image in images.values():
        validate_image(str(image))
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".compose-", dir=output) as temp:
        root = Path(temp)
        stage = root / APP
        stage.mkdir()
        for name in LAUNCHER_NAMES:
            shutil.copyfile(ASSETS / name, root / name)
        shutil.copyfile(ROOT / "LICENSE", root / "LICENSE")
        for name in ASSET_NAMES:
            shutil.copyfile(ASSETS / name, stage / name)
        shutil.copyfile(snapshot / "postgres.dump", stage / "postgres.dump")
        shutil.copyfile(snapshot / "manifest.json", stage / "snapshot-manifest.json")
        if sha256(stage / "snapshot-manifest.json") != contract["manifest_sha256"]:
            raise ValueError("Staged snapshot manifest differs from certification")
        meta = json.loads(
            (stage / "snapshot-manifest.json").read_text(encoding="utf-8")
        )
        payload = meta["payloads"][1]
        dump = stage / "postgres.dump"
        if (
            payload["name"] != "postgres.dump"
            or dump.stat().st_size != payload["size_bytes"]
            or sha256(dump) != payload["sha256"]
        ):
            raise ValueError("Staged PostgreSQL dump differs from certification")
        compose = (stage / "compose.yaml").read_text(encoding="utf-8")
        for key, value in images.items():
            compose = compose.replace(
                "${SMAUG_" + key.upper() + "_IMAGE:?manifest required}", str(value)
            )
        if "_IMAGE:?manifest required}" in compose:
            raise ValueError("Unresolved Compose image")
        (stage / "compose.yaml").write_text(compose, encoding="utf-8")
        seed = {
            "release": snapshot_tag,
            "payload": meta["payloads"][0],
            "mongo_major": contract["mongo_major"],
            "counts": meta["coverage"],
        }
        (stage / "mongo-seed.json").write_text(json.dumps(seed), encoding="utf-8")
        schema = meta["compatibility"]["alembic_revision"]
        if not re.fullmatch(r"[a-zA-Z0-9_]+", schema):
            raise ValueError("Invalid schema revision")
        assertions = [
            f"(SELECT count(*) FROM {table}) <> {int(meta['coverage'][table])}"
            for table in TABLES
        ]
        assertions.extend(
            f"(SELECT count(*) FROM {table}) <> 0"
            for table in (
                "portfolio",
                "price_refresh_status",
                "ui_data_revision",
                "refresh_checkpoint",
            )
        )
        assertions.append(
            f"(SELECT version_num FROM alembic_version) IS DISTINCT FROM '{schema}'"
        )
        sql = "DO $$ BEGIN IF " + " OR ".join(assertions)
        sql += " THEN RAISE EXCEPTION 'snapshot coverage or schema mismatch'; "
        sql += "END IF; END $$;\n"
        sql += "INSERT INTO ui_data_revision (id, generation) VALUES (1, 1);\n"
        revision = str(contract["data_revision"])
        if not re.fullmatch(r"[a-f0-9]{64}", revision):
            raise ValueError("Invalid snapshot revision")
        sql += "INSERT INTO price_refresh_status (id, state, stage, "
        sql += (
            f"last_successful_revision) VALUES (1, 'idle', 'pending', '{revision}');\n"
        )
        sql += "INSERT INTO refresh_checkpoint (id, archives, retry_tickers) "
        sql += "VALUES (1, '{}', '[]');\n"
        (stage / "verify.sql").write_text(sql, encoding="utf-8")
        # Build hosts can check text out with either line ending. Shell entrypoints
        # need LF, and cmd.exe only finds batch labels reliably with CRLF.
        for path in (*root.iterdir(), *stage.iterdir()):
            if path.is_file() and path.name not in {
                "postgres.dump",
                "snapshot-manifest.json",
            }:
                data = path.read_bytes().replace(b"\r\n", b"\n")
                if path.suffix == ".bat":
                    data = data.replace(b"\n", b"\r\n")
                path.write_bytes(data)
        files = {p.name: sha256(p) for p in sorted(stage.iterdir())}
        release = {
            "version": version,
            "commit": commit,
            "schema": schema,
            "images": images,
            "snapshot": contract,
            # Existing installations accept a new calculation contract only from
            # a release that declares its transitions.
            "software": {
                **contract,
                "transitions": [step.model_dump() for step in TRANSITIONS],
            },
            "files": files,
        }
        manifest = stage / "release-manifest.json"
        manifest.write_text(
            json.dumps(release, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        (stage / "SHA256SUMS").write_text(
            "".join(f"{digest}  {name}\n" for name, digest in files.items())
            + f"{sha256(manifest)}  {manifest.name}\n",
            encoding="utf-8",
            newline="\n",
        )
        archive = output / f"smaug-compose-{version}.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            for path in sorted(p for p in root.rglob("*") if p.is_file()):
                # One top-level folder keeps any extraction tool from scattering files.
                name = f"{archive.stem}/{path.relative_to(root).as_posix()}"
                info = zipfile.ZipInfo.from_file(path, name)
                info.create_system = 3
                executable = path.suffix in {".sh", ".command"}
                info.external_attr = (0o100755 if executable else 0o100644) << 16
                info.compress_type = (
                    zipfile.ZIP_STORED
                    if path.name == "postgres.dump"
                    else zipfile.ZIP_DEFLATED
                )
                with (
                    path.open("rb") as source,
                    z.open(info, "w", force_zip64=True) as dest,
                ):
                    shutil.copyfileobj(source, dest, length=1024 * 1024)
        archive.with_name(archive.name + ".sha256").write_text(
            f"{sha256(archive)}  {archive.name}\n", encoding="utf-8"
        )
        # GitHub publishes the digest of this small asset alongside the ZIP.
        runtime = {
            "manifest": manifest.read_bytes().decode(),
            "compose": (stage / "compose.yaml").read_bytes().decode(),
        }
        (output / "smaug-runtime.json").write_bytes(json.dumps(runtime).encode())
    return archive


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "output", "version", "commit", "backend", "frontend"):
        parser.add_argument(
            f"--{name}",
            required=True,
            type=Path if name in {"snapshot", "output"} else str,
        )
    parser.add_argument(
        "--snapshot-tag",
        required=True,
        help="Release hosting the paired Mongo asset",
    )
    parser.add_argument(
        "--verified-manifest-sha256",
        help="Manifest digest from a full verification in the same trusted CI job",
    )
    args = parser.parse_args()
    print(
        build_package(
            args.snapshot.resolve(),
            args.output.resolve(),
            args.version,
            args.commit,
            args.backend,
            args.frontend,
            args.snapshot_tag,
            verified_manifest_sha256=args.verified_manifest_sha256,
        )
    )


if __name__ == "__main__":
    main()
