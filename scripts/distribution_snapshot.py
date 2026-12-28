"""Certify public snapshots recomputed from the raw mirror.

Certification reads the source MongoDB and calculates into a disposable
PostgreSQL. It never reads the published results of the source installation.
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
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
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
    Compatibility,
    Manifest,
    Payload,
    compress_archive,
    digest_file,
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
SOURCE_URL = re.compile(r"https://(dados\.cvm\.gov\.br|bvmf\.bmfbovespa\.com\.br)/")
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


@dataclass(frozen=True)
class Mirror:
    # Archive documents are external source metadata copied into the manifest.
    archives: list[dict[str, Any]]
    coverage: dict[str, int]
    state: dict[str, Any]
    hashes: dict[str, str]


@dataclass(frozen=True)
class Results:
    hashes: dict[str, str]
    coverage: dict[str, int]
    dates: dict[str, str | None]


def json_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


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

    def postgres(self, suffix: str) -> str:
        """Start an empty database that disappears with this certification."""
        name = f"{self.prefix}-{suffix}-pg"
        self.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--network",
                self.network,
                "-e",
                "POSTGRES_USER=smaug",
                "-e",
                "POSTGRES_PASSWORD=smaug",
                "-e",
                "POSTGRES_DB=smaug",
                "postgres:17",
            ]
        )
        self.containers.append(name)
        for _ in range(60):
            try:
                # The image's initialization server listens only on its socket.
                self.run(
                    ["docker", "exec", name, "pg_isready", "-h", "127.0.0.1"]
                    + ["-U", "smaug"]
                )
                return name
            except subprocess.CalledProcessError:
                time.sleep(1)
        raise RuntimeError(f"Database not ready: {name}")

    def environment(self, mongo: str, database: str, postgres: str) -> dict[str, str]:
        """Point the CLI at the mirror and at the disposable results."""
        # Explicit settings prevent a local .env from redirecting a build or
        # introducing machine-dependent cache paths, modules or FCA selection.
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("MONGO_", "POSTGRES_", "CVM_", "B3_", "SMAUG_"))
        }
        env.update(
            MONGO_URI=f"mongodb://{self.address(mongo)}:27017",
            MONGO_DB=database,
            POSTGRES_URI=(
                f"postgresql+asyncpg://smaug:smaug@{self.address(postgres)}:5432/smaug"
            ),
            AUTO_PRICE_REFRESH="false",
            SMAUG_RUNTIME_CONTEXT="development",
            CVM_FCA_YEAR="2026",
            CVM_CACHE_DIR=str(self.work / "absent-cvm"),
            B3_CACHE_DIR=str(self.work / "absent-b3"),
        )
        return env

    def address(self, name: str) -> str:
        addresses = self.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                name,
            ]
        ).split()
        if not addresses:
            raise ValueError(f"Container has no network address: {name}")
        return addresses[0]

    def fingerprint(self, mongo: str, database: str) -> dict[str, Any]:
        """Identify the mirror so that a concurrent ingestion is detected."""
        # Rows of an admitted archive are immutable, so its identity covers them.
        return dict(
            self.mongo(
                mongo,
                "const r=db.runCommand({dbHash:1,collections:"
                + json.dumps(MONGO_COLLECTIONS[:3])
                + "});if(!r.ok) throw Error('dbHash failed');return r.collections;",
                database,
            )
        )

    def inspect_mirror(self, mongo: str, database: str) -> Mirror:
        """Admit only a complete, public mirror and select its current sources."""
        major = self.mongo(mongo, "return db.version().split('.')[0];", database)
        if int(major) != compatibility().mongo_major:
            raise ValueError("Source MongoDB version is incompatible")
        documents = self.mongo(
            mongo,
            "return db.source_input_archives.find({parser_version:'source-inputs-v1',"
            "validation:'zip-crc-and-lossless-row-layout-v1'},{_id:0})"
            ".sort({observed_at:1,artifact_id:1}).toArray();",
            database,
        )
        current = {r.artifact_id for r in current_revisions(documents).values()}
        archives = [a for a in documents if a["artifact_id"] in current]
        if not archives:
            raise ValueError("No admitted source revision")
        if not all(SOURCE_URL.match(a["source_url"]) for a in archives):
            raise ValueError("Unadmitted source archive")
        coverage = self.mongo(
            mongo,
            "const archives="
            + json.dumps(
                [
                    {key: a[key] for key in ("artifact_id", "member_counts")}
                    for a in archives
                ]
            )
            + ";"
            + r"""
            if (db.raw_ingestions.findOne({source:{$nin:['cvm','b3']}}))
                throw Error('Non-public source');
            if (db.financial_disclosure_status.findOne({state:'issuer_error'}))
                throw Error('Mirror has filings pending ingestion');
            function privateField(value) {
                if (typeof value === 'string')
                    return /^(\/|[A-Za-z]:[\\/]|file:|\\\\)/.test(value);
                if (!value || typeof value !== 'object') return false;
                return Object.entries(value).some(([key,item]) =>
                    /path|directory|cache_dir|hostname|username/i.test(key) ||
                    privateField(item));
            }
            const ids=archives.map(a=>a.artifact_id);
            let hidden=Boolean(
                db.ingestion_validations.findOne({approval_note:{$ne:null}}));
            db.source_input_archives.find({artifact_id:{$in:ids}},{_id:0})
                .forEach(d=>{hidden ||= privateField(d);});
            db.ingestion_validations.find().forEach(d=>{
                hidden ||= privateField([d.evidence,d.observations,d.findings]);});
            db.raw_ingestions.find({},{request:1})
                .forEach(d=>{hidden ||= privateField(d.request);});
            if (hidden) throw Error('Private ingestion metadata');
            let rows=0;
            for (const a of archives)
                for (const [member,count] of Object.entries(a.member_counts)) {
                    const q={artifact_id:a.artifact_id,
                             parser_version:'source-inputs-v1',member};
                    const last=db.source_input_rows.find(q).sort({ordinal:-1})
                        .limit(1).toArray()[0];
                    if (db.source_input_rows.countDocuments(q) !== Number(count) ||
                        (Number(count) && last.ordinal !== Number(count)))
                        throw Error('Incomplete source member');
                    rows+=Number(count);
                }
            return {raw_ingestions:db.raw_ingestions.countDocuments(),
                    ingestion_validations:db.ingestion_validations.countDocuments(),
                    source_input_archives:ids.length,source_input_rows:rows};
        """,
            database,
        )
        if not all(coverage.values()):
            raise ValueError("Empty public collection")
        state = self.fingerprint(mongo, database)
        return Mirror(
            archives=archives,
            coverage=coverage,
            state=state,
            hashes={
                "raw_ingestions": state["raw_ingestions"],
                "ingestion_validations": state["ingestion_validations"],
                "source_input_archives": json_digest(archives),
                # The original file digest and row counts determine every row.
                "source_input_rows": json_digest(
                    [
                        [a["artifact_id"], a["parser_version"], a["member_counts"]]
                        for a in archives
                    ]
                ),
            },
        )

    def inspect_results(self, postgres: str) -> Results:
        """Hash every published row and refuse incomplete or private results."""
        hashes, coverage = {}, {}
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
            hashes[table] = digest_file(path)
            path.unlink()
            coverage[table] = int(self.sql(postgres, f"SELECT count(*) FROM {table}"))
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
        dates = json.loads(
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
        return Results(hashes=hashes, coverage=coverage, dates=dates)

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

    def dump_mirror(
        self, mongo: str, database: str, mirror: Mirror, output: Path
    ) -> None:
        """Write one compressed archive per collection, in a single file."""
        current = {"artifact_id": {"$in": [a["artifact_id"] for a in mirror.archives]}}
        for name in MONGO_COLLECTIONS:
            log = self.work / f"dump-{name}.log"
            command = [
                "docker",
                "exec",
                mongo,
                "mongodump",
                f"--db={database}",
                f"--collection={name}",
                "--archive",
            ]
            # mongodump filters one collection at a time.
            if name.startswith("source_input_"):
                command.append(f"--query={json.dumps(current)}")
            with (
                log.open("wb") as errors,
                subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=errors
                ) as dump,
            ):
                assert dump.stdout is not None
                try:
                    compress_archive(dump.stdout, output)
                finally:
                    dump.stdout.close()
                if dump.wait() != 0:
                    raise RuntimeError(f"Mongo logical export failed: {name}")
            exported = re.search(r"done dumping \S+ \((\d+) document", log.read_text())
            if not exported or int(exported[1]) != mirror.coverage[name]:
                raise ValueError(f"Incomplete MongoDB export: {name}")

    def dump_results(self, postgres: str, output: Path) -> None:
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
            output,
        )

    def restore_results(self, postgres: str, dump: Path) -> None:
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
            dump,
            restore=True,
        )

    def image(self, container: str) -> str:
        return self.run(["docker", "inspect", "--format", "{{.Image}}", container])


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
    """Publish the pair to its destination only after every check passes."""
    as_of = args.as_of or datetime.now(UTC).isoformat(timespec="seconds")
    if datetime.fromisoformat(as_of).tzinfo is None:
        raise ValueError("--as-of must include a timezone")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.source_container):
        raise ValueError("Invalid source container")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.source_database):
        raise ValueError("Invalid source database")
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    work = output.with_name(output.name + "-work")
    pair = work / "pair"
    pair.mkdir(parents=True)
    # A stopped container must also remove its databases.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    builder = Builder(work)
    try:
        with builder.resources():
            manifest = build_pair(
                builder, args.source_container, args.source_database, as_of, pair
            )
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


def step(message: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S} {message}", flush=True)


def build_pair(
    builder: Builder, mongo: str, database: str, as_of: str, output: Path
) -> Manifest:
    """Calculate from the mirror, export both databases and prove the results."""
    step("Checking the source mirror")
    mirror = builder.inspect_mirror(mongo, database)
    postgres = builder.postgres("build")
    env = builder.environment(mongo, database, postgres)
    builder.command(["-m", "alembic", "upgrade", "head"], env, "migrations.log")
    step("Calculating the complete universe")
    report = builder.work / "analysis.json"
    builder.command(
        [
            "scripts/profile_analysis.py",
            "--isolated",
            "--as-of",
            as_of,
            "--output",
            str(report),
        ],
        env,
        "analysis.log",
    )
    analysis = json.loads(report.read_text())
    if analysis["exit_status"] or analysis["verification_failures"]:
        raise ValueError("Analysis validation failed")
    # Daily series are a separate CLI calculation, also using only MongoDB.
    builder.command([str(Path(__file__)), "prepare-histories"], env, "histories.log")
    step("Running the diagnostic")
    builder.command([str(Path(__file__)), "check-offline"], env, "doctor.log")
    # Empty machine-specific generations; the installer initializes its own.
    builder.sql(postgres, "TRUNCATE ui_data_revision")
    results = builder.inspect_results(postgres)
    step("Exporting PostgreSQL and proving its restore")
    builder.dump_results(postgres, output / PAYLOAD_NAMES[1])
    restored = builder.postgres("restore")
    builder.restore_results(restored, output / PAYLOAD_NAMES[1])
    if builder.inspect_results(restored) != results:
        raise ValueError("Restored results differ from the calculated ones")
    step("Exporting MongoDB")
    archive = output / PAYLOAD_NAMES[0]
    builder.dump_mirror(mongo, database, mirror, archive)
    if builder.fingerprint(mongo, database) != mirror.state:
        raise ValueError("The mirror changed during certification")
    if archive.stat().st_size >= RELEASE_ASSET_LIMIT:
        raise ValueError("MongoDB archive exceeds the GitHub Releases asset limit")
    payloads = [
        Payload(
            name=name,
            size_bytes=(output / name).stat().st_size,
            sha256=digest_file(output / name),
        )
        for name in PAYLOAD_NAMES
    ]
    manifest = Manifest(
        format_version=3,
        created_at=datetime.now(UTC).isoformat(),
        compatibility=compatibility(),
        data_revision=json_digest([mirror.hashes, results.hashes]),
        source_archives=mirror.archives,
        source_dates=results.dates,
        coverage=mirror.coverage | results.coverage,
        mongo_hashes=mirror.hashes,
        sql_hashes=results.hashes,
        validation={
            "analysis": public_validation(analysis),
            "doctor_exit_status": 0,
            "restore_verified": True,
            "database_images": {
                "mongo": builder.image(mongo),
                "postgres": builder.image(postgres),
            },
        },
        payloads=payloads,
        native_size_budget_bytes=payloads[1].size_bytes + PACKAGE_OVERHEAD_BYTES,
    )
    (output / "manifest.json").write_text(manifest.model_dump_json(indent=2) + "\n")
    require_validated(verify_payloads(output, compatibility()))
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser(
        "certify", help="Recompute, export and prove a snapshot from the raw mirror"
    )
    create.add_argument(
        "--source-container",
        required=True,
        help="MongoDB container with the mirror; its PostgreSQL is never read",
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
