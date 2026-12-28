"""Distribution integrity, compatibility and safe restore boundaries."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import lzma
import shutil
import subprocess
import sys
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from smaug.shared.snapshot_contract import Approval

# The release tooling is intentionally outside the installed application package.
_SPEC = importlib.util.spec_from_file_location(
    "distribution_snapshot", "scripts/distribution_snapshot.py"
)
assert _SPEC is not None
assert _SPEC.loader is not None
snapshot = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = snapshot
_SPEC.loader.exec_module(snapshot)


def make_snapshot(directory: Path) -> Any:
    expected = snapshot.Compatibility(
        code_commit="a" * 40,
        code_sha256="b" * 64,
        alembic_revision="0044",
        calculation_contract="last_traded_price_v1",
    )
    mongo_hashes, sql_hashes = {"facts": "c" * 32}, {"results": "d" * 64}
    payloads = []
    for name in snapshot.PAYLOAD_NAMES:
        path = directory / name
        path.write_bytes(b"logical database payload")
        payloads.append(
            snapshot.Payload(
                name=name,
                size_bytes=path.stat().st_size,
                sha256=snapshot.digest_file(path),
            )
        )
    manifest = snapshot.Manifest(
        format_version=1,
        created_at="2026-11-13T23:00:00+00:00",
        compatibility=expected,
        data_revision=hashlib.sha256(
            json.dumps([mongo_hashes, sql_hashes], sort_keys=True).encode()
        ).hexdigest(),
        source_archives=[],
        source_dates={},
        coverage={"facts": 1, "results": 1},
        mongo_hashes=mongo_hashes,
        sql_hashes=sql_hashes,
        validation={"restore_verified": True},
        payloads=payloads,
        native_size_budget_bytes=payloads[1].size_bytes
        + snapshot.PACKAGE_OVERHEAD_BYTES,
    )
    (directory / "manifest.json").write_text(manifest.model_dump_json())
    return expected


def make_builder(directory: Path) -> Any:
    work = directory.with_name(directory.name + "-work")
    work.mkdir()
    return snapshot.Builder(work)


def mutate_manifest(directory: Path, field: str, value: object) -> None:
    path = directory / "manifest.json"
    data = json.loads(path.read_text())
    data[field] = value
    path.write_text(json.dumps(data))


def test_legacy_snapshot_keeps_provenance_across_runtime_changes(
    tmp_path: Path,
) -> None:
    expected = make_snapshot(tmp_path)
    released = expected.model_copy(
        update={"code_commit": "f" * 40, "code_sha256": "e" * 64}
    )
    assert snapshot.verify_payloads(tmp_path, released).coverage["facts"] == 1


def test_runtime_rechecks_pinned_certification_without_opening_dumps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = make_snapshot(tmp_path)
    for name in snapshot.PAYLOAD_NAMES:
        (tmp_path / name).unlink()
    manifest = tmp_path / "manifest.json"
    monkeypatch.setattr(snapshot, "compatibility", lambda: expected)

    def verify() -> None:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "distribution_snapshot.py",
                "verify-manifest",
                str(tmp_path),
                "--manifest-sha256",
                snapshot.digest_file(manifest),
            ],
        )
        snapshot.main()

    with pytest.raises(ValueError, match="restore verification"):
        verify()
    validation = {
        "restore_verified": True,
        "restored_offline_recomputation_equivalent": True,
        "doctor_exit_status": 0,
        "restored_offline_doctor_exit_status": 1,
    }
    mutate_manifest(tmp_path, "validation", validation)
    with pytest.raises(ValueError, match="offline diagnostic"):
        verify()
    validation["restored_offline_doctor_exit_status"] = 0
    mutate_manifest(tmp_path, "validation", validation)
    verify()
    mutate_manifest(
        tmp_path,
        "compatibility",
        {
            **expected.model_dump(),
            "alembic_revision": "incompatible",
        },
    )
    with pytest.raises(ValueError, match="incompatible"):
        verify()


def test_postgres_transfer_requires_the_certified_manifest_and_only_postgres(
    tmp_path: Path,
) -> None:
    expected = make_snapshot(tmp_path)
    manifest = tmp_path / "manifest.json"
    mongo = tmp_path / "mongo.archive.xz"
    dump = tmp_path / "postgres.dump"
    verify = snapshot.verify_postgres_payload
    mongo.unlink()
    with pytest.raises(ValueError, match="restore verification"):
        verify(tmp_path, expected, snapshot.digest_file(manifest))
    mutate_manifest(
        tmp_path,
        "validation",
        {
            "restore_verified": True,
            "restored_offline_recomputation_equivalent": True,
            "doctor_exit_status": 0,
            "restored_offline_doctor_exit_status": 0,
        },
    )
    digest = snapshot.digest_file(manifest)
    assert verify(tmp_path, expected, digest).coverage == {"facts": 1, "results": 1}
    with pytest.raises(ValueError, match="Unexpected files"):
        snapshot.verify_payloads(tmp_path, expected)
    with pytest.raises(ValueError, match="incompatible"):
        verify(tmp_path, expected.model_copy(update={"mongo_major": 7}), digest)
    mongo.write_bytes(b"unexpected")
    with pytest.raises(ValueError, match="Unexpected files"):
        verify(tmp_path, expected, digest)
    mongo.unlink()
    dump.write_bytes(b"x" * dump.stat().st_size)
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify(tmp_path, expected, digest)
    payloads = json.loads(manifest.read_text())["payloads"]
    payloads[1]["sha256"] = snapshot.digest_file(dump)
    mutate_manifest(tmp_path, "payloads", payloads)
    with pytest.raises(ValueError, match="differs from the certified snapshot"):
        verify(tmp_path, expected, digest)
    dump.unlink()
    with pytest.raises(ValueError, match="Unexpected files"):
        verify(tmp_path, expected, digest)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("alembic_revision", "0045"),
        ("calculation_contract", "changed_formula"),
        ("source_parser", "future-parser"),
        ("mongo_major", 9),
        ("postgres_major", 18),
    ],
)
def test_rejects_incompatible_snapshot(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    expected = make_snapshot(tmp_path).model_copy(update={field: value})
    with pytest.raises(ValueError, match="incompatible"):
        snapshot.verify_payloads(tmp_path, expected)


@pytest.mark.parametrize("replacement", [b"short", b"x" * 24])
def test_detects_truncation_and_same_size_corruption(
    tmp_path: Path,
    replacement: bytes,
) -> None:
    expected = make_snapshot(tmp_path)
    (tmp_path / snapshot.PAYLOAD_NAMES[0]).write_bytes(replacement)
    with pytest.raises(ValueError, match="mismatch"):
        snapshot.verify_payloads(tmp_path, expected)


def test_rejects_symlink_payload(tmp_path: Path) -> None:
    expected = make_snapshot(tmp_path)
    target = tmp_path.with_name(tmp_path.name + "-elsewhere")
    path = tmp_path / snapshot.PAYLOAD_NAMES[0]
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(ValueError, match="Invalid payload"):
        snapshot.verify_payloads(tmp_path, expected)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("format_version", 4),
        ("data_revision", "0" * 64),
        ("native_size_budget_bytes", 2 * 1024**3),
    ],
)
def test_rejects_wrong_format_revision_or_budget(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    expected = make_snapshot(tmp_path)
    mutate_manifest(tmp_path, field, value)
    with pytest.raises(ValueError, match="Unsupported|mismatch|budget"):
        snapshot.verify_payloads(tmp_path, expected)


def test_refuses_arbitrary_payload_paths(tmp_path: Path) -> None:
    expected = make_snapshot(tmp_path)
    path = tmp_path / "manifest.json"
    data = json.loads(path.read_text())
    data["payloads"][0]["name"] = "../personal-backup.gz"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Unexpected snapshot payload"):
        snapshot.verify_payloads(tmp_path, expected)


def test_frozen_source_uses_only_certified_mongo_across_runtime_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = make_snapshot(tmp_path)
    current = original.model_copy(
        update={"code_sha256": "e" * 64, "alembic_revision": "0050"}
    )
    monkeypatch.setattr(snapshot, "compatibility", lambda: current)
    mutate_manifest(
        tmp_path,
        "validation",
        {
            "restore_verified": True,
            "restored_offline_recomputation_equivalent": True,
            "doctor_exit_status": 0,
            "restored_offline_doctor_exit_status": 0,
        },
    )
    mongo, sql = (tmp_path / name for name in snapshot.PAYLOAD_NAMES)
    sql.unlink()
    assert snapshot.frozen_mongo_archive(tmp_path) == mongo

    monkeypatch.setattr(
        snapshot, "compatibility", lambda: current.model_copy(update={"mongo_major": 9})
    )
    with pytest.raises(ValueError, match="incompatible with the Mongo mirror"):
        snapshot.frozen_mongo_archive(tmp_path)

    monkeypatch.setattr(snapshot, "compatibility", lambda: current)
    mongo.write_bytes(b"broken")
    with pytest.raises(ValueError, match="Payload size mismatch"):
        snapshot.frozen_mongo_archive(tmp_path)


def test_integrity_failure_never_opens_restore_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = make_snapshot(tmp_path)
    (tmp_path / snapshot.PAYLOAD_NAMES[0]).write_bytes(b"broken")
    builder = make_builder(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(snapshot, "compatibility", lambda: expected)
    monkeypatch.setattr(builder, "mongo", lambda *_: calls.append("mongo"))
    try:
        with pytest.raises(ValueError, match="mismatch"):
            builder.restore("target-mongo", "target-pg", tmp_path)
        assert calls == []
    finally:
        builder.log.close()


@pytest.mark.parametrize("mongo_empty", [True, False])
def test_restore_refuses_populated_databases_before_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mongo_empty: bool,
) -> None:
    expected = make_snapshot(tmp_path)
    builder = make_builder(tmp_path)
    imports: list[object] = []
    monkeypatch.setattr(snapshot, "compatibility", lambda: expected)
    monkeypatch.setattr(builder, "mongo", lambda *_: [] if mongo_empty else ["facts"])
    monkeypatch.setattr(builder, "sql", lambda *_: "portfolio")
    monkeypatch.setattr(builder, "stream", lambda *a, **kw: imports.append(a))
    try:
        with pytest.raises(ValueError, match="not empty"):
            builder.restore("target-mongo", "target-pg", tmp_path)
        assert imports == []
    finally:
        builder.log.close()


def source_archive(artifact: str, year: int, **changes: object) -> dict[str, object]:
    return {
        "artifact_id": artifact,
        "parser_version": "source-inputs-v1",
        "dataset": "COTAHIST",
        "year": year,
        "price_basis": "as_traded",
        "source_url": "https://bvmf.bmfbovespa.com.br/fixture",
        "member_counts": {"tape": 1},
        **changes,
    }


@pytest.mark.parametrize("held_locks", [1, 2])
def test_clone_releases_source_write_lock_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_locks: int
) -> None:
    builder = make_builder(tmp_path)
    commands: list[str] = []

    def mongo(_: str, command: str, *args: object) -> object:
        commands.append(command)
        if "lock:true" in command:
            return {"ok": 1, "lockCount": held_locks}
        return [source_archive("current", 2026)]

    monkeypatch.setattr(builder, "mongo", mongo)
    copy = Mock(side_effect=OSError("dump executable failed"))
    monkeypatch.setattr(builder, "copy_collection", copy)
    error = OSError if held_locks == 1 else ValueError
    with builder.log, pytest.raises(error, match="dump executable|already locked"):
        builder.clone_public("source", "smaug", "target")
    assert "lock:true" in commands[0]
    assert "fsyncUnlock" in commands[-1]
    assert copy.called is (held_locks == 1)


def test_clone_copies_only_current_revisions_and_unlocks_before_the_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = make_builder(tmp_path)
    events: list[tuple[str, object]] = []

    def mongo(_: str, command: str, *args: object) -> object:
        if "lock:true" in command:
            return {"ok": 1, "lockCount": 1}
        if "fsyncUnlock" in command:
            events.append(("unlock", None))
            return 1
        return [
            source_archive("old", 2026),
            source_archive("last-year", 2025),
            source_archive("new", 2026),
            source_archive("adjusted", 2026, price_basis="adjusted"),
            source_archive("fca", 2026, dataset="FCA", price_basis=None),
        ]

    def copy(
        source: str, database: str, target: str, name: str, query: str | None = None
    ) -> None:
        events.append((name, json.loads(query) if query else None))

    monkeypatch.setattr(builder, "mongo", mongo)
    monkeypatch.setattr(builder, "copy_collection", copy)
    monkeypatch.setattr(builder, "sanitize", lambda name: events.append((name, None)))
    with builder.log:
        builder.clone_public("source", "smaug", "target")
    current = {"artifact_id": {"$in": ["fca", "last-year", "new"]}}
    assert events == [
        ("raw_ingestions", None),
        ("ingestion_validations", None),
        ("source_input_archives", current),
        ("unlock", None),
        ("source_input_rows", current),
        ("target", None),
    ]


def test_mirror_without_admitted_sources_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = make_builder(tmp_path)
    monkeypatch.setattr(builder, "mongo", Mock(return_value=[]))
    with builder.log, pytest.raises(ValueError, match="No admitted source"):
        builder.current_artifacts("source")


def test_runtime_fingerprint_binds_schema_and_taxonomy_but_ignores_cache(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "alembic").mkdir()
    for filename in (
        "pyproject.toml",
        "uv.lock",
        "src/a.py",
        "src/taxonomy.json",
        "alembic/schema.py",
    ):
        (tmp_path / filename).write_text("original")
    baseline = snapshot.code_digest(tmp_path)
    (tmp_path / "src" / "a.pyc").write_bytes(b"generated cache")
    assert snapshot.code_digest(tmp_path) == baseline
    (tmp_path / "src" / "taxonomy.json").write_text("changed classification")
    assert snapshot.code_digest(tmp_path) != baseline
    (tmp_path / "src" / "taxonomy.json").write_text("original")
    (tmp_path / "alembic" / "schema.py").write_text("changed schema")
    assert snapshot.code_digest(tmp_path) != baseline


def test_package_budget_must_be_strictly_below_channel_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = make_snapshot(tmp_path)
    manifest = snapshot.verify_payloads(tmp_path, expected)
    from smaug.shared import snapshot_contract

    monkeypatch.setattr(
        snapshot_contract, "RELEASE_ASSET_LIMIT", manifest.native_size_budget_bytes
    )
    with pytest.raises(ValueError, match="exceeds"):
        snapshot.verify_payloads(tmp_path, expected)


@pytest.mark.parametrize("unverified", [False, None, "true", 1])
def test_publication_refuses_incomplete_or_untyped_validation(
    tmp_path: Path,
    unverified: object,
) -> None:
    expected = make_snapshot(tmp_path)
    manifest = snapshot.verify_payloads(tmp_path, expected)
    manifest.validation.update(
        restore_verified=unverified,
        restored_offline_recomputation_equivalent=True,
        doctor_exit_status=0,
        restored_offline_doctor_exit_status=0,
    )
    with pytest.raises(ValueError, match="not completed"):
        snapshot.require_validated(manifest)


def test_public_validation_excludes_host_configuration_and_local_paths() -> None:
    report = {
        "as_of": "2026-11-13T23:00:00+00:00",
        "scope": "complete_traded_code_universe",
        "exit_status": 0,
        "contract_sha256": "a" * 64,
        "domain_sha256": "b" * 64,
        "coverage": {"ticker_analysis": 6027},
        "excluded_fields": ["run_id"],
        "verification_failures": [],
        "platform": "private host",
        "cpu_count": 12,
        "local_path": "/home/private/workspace",
        "elapsed_seconds": 260.0,
    }
    public = snapshot.public_validation(report)
    assert "platform" not in public
    assert "cpu_count" not in public
    assert "local_path" not in public
    assert public["contract_sha256"] == report["contract_sha256"]
    assert public["domain_sha256"] == report["domain_sha256"]
    assert public["coverage"] == report["coverage"]


def test_xz_archive_preserves_logical_bytes_and_checks_integrity(
    tmp_path: Path,
) -> None:
    path = tmp_path / "mongo.archive.xz"
    logical = b"public CVM/B3 facts with exact decimals and provenance\n" * 10000
    snapshot.compress_archive(io.BytesIO(logical), path)
    output = io.BytesIO()
    snapshot.extract_archive(path, output)
    assert output.getvalue() == logical
    corrupted = bytearray(path.read_bytes())
    corrupted[len(corrupted) // 2] ^= 1
    path.write_bytes(corrupted)
    with pytest.raises(lzma.LZMAError, match="Corrupt"):
        snapshot.extract_archive(path, io.BytesIO())


def test_compression_never_requests_the_complete_archive_in_memory(
    tmp_path: Path,
) -> None:
    class BoundedSource(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert 0 < size <= 1024 * 1024
            return super().read(size)

    snapshot.compress_archive(
        BoundedSource(b"facts" * 1000000), tmp_path / "archive.xz"
    )


def test_disk_sampling_retries_a_disappearing_temporary_relation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builder = make_builder(tmp_path)
    attempts = 0

    def walk(command: list[str]) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise snapshot.subprocess.CalledProcessError(1, command)
        return "1234 /data/db"

    monkeypatch.setattr(builder, "run", walk)
    try:
        assert builder.disk_bytes("database", "/data/db") == 1234
        assert attempts == 2
    finally:
        builder.log.close()


def test_persistent_disk_sampling_failure_is_not_hidden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builder = make_builder(tmp_path)
    attempts = 0

    def walk(command: list[str]) -> str:
        nonlocal attempts
        attempts += 1
        raise snapshot.subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(builder, "run", walk)
    try:
        with pytest.raises(snapshot.subprocess.CalledProcessError):
            builder.disk_bytes("database", "/data/db")
        assert attempts == 3
    finally:
        builder.log.close()


def test_snapshot_directory_cannot_smuggle_other_data(tmp_path: Path) -> None:
    expected = make_snapshot(tmp_path)
    (tmp_path / "personal-portfolio.csv").write_text("private user data")
    with pytest.raises(ValueError, match="Unexpected files"):
        snapshot.verify_payloads(tmp_path, expected)


def test_reads_previously_approved_exports_and_binds_their_evidence(
    tmp_path: Path,
) -> None:
    expected = make_snapshot(tmp_path)
    images = {"mongo": "sha256:" + "a" * 64, "postgres": "sha256:" + "b" * 64}
    manifest = snapshot.verify_payloads(tmp_path, expected)
    approval = Approval(
        status="approved",
        data_revision=manifest.data_revision,
        compatibility=expected,
        approved_at="2026-12-25T10:00:00Z",
        database_images=images,
    )
    manifest.format_version = 2
    manifest.source_archives = [{"dataset": "COTAHIST"}]
    manifest.source_dates = {"last_analysis_period": "2026-01-01"}
    manifest.validation = {
        "approval": approval.model_dump(),
        "approval_sha256": hashlib.sha256(
            approval.model_dump_json().encode()
        ).hexdigest(),
        "database_images": images,
    }
    snapshot.require_validated(manifest)
    manifest.validation["approval"]["data_revision"] = "f" * 64
    with pytest.raises(ValueError, match="approval mismatch"):
        snapshot.require_validated(manifest)


def test_approval_cannot_be_replaced_by_legacy_flags(tmp_path: Path) -> None:
    expected = make_snapshot(tmp_path)
    mutate_manifest(tmp_path, "format_version", 2)
    manifest = snapshot.verify_payloads(tmp_path, expected)
    with pytest.raises(ValueError, match="Approval"):
        snapshot.require_validated(manifest)


@pytest.mark.parametrize("replacement", [[], [("raw_ingestions", "view")]])
def test_missing_public_collection_stops_dump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: list[tuple[str, str]]
) -> None:
    builder = snapshot.Builder(tmp_path)
    names = [
        (n, "collection") for n in snapshot.MONGO_COLLECTIONS if n != "raw_ingestions"
    ]
    monkeypatch.setattr(builder, "mongo", Mock(return_value=names + replacement))
    process = Mock()
    monkeypatch.setattr(subprocess, "Popen", process)
    with builder.log, pytest.raises(ValueError, match="Missing public MongoDB"):
        builder.dump_pair("mongo", "pg", tmp_path)
    process.assert_not_called()


def test_dump_excludes_personal_and_operational_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = snapshot.Builder(tmp_path)
    stream = Mock()
    process = Mock(stdout=io.BytesIO(b"public"), wait=Mock(return_value=0))
    popen = Mock(return_value=nullcontext(process))
    monkeypatch.setattr(subprocess, "Popen", popen)
    names = [(n, "collection") for n in snapshot.MONGO_COLLECTIONS]
    names.extend([("private", "view"), ("ingestion_runs", "collection")])
    monkeypatch.setattr(builder, "mongo", Mock(return_value=names))
    monkeypatch.setattr(builder, "stream", stream)
    with builder.log:
        builder.dump_pair("mongo", "pg", tmp_path)
    assert popen.call_args.args[0][6:] == [
        "--excludeCollection=ingestion_runs",
        "--excludeCollection=private",
    ]
    command = stream.call_args.args[0]
    assert "--schema=public" in command
    for table in snapshot.EMPTY_TABLES:
        assert f"--exclude-table-data=public.{table}" in command


@pytest.fixture
def certification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Namespace, Mock]:
    """Run the real orchestration with a double at the Docker boundary."""
    reference = tmp_path / "reference"
    reference.mkdir()
    contract = make_snapshot(reference)
    monkeypatch.setattr(snapshot, "compatibility", lambda: contract)
    monkeypatch.setattr(snapshot.signal, "signal", Mock())
    manifest = json.loads((reference / "manifest.json").read_text())
    inventory = {
        key: manifest[key]
        for key in (
            "coverage",
            "mongo_hashes",
            "sql_hashes",
            "data_revision",
            "source_archives",
            "source_dates",
        )
    } | {"disk_bytes": {}, "mongo_bytes": 1, "postgres_bytes": 1}
    output = tmp_path / "snapshots" / "new"
    work = output.with_name("new-work")
    builder = Mock(spec=snapshot.Builder, work=work)
    builder.resources.return_value = nullcontext()
    builder.databases.side_effect = lambda name: (name + "-mongo", name + "-pg", {})
    builder.mongo.return_value = []
    builder.run.return_value = "sha256:" + "a" * 64
    builder.inspect.side_effect = lambda *_: dict(inventory)
    builder.restore.return_value = {"seconds": 1}

    def command(args: list[str], env: dict[str, str], log: str) -> None:
        (work / log).write_text("diagnostic")
        if log == "analysis.log":
            (work / "analysis.contract.jsonl").write_text("large export")
            report = dict.fromkeys(
                (
                    "scope",
                    "contract_sha256",
                    "domain_sha256",
                    "coverage",
                    "excluded_fields",
                )
            )
            report.update(
                as_of=args[args.index("--as-of") + 1],
                exit_status=0,
                verification_failures=[],
            )
            (work / "analysis.json").write_text(json.dumps(report))

    def export(mongo: str, postgres: str, pair: Path) -> None:
        for name in snapshot.PAYLOAD_NAMES:
            shutil.copyfile(reference / name, pair / name)

    builder.command.side_effect = command
    builder.export.side_effect = export
    monkeypatch.setattr(snapshot, "Builder", Mock(return_value=builder))
    args = Namespace(
        source_container="mirror",
        source_snapshot=None,
        source_database="smaug",
        output=output,
        as_of=None,
    )
    return args, builder


def test_certify_publishes_only_a_proven_pair(
    certification: tuple[Namespace, Mock],
) -> None:
    args, builder = certification
    snapshot.certify(args)
    manifest = snapshot.verify_payloads(args.output, snapshot.compatibility())
    snapshot.require_validated(manifest)
    assert manifest.format_version == 3
    assert manifest.validation["analysis"]["as_of"].endswith("+00:00")
    assert [path.name for path in args.output.parent.iterdir()] == ["new"]
    builder.clone_public.assert_called_once_with("mirror", "smaug", "build-mongo")
    builder.restore.assert_called_once()
    assert builder.restore.call_args.args[:2] == ("restore-mongo", "restore-pg")


@pytest.mark.parametrize("failure", ["restore", "doctor", "size", "interruption"])
def test_failed_certification_keeps_logs_without_a_candidate(
    certification: tuple[Namespace, Mock],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    args, builder = certification
    error: type[BaseException] = ValueError
    if failure == "restore":
        good = builder.inspect.side_effect()
        changed = good | {"sql_hashes": {"results": "e" * 64}}
        builder.inspect.side_effect = [good, changed]
    elif failure == "doctor":
        error = subprocess.CalledProcessError
        builder.offline_checks.side_effect = [None, error(1, "doctor")]
    elif failure == "size":
        monkeypatch.setattr(snapshot, "RELEASE_ASSET_LIMIT", 1)
    else:
        error = KeyboardInterrupt
        builder.export.side_effect = error
    with pytest.raises(error):
        snapshot.certify(args)
    assert not args.output.exists()
    work = args.output.with_name("new-work")
    assert (work / "analysis.log").exists()
    assert not (work / "pair").exists()
    assert not list(work.glob("*.jsonl"))


def test_certify_never_overwrites_a_snapshot(
    certification: tuple[Namespace, Mock],
) -> None:
    args, builder = certification
    args.output.mkdir(parents=True)
    with pytest.raises(FileExistsError):
        snapshot.certify(args)
    builder.databases.assert_not_called()


def test_certify_requires_an_unambiguous_financial_clock(
    certification: tuple[Namespace, Mock],
) -> None:
    args, builder = certification
    args.as_of = "2026-12-28T10:00:00"
    with pytest.raises(ValueError, match="timezone"):
        snapshot.certify(args)
    builder.databases.assert_not_called()


def test_certified_mirror_is_reduced_to_current_revisions(
    certification: tuple[Namespace, Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    args, builder = certification
    args.source_container, args.source_snapshot = None, Path("certified")
    monkeypatch.setattr(snapshot, "frozen_mongo_archive", lambda path: path / "mongo")
    snapshot.certify(args)
    calls = [call[0] for call in builder.method_calls]
    assert calls.index("restore_mongo_archive") < calls.index("drop_superseded")
    assert calls.index("drop_superseded") < calls.index("sanitize")
    builder.clone_public.assert_not_called()
