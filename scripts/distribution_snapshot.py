"""Certify public snapshots recomputed from the raw mirror.

Certification calculates, exports and restores in disposable databases. It never
reads the PostgreSQL results of the source installation.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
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
    RELEASE_ASSET_LIMIT,
    SNAPSHOT_FORMATS,
    Compatibility,
    Manifest,
    Payload,
    check_payload,
    compress_archive,
    digest_file,
    extract_archive,
    require_validated,
    verify_manifest,
    verify_payloads,
    verify_postgres_payload,
)
from smaug.shared.source_inputs import current_revisions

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
    if manifest.format_version not in SNAPSHOT_FORMATS:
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

    def current_artifacts(self, mongo: str, database: str = "smaug") -> list[str]:
        """Name the source revisions that the analysis readers would select."""
        documents = self.mongo(
            mongo,
            "return db.source_input_archives.find({parser_version:'source-inputs-v1',"
            "validation:'zip-crc-and-lossless-row-layout-v1'},{_id:0})"
            ".sort({observed_at:1,artifact_id:1}).toArray();",
            database,
        )
        artifacts = {r.artifact_id for r in current_revisions(documents).values()}
        if not artifacts:
            raise ValueError("No admitted source revision")
        return sorted(artifacts)

    @contextmanager
    def frozen_mongo(self, mongo: str, database: str) -> Iterator[None]:
        """Block every writer, including those outside Smaug, and always release."""
        # mongosh serializes BSON Long as an object with high/low words.
        locked = self.mongo(
            mongo,
            "const r=db.adminCommand({fsync:1,lock:true});"
            "return {ok:r.ok,lockCount:Number(r.lockCount)};",
            database,
        )
        try:
            if locked["lockCount"] != 1:
                raise ValueError("MongoDB was already locked")
            yield
        finally:
            self.mongo(mongo, "return db.adminCommand({fsyncUnlock:1}).ok;", database)

    def clone_public(self, source: str, database: str, target: str) -> None:
        """Copy the public mirror without superseded source revisions."""
        with self.frozen_mongo(source, database):
            query = json.dumps(
                {"artifact_id": {"$in": self.current_artifacts(source, database)}}
            )
            self.copy_collection(source, database, target, "raw_ingestions")
            self.copy_collection(source, database, target, "ingestion_validations")
            self.copy_collection(
                source, database, target, "source_input_archives", query
            )
        # Rows of an admitted revision are immutable, so the long copy needs no
        # lock. Inspection rejects any revision whose rows are incomplete.
        self.copy_collection(source, database, target, "source_input_rows", query)
        self.sanitize(target)

    def copy_collection(
        self,
        source: str,
        database: str,
        target: str,
        collection: str,
        query: str | None = None,
    ) -> None:
        command = [
            "docker",
            "exec",
            source,
            "mongodump",
            f"--db={database}",
            f"--collection={collection}",
            "--archive",
            *([f"--query={query}"] if query else []),
        ]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=self.log) as dump:
            try:
                subprocess.run(
                    [
                        "docker",
                        "exec",
                        "-i",
                        target,
                        "mongorestore",
                        "--archive",
                        "--stopOnError",
                        "--numInsertionWorkersPerCollection=4",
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

    def drop_superseded(self, mongo: str) -> None:
        """Remove old revisions that an earlier certified archive still carries."""
        query = json.dumps({"artifact_id": {"$nin": self.current_artifacts(mongo)}})
        self.mongo(
            mongo,
            f"db.source_input_rows.deleteMany({query});"
            f"return db.source_input_archives.deleteMany({query}).deletedCount;",
        )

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
    def inspect(self, mongo: str, postgres: str) -> dict[str, Any]:
        metadata = self.mongo(
            mongo,
            "const names="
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
            if (expected !== counts.source_input_rows)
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
        for table in EMPTY_TABLES:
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
        # Enumerate under the write lock so no other namespace can slip in.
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
    # Reuse the profiler's boundary guard. No financial files or external network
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


def certify(args: argparse.Namespace) -> None:
    """Publish the pair to its destination only after the restore is proven."""
    as_of = args.as_of or datetime.now(UTC).isoformat(timespec="seconds")
    if datetime.fromisoformat(as_of).tzinfo is None:
        raise ValueError("--as-of must include a timezone")
    if args.source_container and not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.source_container
    ):
        raise ValueError("Invalid source container")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.source_database):
        raise ValueError("Invalid source database")
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    archive = (
        frozen_mongo_archive(args.source_snapshot)
        if args.source_snapshot is not None
        else None
    )
    work = output.with_name(output.name + "-work")
    pair = work / "pair"
    pair.mkdir(parents=True)
    # A stopped container must also remove its databases and release locks.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    builder = Builder(work)
    try:
        with builder.resources():
            mongo, postgres, env = builder.databases("build")
            if archive is not None:
                print("Restoring the certified mirror", flush=True)
                builder.restore_mongo_archive(mongo, archive)
                builder.drop_superseded(mongo)
                builder.sanitize(mongo)
            else:
                print("Copying the public mirror", flush=True)
                builder.clone_public(args.source_container, args.source_database, mongo)
            manifest = build_pair(builder, mongo, postgres, env, as_of, pair)
            builder.retire(mongo, postgres)
            prove_restore(builder, pair, manifest)
        pair.rename(output)
    except BaseException:
        # Keep only the bounded logs of a rejected candidate.
        shutil.rmtree(pair, ignore_errors=True)
        for path in work.glob("*.jsonl"):
            path.unlink()
        print(f"Certification failed. Logs: {work}", file=sys.stderr, flush=True)
        raise
    shutil.rmtree(work)
    print(f"Certified revision {manifest.data_revision}: {output}", flush=True)


def build_pair(
    builder: Builder,
    mongo: str,
    postgres: str,
    env: dict[str, str],
    as_of: str,
    output: Path,
) -> Manifest:
    """Calculate every published result from the mirror and export both databases."""
    work = builder.work
    builder.command(["-m", "alembic", "upgrade", "head"], env, "migrations.log")
    print("Computing the complete universe offline", flush=True)
    builder.command(
        [
            "scripts/profile_analysis.py",
            "--isolated",
            "--as-of",
            as_of,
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
    if (output / PAYLOAD_NAMES[0]).stat().st_size >= RELEASE_ASSET_LIMIT:
        raise ValueError("MongoDB archive exceeds the GitHub Releases asset limit")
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
        format_version=3,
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
    write_manifest(output, manifest)
    return manifest


def write_manifest(output: Path, manifest: Manifest) -> None:
    (output / "manifest.json").write_text(manifest.model_dump_json(indent=2) + "\n")


def prove_restore(builder: Builder, output: Path, manifest: Manifest) -> None:
    """Restore into empty databases and compare every public row by hash."""
    mongo, postgres, env = builder.databases("restore")
    print("Restoring into empty databases and comparing all public data", flush=True)
    restored = builder.restore(mongo, postgres, output)
    after = builder.inspect(mongo, postgres)
    for key in ("coverage", "mongo_hashes", "sql_hashes", "data_revision"):
        if getattr(manifest, key) != after[key]:
            raise ValueError(f"Restore mismatch: {key}")
    builder.offline_checks(env, "doctor-restored.log")
    manifest.validation.update(
        restore_verified=True,
        restored_offline_doctor_exit_status=0,
        import_measurement=restored,
        restored_disk_bytes=after["disk_bytes"],
        restored_storage_bytes={
            "mongo": after["mongo_bytes"],
            "postgres": after["postgres_bytes"],
        },
    )
    write_manifest(output, manifest)
    require_validated(verify_payloads(output, compatibility()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser(
        "certify", help="Recompute, export and prove a snapshot from the raw mirror"
    )
    source = create.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--source-container", help="MongoDB container; its PostgreSQL is never read"
    )
    source.add_argument(
        "--source-snapshot",
        type=Path,
        help="Recompute from the MongoDB archive of a certified directory",
    )
    create.add_argument("--source-database", default="smaug")
    create.add_argument("--output", type=Path, required=True)
    create.add_argument("--as-of", help="Financial clock with timezone; default: now")
    verify = commands.add_parser("verify")
    verify.add_argument("directory", type=Path)
    for name in ("verify-postgres", "verify-manifest"):
        pinned = commands.add_parser(name)
        pinned.add_argument("directory", type=Path)
        pinned.add_argument("--manifest-sha256", required=True)
    commands.add_parser("check-offline")
    commands.add_parser("prepare-histories")
    args = parser.parse_args()
    if args.command == "certify":
        certify(args)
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
