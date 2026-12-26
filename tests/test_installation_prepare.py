"""Exercise installation reservation, target checks and transactional recovery."""

import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest
from pymongo import AsyncMongoClient
from sqlalchemy.engine import make_url

from smaug.ingestion.infrastructure.mongo_snapshot import COLLECTIONS
from smaug.shared.compose_contract import ValidatedRelease
from smaug.shared.config import Settings
from smaug.shared.db import init_database
from smaug.shared.infrastructure.installation_postgres import (
    PostgresInstallation,
    postgres_receipt,
)
from smaug.shared.infrastructure.installation_prepare import prepare_databases
from smaug.shared.infrastructure.upgrade_postgres import UpgradePostgres
from smaug.shared.installation_state import (
    InstallationError,
    InstallationState,
    ReleaseBinding,
    installation_lock,
    load_state,
    reserve_installation,
)
from smaug.shared.price_worker import SEED_FILE

RELEASE = "2026.12.24-123456789abc"
MANIFEST_DIGEST = "a" * 64
BINDING = ReleaseBinding(release=RELEASE, manifest_digest=MANIFEST_DIGEST)


@pytest.mark.skipif(sys.platform != "linux", reason="Compose uses Linux flock")
def test_reservation_persists_identity_under_exclusive_lock(
    tmp_path: Path,
) -> None:
    with installation_lock(tmp_path):
        initial = reserve_installation(tmp_path, BINDING)
        with (
            pytest.raises(InstallationError, match="already running"),
            installation_lock(tmp_path),
        ):
            pytest.fail("The competing installation acquired the lock")
    with installation_lock(tmp_path):
        assert load_state(tmp_path) == initial
        assert reserve_installation(tmp_path, BINDING) == initial


def test_new_installation_has_no_edition() -> None:
    state = InstallationState.model_validate(
        {
            "phase": "reserved",
            "installation_id": "12345678-1234-1234-1234-123456789abc",
            "release": BINDING,
        }
    )
    assert "edition" not in state.model_dump()
    assert InstallationState.model_validate_json(state.model_dump_json()) == state


def _postgres_tool(
    tool: str,
    uri: str,
    *args: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    dsn = (
        make_url(uri).set(drivername="postgresql").render_as_string(hide_password=False)
    )
    prefix = ["-X", "-v", "ON_ERROR_STOP=1"] if tool == "psql" else []
    return subprocess.run(
        [tool, *prefix, "--dbname", dsn, *args],
        check=check,
        capture_output=True,
        text=True,
    )


def _has_postgres_17(tool: str) -> bool:
    if shutil.which(tool) is None:
        return False
    version = subprocess.check_output([tool, "--version"], text=True)
    return bool(re.search(r"PostgreSQL\) 17\.", version))


@pytest.fixture
async def installation_targets(
    tmp_path: Path,
) -> AsyncIterator[tuple[Settings, Path, Path]]:
    postgres_uri = os.getenv("SMAUG_TEST_POSTGRES_URI")
    mongo_uri = os.getenv("SMAUG_TEST_MONGO_URI")
    if (
        sys.platform != "linux"
        or not postgres_uri
        or not mongo_uri
        or not all(_has_postgres_17(tool) for tool in ("psql", "pg_dump", "pg_restore"))
    ):
        pytest.skip("Requires isolated MongoDB and PostgreSQL with Linux client tools")

    target_db = "installation_" + uuid4().hex
    builder_db = target_db + "_source"
    _postgres_tool("psql", postgres_uri, "-c", f"CREATE DATABASE {target_db}")
    try:
        _postgres_tool("psql", postgres_uri, "-c", f"CREATE DATABASE {builder_db}")
        try:
            builder_uri = make_url(postgres_uri).set(database=builder_db)
            source_uri = builder_uri.render_as_string(hide_password=False)
            _postgres_tool(
                "psql",
                source_uri,
                "-c",
                "CREATE TABLE portfolio (ticker text PRIMARY KEY);"
                "CREATE TABLE alembic_version (version_num text PRIMARY KEY);"
                "INSERT INTO alembic_version VALUES ('packaged');",
            )
            package = tmp_path / "package"
            root = tmp_path / "installation"
            workspace = tmp_path / "sources"
            for directory in (package, root, workspace):
                directory.mkdir()
            _postgres_tool(
                "pg_dump",
                source_uri,
                "--format=custom",
                "--file",
                str(package / "postgres.dump"),
            )
            target_uri = make_url(postgres_uri).set(database=target_db)
            settings = Settings(
                postgres_uri=target_uri.render_as_string(hide_password=False),
                mongo_uri=mongo_uri,
                mongo_db=target_db,
                source_artifact_dir=str(workspace),
            )
            async with AsyncMongoClient[dict[str, object]](mongo_uri) as mongo:
                try:
                    yield settings, package, root
                finally:
                    await mongo.drop_database(target_db)
        finally:
            _postgres_tool("psql", postgres_uri, "-c", f"DROP DATABASE {builder_db}")
    finally:
        _postgres_tool("psql", postgres_uri, "-c", f"DROP DATABASE {target_db}")


async def test_upgrade_restores_previous_schema_and_portfolio(
    installation_targets: tuple[Settings, Path, Path],
) -> None:
    settings, _, root = installation_targets
    uri = settings.postgres_uri
    db = UpgradePostgres(uri, root, uuid4())
    _postgres_tool(
        "psql",
        uri,
        "-c",
        "CREATE TABLE portfolio(ticker text PRIMARY KEY);"
        "INSERT INTO portfolio VALUES ('PETR4');"
        "CREATE TABLE alembic_version(version_num text PRIMARY KEY);"
        "INSERT INTO alembic_version VALUES ('original');",
    )
    before = db.inspect(17)
    digest = db.backup("original")
    _postgres_tool(
        "psql",
        uri,
        "-c",
        "DELETE FROM portfolio; CREATE TABLE added(id int);"
        "UPDATE alembic_version SET version_num='failed';",
    )
    with pytest.raises(InstallationError, match="checksum"):
        db.recover("0" * 64)
    db.require_schema("failed")
    db.recover(digest)
    db.require_schema("original")
    assert db.inspect(17) == before
    assert (
        _postgres_tool(
            "psql",
            uri,
            "-Atc",
            "SELECT ticker FROM portfolio WHERE to_regclass('added') IS NULL",
        ).stdout.strip()
        == "PETR4"
    )


async def test_installation_rolls_back_verification_and_resumes_after_commit(
    installation_targets: tuple[Settings, Path, Path],
) -> None:
    settings, package, root = installation_targets
    release = ValidatedRelease(
        version=RELEASE,
        manifest_digest=MANIFEST_DIGEST,
        snapshot_digest="b" * 64,
        postgres_major=17,
        mongo_major=8,
        schema="packaged",
        data_revision="c" * 64,
        seed={
            "release": RELEASE,
            "mongo_major": 8,
            "counts": dict.fromkeys(COLLECTIONS, 1),
            "payload": {
                "name": "mongo.archive.xz",
                "size_bytes": 1,
                "sha256": "d" * 64,
            },
        },
    )
    workspace = Path(settings.source_artifact_dir)
    postgres = PostgresInstallation(settings.postgres_uri)
    verify = package / "verify.sql"

    async def abort_after_commit(_: Settings) -> None:
        raise InterruptedError("Stopped after SQL commit")

    async def register(config: Settings) -> None:
        client = await init_database(config)
        await client.close()

    with installation_lock(root) as lock:
        initial = reserve_installation(root, BINDING)
        for occupied in ("SCHEMA unrelated", "TABLE public.unrelated (id integer)"):
            _postgres_tool("psql", settings.postgres_uri, "-c", f"CREATE {occupied}")
            with pytest.raises(InstallationError, match="unowned data"):
                await prepare_databases(
                    settings, package, root, initial, release, lock, register
                )
            assert load_state(root) == initial
            object_type, name, *_ = occupied.split()
            _postgres_tool(
                "psql", settings.postgres_uri, "-c", f"DROP {object_type} {name}"
            )
        async with AsyncMongoClient[dict[str, object]](settings.mongo_uri) as mongo:
            database = mongo[settings.mongo_db]
            await database.create_collection("unrelated")
            with pytest.raises(InstallationError, match="MongoDB target must be empty"):
                await prepare_databases(
                    settings, package, root, initial, release, lock, register
                )
            await database.drop_collection("unrelated")
        assert load_state(root) == initial

        dump = package / "postgres.dump"
        valid_dump = dump.read_bytes()
        dump.write_bytes(b"invalid custom archive")
        with pytest.raises(InstallationError, match="Could not read"):
            await prepare_databases(
                settings, package, root, initial, release, lock, register
            )
        assert postgres.inspect(17).empty
        dump.write_bytes(valid_dump)
        preparing = load_state(root)
        assert preparing is not None
        assert preparing.phase == "preparing"

        verify.write_text("SELECT 1 / 0;\n", encoding="utf-8")
        with pytest.raises(InstallationError, match="restore or validation failed"):
            await prepare_databases(
                settings, package, root, preparing, release, lock, register
            )
        failed = load_state(root)
        assert failed is not None
        assert failed.phase == "preparing"
        target = postgres.inspect(17)
        assert target.empty
        assert target.receipt is None
        assert not (workspace / SEED_FILE).exists()

        verify.write_text("SELECT count(*) FROM portfolio;\n", encoding="utf-8")
        with pytest.raises(InterruptedError, match="Stopped after SQL commit"):
            await prepare_databases(
                settings, package, root, failed, release, lock, abort_after_commit
            )
        assert postgres.inspect(17).receipt == postgres_receipt(initial.installation_id)
        assert load_state(root) == failed
        _postgres_tool(
            "psql",
            settings.postgres_uri,
            "-c",
            "INSERT INTO portfolio VALUES ('PETR4')",
        )
        await prepare_databases(
            settings, package, root, failed, release, lock, register
        )
        ready = load_state(root)
        assert ready is not None
        assert ready.phase == "ready"
        assert ready.installation_id == initial.installation_id
        assert (workspace / SEED_FILE).is_file()
        await prepare_databases(
            settings, package, root, ready, release, lock, register, check_existing=True
        )
        portfolio = _postgres_tool(
            "psql", settings.postgres_uri, "-Atc", "SELECT ticker FROM portfolio"
        )
        assert portfolio.stdout.strip() == "PETR4"


def test_sql_restore_rolls_back_a_terminated_copy(
    installation_targets: tuple[Settings, Path, Path],
    tmp_path: Path,
) -> None:
    settings, package, root = installation_targets
    postgres = PostgresInstallation(settings.postgres_uri)
    receipt = postgres_receipt(uuid4())
    real_restore = shutil.which("pg_restore")
    assert real_restore is not None
    # Use the real archive, but hold its SQL stream open at COPY so the
    # termination happens during data import and after DDL reached PostgreSQL.
    slower_restore = tmp_path / "pg_restore"
    slower_restore.write_text(
        f"""#!{sys.executable}
import subprocess
import sys
import time

real = [{real_restore!r}, *sys.argv[1:]]
with subprocess.Popen(real, stdout=subprocess.PIPE) as restore:
    for line in restore.stdout:
        sys.stdout.buffer.write(line)
        if line.startswith(b"COPY public.alembic_version "):
            sys.stdout.buffer.flush()
            time.sleep(300)
    sys.exit(restore.wait())
""",
        encoding="utf-8",
    )
    slower_restore.chmod(0o700)
    child_code = """
import sys
from pathlib import Path
from smaug.shared.infrastructure.installation_postgres import PostgresInstallation
from smaug.shared.installation_state import installation_lock

uri, package, root, receipt = sys.argv[1:]
postgres = PostgresInstallation(uri)
with installation_lock(Path(root)) as lock:
    postgres.restore(Path(package), postgres.inspect(17), receipt, lock)
"""
    env = {**os.environ, "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"]))}
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            child_code,
            settings.postgres_uri,
            str(package),
            str(root),
            receipt,
        ],
        env=env,
        start_new_session=True,
    ) as child:
        try:
            deadline = monotonic() + 15
            copying = False
            while child.poll() is None and monotonic() < deadline:
                activity = _postgres_tool(
                    "psql",
                    settings.postgres_uri,
                    "-Atc",
                    """SELECT EXISTS (
                        SELECT FROM pg_stat_activity
                        WHERE datname = current_database() AND pid <> pg_backend_pid()
                        AND query LIKE 'COPY public.alembic_version %'
                        AND wait_event = 'ClientRead'
                    )""",
                )
                if activity.stdout.strip() == "t":
                    copying = True
                    break
                sleep(0.05)
            assert copying
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
    target = postgres.inspect(17)
    assert target.empty
    assert target.receipt is None
    (package / "verify.sql").write_text("SELECT 1;\n", encoding="utf-8")
    with installation_lock(root) as lock:
        postgres.restore(package, target, receipt, lock)
    assert postgres.inspect(17).receipt == receipt
