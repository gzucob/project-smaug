"""Distribution integrity, compatibility and safe restore boundaries."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import lzma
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
    with lzma.open(path) as restored:
        assert restored.read() == logical
    corrupted = bytearray(path.read_bytes())
    corrupted[len(corrupted) // 2] ^= 1
    path.write_bytes(corrupted)
    with lzma.open(path) as damaged, pytest.raises(lzma.LZMAError, match="Corrupt"):
        damaged.read()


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


def fake_dump(documents: int, status: int = 0) -> Any:
    def popen(command: list[str], *, stdout: int, stderr: Any) -> Any:
        name = next(a for a in command if a.startswith("--collection=")).split("=")[1]
        stderr.write(f"done dumping `smaug.{name}` ({documents} documents)".encode())
        return nullcontext(
            Mock(stdout=io.BytesIO(name.encode()), wait=Mock(return_value=status))
        )

    return Mock(side_effect=popen)


MIRROR = snapshot.Mirror(
    archives=[{"artifact_id": "sha256:current"}],
    coverage=dict.fromkeys(snapshot.MONGO_COLLECTIONS, 1),
    state={"raw_ingestions": "a"},
    hashes=dict.fromkeys(snapshot.MONGO_COLLECTIONS, "a" * 64),
)


def test_mirror_export_filters_old_revisions_and_joins_collection_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = make_builder(tmp_path)
    popen = fake_dump(1)
    monkeypatch.setattr(subprocess, "Popen", popen)
    archive = tmp_path / "mongo.archive.xz"
    with builder.log:
        builder.dump_mirror("source", "smaug", MIRROR, archive)
    with lzma.open(archive) as content:
        assert content.read() == "".join(snapshot.MONGO_COLLECTIONS).encode()
    query = '--query={"artifact_id": {"$in": ["sha256:current"]}}'
    filtered = [query in call.args[0] for call in popen.call_args_list]
    assert filtered == [False, False, True, True]


@pytest.mark.parametrize(("documents", "status"), [(0, 0), (1, 1)])
def test_incomplete_mirror_export_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, documents: int, status: int
) -> None:
    builder = make_builder(tmp_path)
    monkeypatch.setattr(subprocess, "Popen", fake_dump(documents, status))
    with builder.log, pytest.raises((ValueError, RuntimeError), match="export"):
        builder.dump_mirror("source", "smaug", MIRROR, tmp_path / "mongo.archive.xz")


def test_result_export_excludes_personal_and_operational_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder = make_builder(tmp_path)
    stream = Mock()
    monkeypatch.setattr(builder, "stream", stream)
    with builder.log:
        builder.dump_results("pg", tmp_path / "postgres.dump")
    command = stream.call_args.args[0]
    # Selecting the schema would add a CREATE that every new database rejects.
    assert not any(option.startswith("--schema") for option in command)
    for table in snapshot.EMPTY_TABLES:
        assert f"--exclude-table-data=public.{table}" in command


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


def inspect_archives(
    builder: Any, monkeypatch: pytest.MonkeyPatch, archives: list[dict[str, object]]
) -> Any:
    counts = dict.fromkeys(snapshot.MONGO_COLLECTIONS, 1)
    hashes = dict.fromkeys(snapshot.MONGO_COLLECTIONS[:3], "a" * 32)
    monkeypatch.setattr(
        builder, "mongo", Mock(side_effect=[8, archives, counts, hashes])
    )
    with builder.log:
        return builder.inspect_mirror("source", "smaug")


def test_mirror_selects_the_revisions_the_analysis_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = inspect_archives(
        make_builder(tmp_path),
        monkeypatch,
        [
            source_archive("old", 2026),
            source_archive("last-year", 2025),
            source_archive("new", 2026),
            source_archive("adjusted", 2026, price_basis="adjusted"),
            source_archive("fca", 2026, dataset="FCA", price_basis=None),
        ],
    )
    selected = [archive["artifact_id"] for archive in mirror.archives]
    assert selected == ["last-year", "new", "fca"]
    assert set(mirror.hashes) == set(snapshot.MONGO_COLLECTIONS)


@pytest.mark.parametrize(
    ("archives", "message"),
    [
        ([], "No admitted source"),
        (
            [source_archive("x", 2026, source_url="https://example.com/x.zip")],
            "Unadmitted source",
        ),
    ],
)
def test_mirror_without_admitted_sources_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archives: list[dict[str, object]],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        inspect_archives(make_builder(tmp_path), monkeypatch, archives)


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
    output = tmp_path / "snapshots" / "new"
    work = output.with_name("new-work")
    builder = Mock(spec=snapshot.Builder, work=work)
    builder.resources.return_value = nullcontext()
    builder.inspect_mirror.return_value = MIRROR
    builder.fingerprint.return_value = MIRROR.state
    builder.postgres.side_effect = lambda name: name + "-pg"
    builder.inspect_results.side_effect = lambda _: snapshot.Results(
        hashes={"ticker_analysis": "d" * 64},
        coverage={"ticker_analysis": 1},
        dates={"last_analysis_period": "2026-01-01"},
    )
    builder.image.return_value = "sha256:" + "a" * 64

    def command(args: list[str], env: dict[str, str], log: str) -> None:
        (work / log).write_text("diagnostic")
        if log == "analysis.log":
            (work / "analysis.contract.jsonl").write_text("large export")
            keys = (
                "scope",
                "contract_sha256",
                "domain_sha256",
                "coverage",
                "excluded_fields",
            )
            report = dict.fromkeys(keys) | {
                "as_of": args[args.index("--as-of") + 1],
                "exit_status": 0,
                "verification_failures": [],
            }
            (work / "analysis.json").write_text(json.dumps(report))

    builder.command.side_effect = command
    builder.dump_results.side_effect = lambda _, path: path.write_bytes(b"results")
    builder.dump_mirror.side_effect = lambda *args: args[-1].write_bytes(b"mirror")
    monkeypatch.setattr(snapshot, "Builder", Mock(return_value=builder))
    args = Namespace(
        source_container="mirror", source_database="smaug", output=output, as_of=None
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
    builder.environment.assert_called_once_with("mirror", "smaug", "build-pg")
    assert builder.restore_results.call_args.args[0] == "restore-pg"


@pytest.mark.parametrize(
    "failure", ["restore", "doctor", "size", "concurrent ingestion", "interruption"]
)
def test_failed_certification_keeps_logs_without_a_candidate(
    certification: tuple[Namespace, Mock],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    args, builder = certification
    error: type[BaseException] = ValueError
    if failure == "restore":
        good = builder.inspect_results.side_effect("build-pg")
        changed = snapshot.Results(good.hashes, {"ticker_analysis": 2}, good.dates)
        builder.inspect_results.side_effect = [good, changed]
    elif failure == "doctor":
        error = subprocess.CalledProcessError
        succeed = builder.command.side_effect

        def command(args: list[str], env: dict[str, str], log: str) -> None:
            succeed(args, env, log)
            if log == "doctor.log":
                raise subprocess.CalledProcessError(1, "doctor")

        builder.command.side_effect = command
    elif failure == "size":
        monkeypatch.setattr(snapshot, "RELEASE_ASSET_LIMIT", 1)
    elif failure == "concurrent ingestion":
        builder.fingerprint.return_value = {"raw_ingestions": "changed"}
    else:
        error = KeyboardInterrupt
        builder.dump_mirror.side_effect = error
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
    builder.inspect_mirror.assert_not_called()


def test_certify_requires_an_unambiguous_financial_clock(
    certification: tuple[Namespace, Mock],
) -> None:
    args, builder = certification
    args.as_of = "2026-12-28T10:00:00"
    with pytest.raises(ValueError, match="timezone"):
        snapshot.certify(args)
    builder.inspect_mirror.assert_not_called()
