"""Compose installation validates its release before database import."""

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.installer import build_compose_release as builder
from scripts.installer.release_snapshot import _manifest_contract, sha256

from smaug.shared import compose_contract
from tests.test_distribution_snapshot import make_snapshot


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    source = tmp_path / "snapshot"
    source.mkdir()
    make_snapshot(source)
    path = source / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["coverage"] = dict.fromkeys(
        (
            *builder.TABLES,
            "raw_ingestions",
            "ingestion_validations",
            "source_input_rows",
            "source_input_archives",
        ),
        1,
    )
    manifest["validation"] = {
        "restore_verified": True,
        "restored_offline_recomputation_equivalent": True,
        "doctor_exit_status": 0,
        "restored_offline_doctor_exit_status": 0,
        "database_images": {
            "mongo": "sha256:" + "c" * 64,
            "postgres": "sha256:" + "d" * 64,
        },
    }
    path.write_text(json.dumps(manifest))
    contract = _manifest_contract(path, sha256(path))
    monkeypatch.setattr(builder, "snapshot_contract", lambda _, **kwargs: contract)
    monkeypatch.setattr(builder, "validate_image", lambda _: None)
    monkeypatch.setattr(
        compose_contract.ScriptDirectory,
        "from_config",
        lambda _: SimpleNamespace(get_current_head=lambda: "0044"),
    )
    monkeypatch.setattr(
        compose_contract, "CALCULATION_CONTRACT_VERSION", "last_traded_price_v1"
    )
    version = "2026.11.13-" + "a" * 12
    archive = builder.build_package(
        source,
        tmp_path / "out",
        version,
        "a" * 40,
        "backend",
        "frontend",
        "2026.12.20-dddddddddddd",
    )
    target = tmp_path / "package"
    target.mkdir()
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(target)
    digest = tmp_path / "code_digest"
    digest.write_text(str(contract["code_sha256"]))
    return target / archive.stem / builder.APP, digest


def verify(package: tuple[Path, Path]) -> compose_contract.ValidatedRelease:
    return compose_contract.validate_release(*package)


def test_validates_package_without_mongo_archive(package: tuple[Path, Path]) -> None:
    release = verify(package)
    assert package[1].read_text() != "b" * 64
    assert release.version == "2026.11.13-" + "a" * 12
    assert release.mongo_major == 8
    assert release.postgres_major == 17
    assert release.seed["payload"]["name"] == "mongo.archive.xz"
    assert release.manifest_digest == sha256(package[0] / "release-manifest.json")
    assert not (package[0] / "mongo.archive.xz").exists()


@pytest.mark.parametrize(
    "name", ["postgres.dump", "mongo-seed.json", "snapshot-manifest.json"]
)
def test_rejects_altered_release_files(package: tuple[Path, Path], name: str) -> None:
    (package[0] / name).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum|size mismatch"):
        verify(package)


def test_rejects_runtime_incompatibility(package: tuple[Path, Path]) -> None:
    package[1].write_text("e" * 64)
    with pytest.raises(ValueError, match="incompatible"):
        verify(package)


def test_rejects_changed_release_manifest(package: tuple[Path, Path]) -> None:
    path = package[0] / "release-manifest.json"
    value = json.loads(path.read_text())
    value["schema"] = "tampered"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="checksums"):
        verify(package)


def rebind_file(root: Path, name: str) -> None:
    release_path = root / "release-manifest.json"
    release = json.loads(release_path.read_text())
    release["files"][name] = sha256(root / name)
    if name == "snapshot-manifest.json":
        release["snapshot"]["manifest_sha256"] = sha256(root / name)
    release_path.write_text(json.dumps(release))
    sums = [f"{digest}  {file}" for file, digest in release["files"].items()]
    sums.append(f"{sha256(release_path)}  release-manifest.json")
    (root / "SHA256SUMS").write_text("\n".join(sums) + "\n")


def test_rejects_uncertified_snapshot_after_rehash(package: tuple[Path, Path]) -> None:
    path = package[0] / "snapshot-manifest.json"
    snapshot = json.loads(path.read_text())
    snapshot["validation"]["restore_verified"] = False
    path.write_text(json.dumps(snapshot))
    rebind_file(package[0], path.name)
    with pytest.raises(ValueError, match="restore verification"):
        verify(package)


def test_rejects_wrong_seed_after_rehash(package: tuple[Path, Path]) -> None:
    path = package[0] / "mongo-seed.json"
    seed = json.loads(path.read_text())
    seed["payload"]["sha256"] = "e" * 64
    path.write_text(json.dumps(seed))
    rebind_file(package[0], path.name)
    with pytest.raises(ValueError, match="seed mismatch"):
        verify(package)


def test_approved_pair_survives_image_and_frontend_changes(
    package: tuple[Path, Path],
) -> None:
    root, image = package
    original = verify(package)
    snapshot = (root / "snapshot-manifest.json").read_bytes()
    path = root / "release-manifest.json"
    release = json.loads(path.read_bytes())
    image.write_text("c" * 64)
    release["snapshot"]["code_sha256"] = image.read_text()
    release["images"]["frontend"] = "frontend@sha256:" + "f" * 64
    path.write_text(json.dumps(release))
    rebind_file(root, "compose.yaml")
    updated = verify(package)
    assert updated.snapshot_digest == original.snapshot_digest
    assert updated.data_revision == original.data_revision
    assert updated.manifest_digest != original.manifest_digest
    assert (root / "snapshot-manifest.json").read_bytes() == snapshot
