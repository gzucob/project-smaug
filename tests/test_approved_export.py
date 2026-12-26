"""Direct export uses the approved public pair without creating databases."""

import hashlib
import json
import subprocess
from argparse import Namespace
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from scripts import distribution_snapshot as export

from smaug.shared.snapshot_contract import (
    PAYLOAD_NAMES,
    Approval,
    Compatibility,
    require_validated,
    verify_payloads,
)


@pytest.fixture
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Namespace, Mock]:
    contract = Compatibility(
        code_commit="a" * 40,
        code_sha256="b" * 64,
        alembic_revision="0050",
        calculation_contract="last_traded_price_v1",
    )
    monkeypatch.setattr(export, "compatibility", lambda: contract)
    images = {"mongo": "sha256:" + "a" * 64, "postgres": "sha256:" + "b" * 64}
    mongo = dict.fromkeys(export.MONGO_COLLECTIONS, "c" * 32)
    sql = dict.fromkeys(export.SQL_TABLE_ORDER, "d" * 64)
    revision = hashlib.sha256(
        json.dumps([mongo, sql], sort_keys=True).encode()
    ).hexdigest()
    approval = Approval(
        status="approved",
        data_revision=revision,
        compatibility=contract,
        approved_at="2026-12-25T10:00:00Z",
        database_images=images,
    )
    source = tmp_path / "approved.json"
    source.write_bytes(approval.model_dump_json().encode())
    args = Namespace(
        approval=source,
        approval_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        mongo="approved-mongo",
        postgres="approved-pg",
        output=tmp_path / "out",
    )
    builder = Mock(spec=export.Builder)
    builder.log = nullcontext()
    builder.frozen_pair.return_value = nullcontext()
    builder.run.side_effect = list(images.values())
    builder.inspect.return_value = {
        "data_revision": revision,
        "mongo_hashes": mongo,
        "sql_hashes": sql,
        "coverage": dict.fromkeys([*mongo, *sql], 1),
        "source_dates": {"last_analysis_period": "2026-01-01"},
        "source_archives": [{"dataset": "COTAHIST"}],
    }

    def dump(mongo: str, postgres: str, stage: Path) -> None:
        assert (mongo, postgres) == (args.mongo, args.postgres)
        for name in PAYLOAD_NAMES:
            (stage / name).write_bytes(name.encode())

    builder.dump_pair.side_effect = dump
    monkeypatch.setattr(export, "Builder", Mock(return_value=builder))
    return args, builder


def test_export_binds_approval_and_both_files(pair: tuple[Namespace, Mock]) -> None:
    args, builder = pair
    export.export_approved(args)
    manifest = verify_payloads(args.output, export.compatibility())
    require_validated(manifest)
    assert manifest.format_version == 2
    assert manifest.validation["approval_sha256"] == args.approval_sha256
    assert "restore_verified" not in manifest.validation
    builder.check_public_source.assert_called_once_with(
        args.mongo, args.postgres, "0050"
    )


@pytest.mark.parametrize("failure", ["pin", "revision", "interruption", "existing"])
def test_failed_export_preserves_previous_pair(
    pair: tuple[Namespace, Mock], failure: str
) -> None:
    args, builder = pair
    if failure == "pin":
        args.approval_sha256 = "0" * 64
    if failure == "revision":
        builder.inspect.return_value["data_revision"] = "f" * 64
    if failure == "interruption":
        builder.dump_pair.side_effect = KeyboardInterrupt
    if failure == "existing":
        args.output.mkdir()
        (args.output / "manifest.json").write_text("original")
    errors = {"interruption": KeyboardInterrupt, "existing": FileExistsError}
    with pytest.raises(errors.get(failure, ValueError)):
        export.export_approved(args)
    if failure == "existing":
        assert (args.output / "manifest.json").read_text() == "original"
    else:
        assert list(args.output.parent.iterdir()) == [args.approval]


def test_rejects_private_mongo_metadata_without_sanitizing_source(
    tmp_path: Path,
) -> None:
    builder = export.Builder(tmp_path)
    with builder.log, pytest.MonkeyPatch.context() as patch:
        names = [(name, "collection") for name in export.MONGO_COLLECTIONS]
        mongo = Mock(side_effect=[names, True])
        patch.setattr(builder, "mongo", mongo)
        with pytest.raises(ValueError, match="Private ingestion"):
            builder.check_public_source("mongo", "postgres", "0050")
        assert "updateMany" not in mongo.call_args.args[1]


@pytest.mark.parametrize("replacement", [[], [("raw_ingestions", "view")]])
def test_missing_public_collection_stops_dump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: list[tuple[str, str]]
) -> None:
    builder = export.Builder(tmp_path)
    names = [
        (n, "collection") for n in export.MONGO_COLLECTIONS if n != "raw_ingestions"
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
    builder = export.Builder(tmp_path)
    stream = Mock()
    process = Mock(stdout=BytesIO(b"public"), wait=Mock(return_value=0))
    popen = Mock(return_value=nullcontext(process))
    monkeypatch.setattr(subprocess, "Popen", popen)
    names = [(n, "collection") for n in export.MONGO_COLLECTIONS]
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
    for table in export.EMPTY_TABLES:
        assert f"--exclude-table-data=public.{table}" in command


def test_export_never_invokes_qualification_or_restore(
    pair: tuple[Namespace, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args, builder = pair
    for name in ("build", "check_offline", "complete_validation", "validate_candidate"):
        monkeypatch.setattr(export, name, Mock(side_effect=AssertionError(name)))
    export.export_approved(args)
    assert [call[0] for call in builder.method_calls] == [
        "run",
        "run",
        "frozen_pair",
        "check_public_source",
        "inspect",
        "dump_pair",
    ]


def test_pending_inventory_cannot_authorize_export(
    pair: tuple[Namespace, Mock],
    capsys: pytest.CaptureFixture[str],
) -> None:
    args, builder = pair
    export.inventory_approval(args)
    record = capsys.readouterr().out
    assert json.loads(record)["status"] == "pending"
    args.approval.write_bytes(record.encode())
    args.approval_sha256 = hashlib.sha256(record.encode()).hexdigest()
    with pytest.raises(ValueError, match="approved"):
        export.export_approved(args)
    builder.dump_pair.assert_not_called()


def test_mixed_pair_and_changed_approval_fail(pair: tuple[Namespace, Mock]) -> None:
    args, _ = pair
    export.export_approved(args)
    manifest = verify_payloads(args.output, export.compatibility())
    manifest.validation["approval"]["data_revision"] = "f" * 64
    with pytest.raises(ValueError, match="approval mismatch"):
        require_validated(manifest)
    (args.output / "postgres.dump").write_bytes(b"other revision")
    with pytest.raises(ValueError, match="Payload"):
        verify_payloads(args.output, export.compatibility())
