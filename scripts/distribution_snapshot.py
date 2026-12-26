"""Export approved snapshots or explicitly run offline qualification.

Export reads an approved pair under temporary write locks.
Only the separate qualification commands build or restore databases.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.script import ScriptDirectory

from smaug.analysis.domain.indicators import CALCULATION_CONTRACT_VERSION
from smaug.shared.snapshot_contract import (
    PACKAGE_OVERHEAD_BYTES,
    PAYLOAD_NAMES,
    Approval,
    Compatibility,
    Manifest,
    Payload,
    check_compatibility,
    check_payload,
    compress_archive,
    digest_file,
    extract_archive,
    read_manifest,
    require_validated,
    verify_manifest,
    verify_payloads,
    verify_postgres_payload,
)

if not __package__ and __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.code_digest import code_digest  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
# Required by the Mongo-only readers, including durable acceptance decisions.
MONGO_COLLECTIONS = (
    "raw_ingestions",
    "ingestion_validations",
    "source_input_archives",
    "source_input_rows",
)
SQL_TABLE_ORDER = {
    "ticker_analysis": "id",
    "analysis_outcomes": "id",
    "price_histories": "id",
    "ticker_sections": "section, ticker",
}
MISSING_TICKER_SECTIONS_SQL = """
SELECT count(*) FROM (
    SELECT ticker, section
    FROM (SELECT DISTINCT ticker FROM ticker_analysis) analyzed
    CROSS JOIN (VALUES ('dividends'), ('shareholders')) expected(section)
    EXCEPT SELECT ticker, section FROM ticker_sections
) missing
"""
EMPTY_TABLES = (
    "portfolio",
    "price_refresh_status",
    "ui_data_revision",
    "refresh_checkpoint",
)


def compatibility() -> Compatibility:
    revision = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    return Compatibility(
        code_commit=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        code_sha256=code_digest(),
        alembic_revision=str(revision.get_current_head()),
        calculation_contract=CALCULATION_CONTRACT_VERSION,
    )


def frozen_mongo_archive(directory: Path) -> Path:
    """Check a certified input mirror without requiring its old SQL or runtime."""
    manifest = Manifest.model_validate_json((directory / "manifest.json").read_bytes())
    if manifest.format_version not in (1, 2):
        raise ValueError("Unsupported source snapshot format")
    expected = compatibility()
    if (
        manifest.compatibility.source_parser != expected.source_parser
        or manifest.compatibility.mongo_major != expected.mongo_major
    ):
        raise ValueError("Source snapshot is incompatible with the Mongo mirror")
    require_validated(manifest)
    if [payload.name for payload in manifest.payloads] != list(PAYLOAD_NAMES):
        raise ValueError("Unexpected source snapshot payload names")
    return check_payload(directory, manifest.payloads[0])


def public_validation(report: dict[str, Any]) -> dict[str, Any]:
    """Keep calculation evidence in the payload and host measurements in reports."""
    return {
        key: report[key]
        for key in (
            "as_of",
            "scope",
            "exit_status",
            "contract_sha256",
            "domain_sha256",
            "coverage",
            "excluded_fields",
            "verification_failures",
        )
    }


class Builder:
    def __init__(self, work: Path) -> None:
        self.work = work
        self.prefix = "smaug-snapshot-" + uuid.uuid4().hex[:10]
        self.network = self.prefix
        self.containers: list[str] = []
        self.log = (work / "build.log").open("ab", buffering=0)

    def run(self, command: list[str], *, env: dict[str, str] | None = None) -> str:
        result = subprocess.run(
            command,
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=self.log,
            check=True,
            text=True,
        )
        return result.stdout.strip()

    def stream(self, command: list[str], path: Path, *, restore: bool = False) -> None:
        with path.open("rb" if restore else "wb") as stream:
            subprocess.run(
                command,
                cwd=ROOT,
                check=True,
                stderr=self.log,
                stdin=stream if restore else subprocess.DEVNULL,
                stdout=self.log if restore else stream,
            )

    # mongosh returns untyped BSON-derived source and server metadata.
    def mongo(self, container: str, javascript: str, database: str = "smaug") -> Any:
        # mongosh JSON serialization is used only for small metadata, never dumps.
        output = self.run(
            [
                "docker",
                "exec",
                container,
                "mongosh",
                "--quiet",
                database,
                "--eval",
                f"JSON.stringify((()=>{{{javascript}}})())",
            ]
        )
        return json.loads(output)

    def sql(self, container: str, statement: str) -> str:
        return self.run(
            [
                "docker",
                "exec",
                container,
                "psql",
                "-X",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "smaug",
                "-d",
                "smaug",
                "-Atc",
                statement,
            ]
        )

    @contextmanager
    def resources(self) -> Iterator[None]:
        self.run(["docker", "network", "create", "--internal", self.network])
        try:
            yield
        finally:
            for name in reversed(self.containers):
                self.run(["docker", "rm", "-f", "-v", name])
            self.run(["docker", "network", "rm", self.network])
            self.log.close()

    def retire(self, *names: str) -> None:
        for name in names:
            self.run(["docker", "rm", "-f", "-v", name])
            self.containers.remove(name)

    def disk_bytes(self, container: str, path: str) -> int:
        # PostgreSQL renames/removes relation files during restore. Retry a
        # racing directory walk; persistent sampling failures still fail the gate.
        for attempt in range(3):
            try:
                return int(
                    self.run(
                        [
                            "docker",
                            "exec",
                            container,
                            "du",
                            "-s",
                            "-B1",
                            path,
                        ]
                    ).split()[0]
                )
            except subprocess.CalledProcessError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
        raise AssertionError("unreachable disk sample")

    def databases(self, suffix: str) -> tuple[str, str, dict[str, str]]:
        mongo, postgres = f"{self.prefix}-{suffix}-mongo", f"{self.prefix}-{suffix}-pg"
        for name, image, extra in (
            (mongo, "mongo:8", []),
            (
                postgres,
                "postgres:17",
                [
                    "-e",
                    "POSTGRES_USER=smaug",
                    "-e",
                    "POSTGRES_PASSWORD=smaug",
                    "-e",
                    "POSTGRES_DB=smaug",
                ],
            ),
        ):
            self.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "--network",
                    self.network,
                    *extra,
                    image,
                    *(["--wiredTigerCacheSizeGB", "2"] if name == mongo else []),
                ]
            )
            self.containers.append(name)
        for name, check in (
            (mongo, ["mongosh", "--quiet", "--eval", "db.adminCommand({ping:1})"]),
            (postgres, ["pg_isready", "-U", "smaug"]),
        ):
            for _ in range(60):
                try:
                    self.run(["docker", "exec", name, *check])
                    break
                except subprocess.CalledProcessError:
                    time.sleep(1)
            else:
                raise RuntimeError(f"Database not ready: {name}")
        addresses = [self.database_address(name) for name in (mongo, postgres)]
        # Explicit settings prevent a local .env from redirecting a build or
        # introducing machine-dependent cache paths, modules or FCA selection.
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("MONGO_", "POSTGRES_", "CVM_", "B3_", "SMAUG_"))
        }
        env.update(
            MONGO_URI=f"mongodb://{addresses[0]}:27017",
            MONGO_DB="smaug",
            POSTGRES_URI=f"postgresql+asyncpg://smaug:smaug@{addresses[1]}:5432/smaug",
            AUTO_PRICE_REFRESH="false",
            SMAUG_RUNTIME_CONTEXT="development",
            CVM_FCA_YEAR="2026",
            CVM_CACHE_DIR=str(self.work / "absent-cvm"),
            B3_CACHE_DIR=str(self.work / "absent-b3"),
        )
        return mongo, postgres, env

    def database_address(self, name: str) -> str:
        return self.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                name,
            ]
        )

    def clone_public(self, source: str, database: str, target: str) -> None:
        # fsyncLock blocks every writer, including ones outside Smaug. It is
        # always released, and never used on the user's PostgreSQL database.
        self.mongo(source, "return db.adminCommand({fsync:1,lock:true});", database)
        try:
            for collection in MONGO_COLLECTIONS:
                command = [
                    "docker",
                    "exec",
                    source,
                    "mongodump",
                    f"--db={database}",
                    f"--collection={collection}",
                    "--archive",
                    "--gzip",
                ]
                with subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=self.log
                ) as dump:
                    try:
                        subprocess.run(
                            [
                                "docker",
                                "exec",
                                "-i",
                                target,
                                "mongorestore",
                                "--archive",
                                "--gzip",
                                "--stopOnError",
                                f"--nsFrom={database}.*",
                                "--nsTo=smaug.*",
                            ],
                            stdin=dump.stdout,
                            stdout=self.log,
                            stderr=self.log,
                            check=True,
                        )
                    finally:
                        if dump.stdout is not None:
                            dump.stdout.close()
                    if dump.wait() != 0:
                        raise RuntimeError(f"Failed to copy {collection}")
        finally:
            self.mongo(source, "return db.adminCommand({fsyncUnlock:1});", database)
        self.sanitize(target)

    def sanitize(self, mongo: str) -> None:
        # Raw payloads and lossless rows are public CVM/B3 facts, never rewritten.
        # Free-form operator notes and machine-path metadata are not source facts.
        self.mongo(
            mongo,
            """
            db.ingestion_validations.updateMany({}, {$set:{approval_note:null}});
            for (const name of ['raw_ingestions','ingestion_validations']) {
                const ops=[];
                function clean(value) {
                    if (typeof value === 'string' &&
                        /^(\\/|[A-Za-z]:[\\\\/]|file:|\\\\\\\\)/.test(value))
                        return null;
                    if (Array.isArray(value)) return value.map(clean);
                    if (value && typeof value === 'object' &&
                        !(value instanceof Date) && !(value instanceof ObjectId)) {
                        const out={};
                        for (const [key,item] of Object.entries(value)) {
                            if (/path|directory|cache_dir|hostname|username/i.test(key))
                                continue;
                            if (typeof item === 'string' &&
                                /^(\\/|[A-Za-z]:[\\\\/]|file:|\\\\\\\\)/.test(item))
                                continue;
                            out[key]=clean(item);
                        }
                        return out;
                    }
                    return value;
                }
                const fields = name === 'raw_ingestions' ? ['request'] :
                    ['evidence','observations','findings'];
                db[name].find().forEach(doc => {
                    const set={};
                    for (const field of fields) set[field]=clean(doc[field]);
                    ops.push({updateOne:{filter:{_id:doc._id},update:{$set:set}}});
                    if (ops.length === 500) {db[name].bulkWrite(ops);ops.length=0;}
                });
                if (ops.length) db[name].bulkWrite(ops);
            }
            return true;
        """,
        )

    # Server metadata combines counts, BSON hashes and external source documents.
    def inspect(
        self, mongo: str, postgres: str, *, approved: bool = False
    ) -> dict[str, Any]:
        metadata = self.mongo(
            mongo,
            "const approved="
            + json.dumps(approved)
            + ";const names="
            + json.dumps(MONGO_COLLECTIONS)
            + ";"
            + r"""
            const counts=Object.fromEntries(names.map(n=>[n,db[n].countDocuments()]));
            if (names.some(n=>!counts[n])) throw Error('Empty public collection');
            if (db.raw_ingestions.countDocuments({source:{$nin:['cvm','b3']}}))
                throw Error('Non-public source');
            const hashes=db.runCommand({dbHash:1,collections:names});
            if (!hashes.ok) throw Error('dbHash failed');
            const archives=db.source_input_archives.find({}, {_id:0}).sort(
                {dataset:1,year:1,artifact_id:1}).toArray();
            let expected=0;
            for (const a of archives) {
                if (a.parser_version !== 'source-inputs-v1' ||
                    a.validation !== 'zip-crc-and-lossless-row-layout-v1' ||
                    !/^https:\/\/(dados.cvm.gov.br|bvmf.bmfbovespa.com.br)\//.test(
                        a.source_url)) throw Error('Unadmitted source archive');
                if (approved) continue;
                for (const [member,count] of Object.entries(a.member_counts)) {
                    const q={artifact_id:a.artifact_id,parser_version:a.parser_version,
                             member:member};
                    const size=db.source_input_rows.countDocuments(q);
                    const lo=db.source_input_rows.find(q).sort({ordinal:1}).limit(1)
                        .toArray()[0];
                    const hi=db.source_input_rows.find(q).sort({ordinal:-1}).limit(1)
                        .toArray()[0];
                    if (size !== count || (count &&
                        (lo.ordinal !== 1 || hi.ordinal !== count)))
                        throw Error('Incomplete source member');
                    expected+=count;
                }
            }
            if (!approved && expected !== counts.source_input_rows)
                throw Error('Orphan source rows');
            return {coverage:counts,mongo_hashes:hashes.collections,
                    source_archives:archives, mongo_bytes:db.stats().storageSize+
                    db.stats().indexSize};
        """,
        )
        sql_hashes = {}
        for table, order in SQL_TABLE_ORDER.items():
            path = self.work / f"{postgres}-{table}.jsonl"
            self.stream(
                [
                    "docker",
                    "exec",
                    postgres,
                    "psql",
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-U",
                    "smaug",
                    "-d",
                    "smaug",
                    "-c",
                    f"COPY (SELECT row_to_json(t) FROM {table} t "
                    f"ORDER BY {order}) TO STDOUT",
                ],
                path,
            )
            sql_hashes[table] = digest_file(path)
            path.unlink()
            metadata["coverage"][table] = int(
                self.sql(postgres, f"SELECT count(*) FROM {table}")
            )
        self.require_ticker_sections(postgres)
        for table in () if approved else EMPTY_TABLES:
            if int(self.sql(postgres, f"SELECT count(*) FROM {table}")):
                raise ValueError(f"Private/operational state in {table}")
        if int(
            self.sql(
                postgres,
                "SELECT count(*) FROM analysis_outcomes WHERE status = 'error'",
            )
        ):
            raise ValueError("Failed analysis outcomes")
        contracts = self.sql(
            postgres,
            "SELECT DISTINCT calculation_contract_version FROM ticker_analysis",
        )
        if contracts != CALCULATION_CONTRACT_VERSION:
            raise ValueError("Unvalidated calculation contract")
        metadata["sql_hashes"] = sql_hashes
        metadata["postgres_bytes"] = int(
            self.sql(postgres, "SELECT pg_database_size(current_database())")
        )
        metadata["source_dates"] = json.loads(
            self.sql(
                postgres,
                """
            SELECT json_build_object(
                'first_analysis_period', min(reference_date),
                'last_analysis_period', max(reference_date),
                'last_selected_b3_session', max(price_source_session))
            FROM ticker_analysis
        """,
            )
        )
        if not approved:
            metadata["disk_bytes"] = {
                "mongo": self.disk_bytes(mongo, "/data/db"),
                "postgres": self.disk_bytes(postgres, "/var/lib/postgresql/data"),
            }
        metadata["data_revision"] = hashlib.sha256(
            json.dumps([metadata["mongo_hashes"], sql_hashes], sort_keys=True).encode()
        ).hexdigest()
        return dict(metadata)

    def require_ticker_sections(self, postgres: str) -> None:
        """Require both section records for each ticker with a published analysis."""
        missing = self.sql(postgres, MISSING_TICKER_SECTIONS_SQL)
        if missing != "0":
            raise ValueError(f"Missing published ticker sections: {missing}")

    def command(self, args: list[str], env: dict[str, str], log: str) -> None:
        with (self.work / log).open("wb") as stream:
            subprocess.run(
                [sys.executable, *args],
                cwd=ROOT,
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                check=True,
            )

    def offline_checks(self, env: dict[str, str], log: str) -> None:
        self.command([str(Path(__file__)), "check-offline"], env, log)

    @contextmanager
    def frozen_pair(self, mongo: str, postgres: str) -> Iterator[None]:
        """Hold writes on the approved databases only for the export."""
        tables = ", ".join(
            f"public.{name}"
            for name in (*SQL_TABLE_ORDER, *EMPTY_TABLES, "alembic_version")
        )
        # psql rolls back on EOF. Never change database defaults or write rows.
        with subprocess.Popen(
            [
                "docker",
                "exec",
                "-i",
                postgres,
                "psql",
                "-XqAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "smaug",
                "-d",
                "smaug",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            text=True,
        ) as session:
            assert session.stdin is not None
            assert session.stdout is not None
            try:
                session.stdin.write(
                    f"BEGIN; LOCK TABLE {tables} IN SHARE MODE NOWAIT;\n"
                    "SELECT 'locked';\n"
                )
                session.stdin.flush()
                if session.stdout.readline().strip() != "locked":
                    raise ValueError("Could not freeze PostgreSQL writers")
                # mongosh serializes BSON Long as an object with high/low words.
                locked = self.mongo(
                    mongo,
                    "const r=db.adminCommand({fsync:1,lock:true});"
                    "return {ok:r.ok,lockCount:Number(r.lockCount)};",
                )
                if locked.get("ok") != 1:
                    raise ValueError("Could not freeze MongoDB writers")
                try:
                    if locked.get("lockCount") != 1:
                        raise ValueError("MongoDB was already locked")
                    yield
                    if session.poll() is not None:
                        raise RuntimeError("Lost PostgreSQL lock")
                finally:
                    result = self.mongo(
                        mongo,
                        "const r=db.adminCommand({fsyncUnlock:1});"
                        "return {ok:r.ok,lockCount:Number(r.lockCount)};",
                    )
                    if result.get("ok") != 1 or result.get("lockCount") != 0:
                        raise RuntimeError("Check MongoDB lock state")
            finally:
                session.stdin.close()
                session.wait()
            if session.returncode:
                raise RuntimeError("PostgreSQL lock session failed")

    def mongo_exclusions(self, mongo: str) -> list[str]:
        """Require real public collections and exclude every other namespace."""
        names = self.mongo(
            mongo,
            "return db.getCollectionInfos({}, {nameOnly:true})"
            ".map(({name,type})=>[name,type]);",
        )
        collections = {name for name, kind in names if kind == "collection"}
        if not collections.issuperset(MONGO_COLLECTIONS):
            raise ValueError("Missing public MongoDB collection")
        return sorted({name for name, _ in names}.difference(MONGO_COLLECTIONS))

    def check_public_source(self, mongo: str, postgres: str, schema: str) -> None:
        """Check public namespaces and metadata without editing the source."""
        self.mongo_exclusions(mongo)
        if self.mongo(
            mongo,
            r"""
            function privateField(value) {
                if (typeof value === 'string')
                    return /^(\/|[A-Za-z]:[\\/]|file:|\\\\)/.test(value);
                if (!value || typeof value !== 'object') return false;
                return Object.entries(value).some(([key,item]) =>
                    /path|directory|cache_dir|hostname|username/i.test(key) ||
                    privateField(item));
            }
            if (db.ingestion_validations.findOne({approval_note:{$ne:null}}))
                return true;
            for (const doc of db.source_input_archives.find({}, {_id:0}))
                if (privateField(doc)) return true;
            for (const doc of db.ingestion_validations.find())
                if (privateField([doc.evidence,doc.observations,doc.findings]))
                    return true;
            for (const doc of db.raw_ingestions.find({}, {request:1}))
                if (privateField(doc.request)) return true;
            return false;
        """,
        ):
            raise ValueError("Private ingestion metadata in approval database")
        tables = self.sql(
            postgres,
            "SELECT relname FROM pg_class "
            "WHERE relnamespace='public'::regnamespace "
            "AND relkind IN ('r','p','v','m','f')",
        )
        if set(tables.splitlines()) != {
            *SQL_TABLE_ORDER,
            *EMPTY_TABLES,
            "alembic_version",
        }:
            raise ValueError("Unexpected public schema tables")
        if (
            self.sql(postgres, "SELECT version_num FROM public.alembic_version")
            != schema
        ):
            raise ValueError("Unexpected Alembic revision")

    def export(self, mongo: str, postgres: str, output: Path) -> None:
        # The isolated build has no app services. Make both DBs reject writes
        # as well, spanning the entire pair of logical exports.
        self.sql(postgres, "ALTER DATABASE smaug SET default_transaction_read_only=on")
        self.mongo(mongo, "return db.adminCommand({fsync:1,lock:true});")
        try:
            self.dump_pair(mongo, postgres, output)
        finally:
            self.mongo(mongo, "return db.adminCommand({fsyncUnlock:1});")

    def dump_pair(self, mongo: str, postgres: str, output: Path) -> None:
        """Stream both logical dumps while the caller holds a stable revision."""
        # mongodump accepts repeated exclusions for a single database archive.
        # Enumerate again under the write lock, never reuse the inventory list.
        exclusions = self.mongo_exclusions(mongo)
        with subprocess.Popen(
            [
                "docker",
                "exec",
                mongo,
                "mongodump",
                "--db=smaug",
                "--archive",
                *(f"--excludeCollection={name}" for name in exclusions),
            ],
            stdout=subprocess.PIPE,
            stderr=self.log,
        ) as dump:
            assert dump.stdout is not None
            try:
                compress_archive(dump.stdout, output / PAYLOAD_NAMES[0])
            finally:
                dump.stdout.close()
            if dump.wait() != 0:
                raise RuntimeError("Mongo logical export failed")
        self.stream(
            [
                "docker",
                "exec",
                postgres,
                "pg_dump",
                "-U",
                "smaug",
                "-d",
                "smaug",
                "--format=custom",
                "--compress=9",
                "--no-owner",
                "--no-acl",
                "--schema=public",
                "--no-comments",
                *[f"--exclude-table-data=public.{table}" for table in EMPTY_TABLES],
            ],
            output / PAYLOAD_NAMES[1],
        )

    def restore(self, mongo: str, postgres: str, directory: Path) -> dict[str, Any]:
        verify_payloads(directory, compatibility())
        # Fresh containers only: never --drop, --clean or a production URI.
        if self.mongo(mongo, "return db.getCollectionNames();"):
            raise ValueError("Mongo restore target is not empty")
        if self.sql(
            postgres, "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        ):
            raise ValueError("PostgreSQL restore target is not empty")
        started = time.monotonic()
        peak = {"mongo": 0, "postgres": 0}
        stopped = threading.Event()
        errors: list[str] = []

        def sample() -> None:
            while not stopped.is_set():
                try:
                    for name, container, path in (
                        ("mongo", mongo, "/data/db"),
                        ("postgres", postgres, "/var/lib/postgresql/data"),
                    ):
                        peak[name] = max(peak[name], self.disk_bytes(container, path))
                except (OSError, subprocess.SubprocessError) as exc:
                    errors.append(str(exc))
                    return
                stopped.wait(1)

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        try:
            self._import(mongo, postgres, directory)
        finally:
            seconds = time.monotonic() - started
            stopped.set()
            sampler.join()
        if errors:
            raise RuntimeError(f"Disk sampling failed: {errors}")
        for name, container, path in (
            ("mongo", mongo, "/data/db"),
            ("postgres", postgres, "/var/lib/postgresql/data"),
        ):
            peak[name] = max(peak[name], self.disk_bytes(container, path))
        return {
            "seconds": seconds,
            "peak_disk_bytes": peak,
            "disk_sample_interval_seconds": 1,
        }

    def restore_mongo_archive(self, mongo: str, archive: Path) -> None:
        restore_tool = shutil.which("mongorestore")
        command = (
            [restore_tool, "--uri", f"mongodb://{self.database_address(mongo)}:27017"]
            if restore_tool is not None
            else ["docker", "exec", "-i", mongo, "mongorestore"]
        )
        with subprocess.Popen(
            [
                *command,
                "--archive",
                "--stopOnError",
                "--numInsertionWorkersPerCollection=4",
                *(f"--nsInclude=smaug.{name}" for name in MONGO_COLLECTIONS),
            ],
            stdin=subprocess.PIPE,
            stdout=self.log,
            stderr=self.log,
        ) as restore:
            assert restore.stdin is not None
            try:
                extract_archive(archive, restore.stdin)
            finally:
                restore.stdin.close()
            if restore.wait() != 0:
                raise RuntimeError("Mongo logical restore failed")

    def _import(self, mongo: str, postgres: str, directory: Path) -> None:
        self.restore_mongo_archive(mongo, directory / PAYLOAD_NAMES[0])
        self.stream(
            [
                "docker",
                "exec",
                "-i",
                postgres,
                "pg_restore",
                "-U",
                "smaug",
                "-d",
                "smaug",
                "--exit-on-error",
                "--no-owner",
                "--no-acl",
            ],
            directory / PAYLOAD_NAMES[1],
            restore=True,
        )


def check_offline(*, histories: bool = False) -> None:
    # Reuse the phase-4 boundary guard. No financial files or external network
    # are available to doctor, identity selection or the read repositories.
    from scripts.profile_analysis import deny_sources

    from smaug.entrypoints import cli

    with ExitStack() as stack:
        deny_sources(stack)
        if histories:
            status = asyncio.run(
                cli._run_analyze(
                    (),
                    whole_exchange=True,
                    price_history_since=2010,
                )
            )
        else:
            status = asyncio.run(cli._run_doctor((), whole_exchange=True))
        if status:
            raise SystemExit(status)


def build(args: argparse.Namespace) -> None:
    as_of = datetime.fromisoformat(args.as_of)
    if as_of.tzinfo is None:
        raise ValueError("--as-of must include a timezone")
    if args.source_container and not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.source_container
    ):
        raise ValueError("Invalid source container")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.source_database):
        raise ValueError("Invalid source database")
    archive = (
        frozen_mongo_archive(args.source_snapshot)
        if args.source_snapshot is not None
        else None
    )
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    work = output.parent / (output.name + "-validation")
    work.mkdir(exist_ok=False)
    builder = Builder(work)
    with builder.resources():
        mongo, postgres, env = builder.databases("build")
        if archive is not None:
            print("Restoring frozen source directly into the build MongoDB", flush=True)
            builder.restore_mongo_archive(mongo, archive)
            builder.sanitize(mongo)
        else:
            print("Copying public source collections into clean databases", flush=True)
            builder.clone_public(args.source_container, args.source_database, mongo)
        builder.command(["-m", "alembic", "upgrade", "head"], env, "migrations.log")
        print("Computing the complete universe offline", flush=True)
        builder.command(
            [
                "scripts/profile_analysis.py",
                "--isolated",
                "--as-of",
                args.as_of,
                "--output",
                str(work / "analysis.json"),
            ],
            env,
            "analysis.log",
        )
        # Daily series are a separate CLI calculation, also using only MongoDB.
        builder.command(
            [
                str(Path(__file__)),
                "prepare-histories",
            ],
            env,
            "price-histories.log",
        )
        builder.offline_checks(env, "doctor-build.log")
        # Empty machine-specific generations; the installer initializes its own.
        builder.sql(postgres, "TRUNCATE ui_data_revision")
        for name in builder.mongo(mongo, "return db.getCollectionNames();"):
            if name not in MONGO_COLLECTIONS:
                if builder.mongo(mongo, f"return db['{name}'].countDocuments();"):
                    raise ValueError(f"Operational Mongo state: {name}")
                builder.mongo(mongo, f"return db['{name}'].drop();")
        print("Validating and exporting logical dumps", flush=True)
        before = builder.inspect(mongo, postgres)
        builder.export(mongo, postgres, output)
        analysis = json.loads((work / "analysis.json").read_text())
        if analysis["exit_status"] or analysis["verification_failures"]:
            raise ValueError("Analysis validation failed")
        payloads = [
            Payload(
                name=name,
                size_bytes=(output / name).stat().st_size,
                sha256=digest_file(output / name),
            )
            for name in PAYLOAD_NAMES
        ]
        images = {
            name: builder.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{.Image}}",
                    container,
                ]
            )
            for name, container in (("mongo", mongo), ("postgres", postgres))
        }
        manifest = Manifest(
            format_version=1,
            created_at=datetime.now(UTC).isoformat(),
            compatibility=compatibility(),
            data_revision=before["data_revision"],
            source_archives=before["source_archives"],
            source_dates=before["source_dates"],
            coverage=before["coverage"],
            mongo_hashes=before["mongo_hashes"],
            sql_hashes=before["sql_hashes"],
            validation={
                "analysis": public_validation(analysis),
                "doctor_exit_status": 0,
                "restore_verified": False,
                "database_images": images,
                "build_disk_bytes": before["disk_bytes"],
                "build_storage_bytes": {
                    "mongo": before["mongo_bytes"],
                    "postgres": before["postgres_bytes"],
                },
            },
            payloads=payloads,
            native_size_budget_bytes=payloads[1].size_bytes + PACKAGE_OVERHEAD_BYTES,
        )
        manifest_path = output / "manifest.json"
        manifest_path.write_text(manifest.model_dump_json(indent=2) + "\n")
        verify_payloads(output, compatibility())
        builder.retire(mongo, postgres)
        complete_validation(builder, output, manifest)


def complete_validation(builder: Builder, output: Path, manifest: Manifest) -> None:
    manifest_path = output / "manifest.json"
    (builder.work / "reference.json").write_text(
        json.dumps(public_validation(manifest.validation["analysis"]), indent=2) + "\n"
    )
    restored_mongo, restored_pg, restored_env = builder.databases("restore")
    print("Restoring into empty databases and comparing all public data", flush=True)
    restored = builder.restore(restored_mongo, restored_pg, output)
    after = builder.inspect(restored_mongo, restored_pg)
    for key in ("coverage", "mongo_hashes", "sql_hashes", "data_revision"):
        if getattr(manifest, key) != after[key]:
            raise ValueError(f"Restore mismatch: {key}")
    builder.offline_checks(restored_env, "doctor-restored.log")
    # Full recomputation proves that restored results have no financial-file
    # dependency; a third empty SQL database is used by the phase-4 profiler.
    builder.sql(restored_pg, "CREATE DATABASE recomputed TEMPLATE template0")
    recompute_env = dict(restored_env)
    recompute_env["POSTGRES_URI"] = (
        restored_env["POSTGRES_URI"].rsplit("/", 1)[0] + "/recomputed"
    )
    builder.command(
        ["-m", "alembic", "upgrade", "head"],
        recompute_env,
        "recompute-migrations.log",
    )
    builder.command(
        [
            "scripts/profile_analysis.py",
            "--isolated",
            "--as-of",
            str(manifest.validation["analysis"]["as_of"]),
            "--reference",
            str(builder.work / "reference.json"),
            "--output",
            str(builder.work / "recomputed.json"),
        ],
        recompute_env,
        "recomputed.log",
    )
    manifest.validation.update(
        restore_verified=True,
        restored_offline_doctor_exit_status=0,
        restored_offline_recomputation_equivalent=True,
        import_measurement=restored,
        restored_disk_bytes=after["disk_bytes"],
        restored_storage_bytes={
            "mongo": after["mongo_bytes"],
            "postgres": after["postgres_bytes"],
        },
    )
    manifest_path.write_text(manifest.model_dump_json(indent=2) + "\n")
    verify_payloads(output, compatibility())
    print(manifest_path, flush=True)


def validate_candidate(directory: Path, work: Path) -> None:
    manifest = verify_payloads(directory, compatibility())
    if manifest.format_version != 1:
        raise ValueError("Only qualification candidates support full validation")
    if manifest.validation.get("doctor_exit_status") != 0:
        raise ValueError("Candidate lacks a successful construction diagnostic")
    work.mkdir(parents=True, exist_ok=False)
    builder = Builder(work.resolve())
    with builder.resources():
        complete_validation(builder, directory.resolve(), manifest)


def approval_sources(args: argparse.Namespace) -> tuple[str, str]:
    """Require explicit, distinct Docker targets for the approval environment."""
    mongo, postgres = args.mongo, args.postgres
    if mongo == postgres or any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value)
        for value in (mongo, postgres)
    ):
        raise ValueError("Expected two distinct approval container names")
    return mongo, postgres


def database_images(builder: Builder, mongo: str, postgres: str) -> dict[str, str]:
    """Pin the database images used by the approved pair."""
    return {
        name: builder.run(["docker", "inspect", "--format", "{{.Image}}", container])
        for name, container in (("mongo", mongo), ("postgres", postgres))
    }


def inventory_approval(args: argparse.Namespace) -> None:
    """Describe an upstream candidate without granting approval or exporting files."""
    mongo, postgres = approval_sources(args)
    contract = compatibility()
    with tempfile.TemporaryDirectory() as scratch:
        builder = Builder(Path(scratch))
        with builder.log:
            builder.check_public_source(mongo, postgres, contract.alembic_revision)
            inventory = builder.inspect(mongo, postgres, approved=True)
            print(
                json.dumps(
                    {
                        "status": "pending",
                        "approved_at": None,
                        "compatibility": contract.model_dump(),
                        "database_images": database_images(builder, mongo, postgres),
                        "data_revision": inventory["data_revision"],
                    },
                    indent=2,
                )
            )


def export_approved(args: argparse.Namespace) -> None:
    """Export one approved pair without preparing or restoring any databases."""
    raw = args.approval.read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.approval_sha256:
        raise ValueError("Approval differs from the trusted digest")
    approval = Approval.model_validate_json(raw)
    expected = compatibility()
    check_compatibility(approval.compatibility, expected)
    mongo, postgres = approval_sources(args)
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        work = Path(scratch)
        stage = work / "pair"
        stage.mkdir()
        builder = Builder(work)
        with builder.log:
            images = database_images(builder, mongo, postgres)
            if images != approval.database_images:
                raise ValueError("Unapproved database images")
            with builder.frozen_pair(mongo, postgres):
                builder.check_public_source(mongo, postgres, expected.alembic_revision)
                inventory = builder.inspect(mongo, postgres, approved=True)
                if inventory["data_revision"] != approval.data_revision:
                    raise ValueError("Live pair differs from the approved revision")
                builder.dump_pair(mongo, postgres, stage)
        payloads = [
            Payload(
                name=name,
                size_bytes=(stage / name).stat().st_size,
                sha256=digest_file(stage / name),
            )
            for name in PAYLOAD_NAMES
        ]
        manifest = Manifest(
            format_version=2,
            created_at=datetime.now(UTC).isoformat(),
            compatibility=approval.compatibility,
            data_revision=approval.data_revision,
            source_archives=inventory["source_archives"],
            source_dates=inventory["source_dates"],
            coverage=inventory["coverage"],
            mongo_hashes=inventory["mongo_hashes"],
            sql_hashes=inventory["sql_hashes"],
            validation={
                "database_images": images,
                "approval": approval.model_dump(),
                "approval_sha256": hashlib.sha256(
                    approval.model_dump_json().encode()
                ).hexdigest(),
            },
            payloads=payloads,
            native_size_budget_bytes=payloads[1].size_bytes + PACKAGE_OVERHEAD_BYTES,
        )
        (stage / "manifest.json").write_bytes(
            manifest.model_dump_json(indent=2).encode()
        )
        require_validated(read_manifest(stage, expected))
        stage.rename(output)
    print(output / "manifest.json")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inventory = commands.add_parser(
        "inventory", help="Describe a pending revision for upstream review"
    )
    inventory.add_argument("--mongo", required=True)
    inventory.add_argument("--postgres", required=True)
    export = commands.add_parser("export", help="Export an approved pair")
    export.add_argument("--mongo", required=True)
    export.add_argument("--postgres", required=True)
    export.add_argument("--approval", type=Path, required=True)
    export.add_argument("--approval-sha256", required=True)
    export.add_argument("--output", type=Path, required=True)
    create = commands.add_parser("build", help="Full qualification with recomputation")
    source = create.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-container")
    source.add_argument(
        "--source-snapshot",
        type=Path,
        help="Restore the MongoDB archive from a previously certified directory",
    )
    create.add_argument("--source-database", default="smaug")
    create.add_argument("--output", type=Path, required=True)
    create.add_argument("--as-of", required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("directory", type=Path)
    for name in ("verify-postgres", "verify-manifest"):
        pinned = commands.add_parser(name)
        pinned.add_argument("directory", type=Path)
        pinned.add_argument("--manifest-sha256", required=True)
    validate = commands.add_parser(
        "validate", help="Restore and recompute a qualification candidate"
    )
    validate.add_argument("directory", type=Path)
    validate.add_argument("--work", type=Path, required=True)
    commands.add_parser("check-offline")
    commands.add_parser("prepare-histories")
    args = parser.parse_args()
    if args.command == "inventory":
        inventory_approval(args)
    elif args.command == "export":
        export_approved(args)
    elif args.command == "build":
        build(args)
    elif args.command == "validate":
        validate_candidate(args.directory, args.work)
    elif args.command in ("verify-postgres", "verify-manifest"):
        verifier = (
            verify_postgres_payload
            if args.command == "verify-postgres"
            else verify_manifest
        )
        result = verifier(args.directory, compatibility(), args.manifest_sha256)
        print(result.data_revision)
    elif args.command == "verify":
        result = verify_payloads(args.directory, compatibility())
        require_validated(result)
        print(result.data_revision)
    else:
        check_offline(histories=args.command == "prepare-histories")


if __name__ == "__main__":
    main()
