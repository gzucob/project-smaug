"""Opt-in export regression using private, disposable Docker fixtures."""

import hashlib
import json
import lzma
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.mark.skipif(
    os.environ.get("SMAUG_TEST_DIRECT_EXPORT") != "1",
    reason="requires local mongo:8 and postgres:17 images",
)
def test_direct_export_with_isolated_databases(tmp_path: Path) -> None:
    prefix = f"smaug-export-{uuid4().hex[:10]}"
    mongo, pg = prefix + "-mongo", prefix + "-pg"
    owned: list[str] = []

    def docker(*args: str) -> str:
        return subprocess.check_output(["docker", *args], text=True, timeout=60).strip()

    def snapshot(*args: str) -> str:
        return subprocess.check_output(
            [sys.executable, "scripts/distribution_snapshot.py", *args],
            text=True,
            timeout=120,
        ).strip()

    def sql(statement: str) -> str:
        return docker(
            "exec",
            pg,
            "psql",
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "smaug",
            "-d",
            "smaug",
            "-c",
            statement,
        )

    try:
        for name, image, options in (
            (
                mongo,
                "mongo:8",
                [
                    "--tmpfs",
                    "/data/db",
                    "--tmpfs",
                    "/data/configdb",
                    "--health-cmd",
                    "mongosh --quiet --eval 'db.adminCommand({ping:1})'",
                ],
            ),
            (
                pg,
                "postgres:17",
                [
                    "--tmpfs",
                    "/var/lib/postgresql/data",
                    "-e",
                    "POSTGRES_USER=smaug",
                    "-e",
                    "POSTGRES_PASSWORD=smaug",
                    "--health-cmd",
                    "pg_isready -U smaug -h 127.0.0.1",
                ],
            ),
        ):
            owned.append(
                docker(
                    "run",
                    "-d",
                    "--pull=never",
                    "--network",
                    "none",
                    "--name",
                    name,
                    "--health-interval=1s",
                    "--health-retries=25",
                    "--log-driver=none",
                    *options,
                    image,
                )
            )
        for name in owned:
            docker(
                "exec",
                name,
                "sh",
                "-ec",
                "if command -v pg_isready >/dev/null; then "
                "until pg_isready -U smaug -h 127.0.0.1; do sleep 1; done; "
                "else until mongosh --quiet --eval 'db.adminCommand({ping:1})'; "
                "do sleep 1; done; fi",
            )
        docker(
            "exec",
            mongo,
            "mongosh",
            "--quiet",
            "smaug",
            "--eval",
            """
            db.raw_ingestions.insertOne({source:'cvm', request:{}});
            db.ingestion_validations.insertOne({approval_note:null});
            db.source_input_archives.insertOne({
                dataset:'COTAHIST', parser_version:'source-inputs-v1',
                source_url:'https://bvmf.bmfbovespa.com.br/fixture',
                validation:'zip-crc-and-lossless-row-layout-v1'
            });
            db.source_input_rows.insertOne({ordinal:1});
            db.ingestion_runs.insertOne({marker:'PRIVATE_MONGO'});
        """,
        )
        sql("""
            CREATE TABLE alembic_version AS SELECT '0050'::text AS version_num;
            CREATE TABLE ticker_analysis AS SELECT 1 AS id, 'TEST3' AS ticker,
                'last_traded_price_v1' AS calculation_contract_version,
                CURRENT_DATE AS reference_date, CURRENT_DATE AS price_source_session;
            CREATE TABLE analysis_outcomes AS SELECT 1 AS id,'ok' AS status;
            CREATE TABLE price_histories AS SELECT 1 AS id;
            CREATE TABLE ticker_sections AS SELECT 'TEST3' AS ticker, section
                FROM (VALUES ('dividends'), ('shareholders')) t(section);
            CREATE TABLE portfolio AS SELECT 'PRIVATE' AS ticker;
            CREATE TABLE ui_data_revision AS SELECT 3 AS id;
            CREATE TABLE refresh_checkpoint AS SELECT 1 AS id;
            CREATE TABLE price_refresh_status AS SELECT 'running' AS status;
        """)
        sources = ["--mongo", mongo, "--postgres", pg]
        approval = json.loads(snapshot("inventory", *sources))
        docker(
            "exec",
            mongo,
            "mongosh",
            "--quiet",
            "smaug",
            "--eval",
            "db.future_private.insertOne({marker:'PRIVATE_MONGO'})",
        )
        approval.update(status="approved", approved_at="2026-12-25T10:00:00Z")
        record = tmp_path / "approved.json"
        record.write_bytes(json.dumps(approval).encode())
        output = tmp_path / "pair"
        options = [
            *sources,
            "--approval",
            str(record),
            "--approval-sha256",
            hashlib.sha256(record.read_bytes()).hexdigest(),
            "--output",
        ]
        snapshot("export", *options, str(output))
        assert snapshot("verify", str(output)) == approval["data_revision"]
        archive = lzma.decompress((output / "mongo.archive.xz").read_bytes())
        public = {
            "raw_ingestions",
            "ingestion_validations",
            "source_input_archives",
            "source_input_rows",
        }
        manifest = json.loads((output / "manifest.json").read_bytes())
        assert set(manifest["mongo_hashes"]) == public
        assert all(name.encode() in archive for name in public)
        for marker in (b"ingestion_runs", b"future_private", b"PRIVATE_MONGO"):
            assert marker not in archive
        assert (
            docker(
                "exec",
                mongo,
                "mongosh",
                "--quiet",
                "smaug",
                "--eval",
                "print(db.ingestion_runs.countDocuments()+db.future_private.countDocuments())",
            )
            == "2"
        )
        # Read only the archive catalog. No target connection or import.
        with (output / "postgres.dump").open("rb") as dump:
            catalog = subprocess.check_output(
                ["docker", "exec", "-i", pg, "pg_restore", "--list"],
                stdin=dump,
                timeout=15,
                text=True,
            )
        assert "TABLE DATA public ticker_analysis " in catalog
        for name in (
            "portfolio",
            "price_refresh_status",
            "ui_data_revision",
            "refresh_checkpoint",
        ):
            assert f"TABLE DATA public {name} " not in catalog
        sql("INSERT INTO price_histories VALUES (2)")
        with pytest.raises(subprocess.CalledProcessError):
            snapshot("export", *options, str(tmp_path / "mismatch"))
        assert not (tmp_path / "mismatch").exists()
        assert snapshot("verify", str(output)) == approval["data_revision"]
        assert sql("SELECT ticker FROM portfolio") == "PRIVATE"
        assert sql("SHOW default_transaction_read_only") == "off"
        assert (
            docker(
                "exec",
                mongo,
                "mongosh",
                "--quiet",
                "--eval",
                "print(Boolean(db.currentOp().fsyncLock))",
            )
            == "false"
        )
    finally:
        if owned:
            docker("rm", "-fv", *owned)
