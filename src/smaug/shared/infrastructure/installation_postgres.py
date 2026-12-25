"""Inspect the Compose PostgreSQL target and stream an all-or-nothing restore."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.engine import URL, make_url

from smaug.shared.installation_state import InstallationError

_TARGET_SQL = """
SELECT current_setting('server_version_num')::int / 10000 AS major,
       control.system_identifier::text || ':' || db.oid::text AS identity,
       pg_get_userbyid(db.datdba) = current_user
           AND pg_get_userbyid(public_schema.nspowner) = 'pg_database_owner'
           AS owned,
       shobj_description(db.oid, 'pg_database') AS receipt,
       NOT (
           EXISTS (SELECT FROM pg_namespace
                   WHERE nspname !~ '^pg_' AND nspname NOT IN
                         ('public', 'information_schema'))
           OR EXISTS (SELECT FROM pg_depend
                      WHERE refclassid = 'pg_namespace'::regclass
                        AND refobjid = public_schema.oid)
           OR EXISTS (SELECT FROM pg_extension WHERE extname <> 'plpgsql')
           OR EXISTS (SELECT FROM pg_largeobject_metadata)
           OR EXISTS (SELECT FROM pg_event_trigger)
           OR EXISTS (SELECT FROM pg_foreign_data_wrapper)
           OR EXISTS (SELECT FROM pg_publication)
           OR EXISTS (SELECT FROM pg_subscription WHERE subdbid = db.oid)
           OR EXISTS (SELECT FROM pg_default_acl)
           OR EXISTS (SELECT FROM pg_db_role_setting WHERE setdatabase = db.oid)
       ) AS empty
FROM pg_database db
CROSS JOIN pg_control_system() control
JOIN pg_namespace public_schema ON public_schema.nspname = 'public'
WHERE db.datname = current_database()
"""

# Repeat the ownership and vacancy checks in the restore session before any DDL.
_BEGIN_RESTORE_SQL = rf"""
BEGIN;
SET LOCAL synchronous_commit = on;
SELECT pg_advisory_xact_lock(88700388);
SELECT identity = :'target_identity' AND major = :'target_major'::integer
       AND owned AND receipt IS NULL AND empty AS target_is_empty
FROM ({_TARGET_SQL}) target
\gset
\if :target_is_empty
\else
DO $$ BEGIN RAISE EXCEPTION 'The PostgreSQL target is no longer empty or owned';
END $$;
\endif
"""

_FINISH_RESTORE_SQL = """
COMMENT ON DATABASE :"DBNAME" IS :'installation_receipt';
COMMIT;
"""


class PostgresTarget(BaseModel):
    major: int
    identity: str
    owned: bool
    receipt: str | None
    empty: bool

    def require_installable(self) -> None:
        if not self.empty or self.receipt is not None:
            raise InstallationError("The PostgreSQL target contains unowned data.")


def postgres_receipt(installation_id: UUID) -> str:
    return f"smaug-installation:{installation_id}"


class PostgresInstallation:
    def __init__(self, uri: str) -> None:
        url = make_url(uri)
        self._env = {**os.environ, "PGPASSWORD": url.password or ""}
        dsn = URL.create(
            "postgresql",
            username=url.username,
            host=url.host,
            port=url.port,
            database=url.database,
            query=url.query,
        )
        self._command = [
            "psql",
            "-Xq",
            "--no-password",
            "--set=ON_ERROR_STOP=1",
            "--set=VERBOSITY=terse",
            "--dbname",
            dsn.render_as_string(hide_password=False),
        ]

    def _query(self, sql: str) -> str:
        return subprocess.run(
            [*self._command, "-Atc", sql],
            env=self._env,
            stdout=subprocess.PIPE,
            check=True,
            text=True,
        ).stdout.strip()

    def inspect(self, expected_major: int) -> PostgresTarget:
        target = PostgresTarget.model_validate_json(
            self._query(f"SELECT row_to_json(target) FROM ({_TARGET_SQL}) target")
        )
        if not target.owned:
            raise InstallationError(
                "The connection does not own the PostgreSQL target."
            )
        if target.major != expected_major:
            raise InstallationError(
                "PostgreSQL version differs from the certified dump."
            )
        return target

    def require_schema(self, schema: str) -> None:
        if self._query("SELECT version_num FROM public.alembic_version") != schema:
            raise InstallationError(
                "PostgreSQL schema differs from the packaged release."
            )

    def restore(
        self,
        package: Path,
        target: PostgresTarget,
        receipt: str,
        lock: BinaryIO,
    ) -> None:
        for client in ("psql", "pg_restore"):
            version = subprocess.check_output([client, "--version"], text=True)
            major = re.search(r"PostgreSQL\) (\d+)\.", version)
            if major is None or int(major[1]) != target.major:
                raise InstallationError(f"{client} version differs from PostgreSQL.")
        command = [
            *self._command,
            f"--set=target_identity={target.identity}",
            f"--set=target_major={target.major}",
            f"--set=installation_receipt={receipt}",
            "--file=-",
        ]
        restore = [
            "pg_restore",
            "--exit-on-error",
            "--no-owner",
            "--no-acl",
            "--file=-",
            str(package / "postgres.dump"),
        ]
        # If killed, a child still using a database connection must keep the
        # preparation lock until its pipe closes and the connection is gone.
        lock_fds = (lock.fileno(),)
        with subprocess.Popen(
            command,
            env=self._env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            pass_fds=lock_fds,
        ) as psql:
            assert psql.stdin is not None
            try:
                psql.stdin.write(_BEGIN_RESTORE_SQL.encode())
                psql.stdin.flush()
                with subprocess.Popen(
                    restore, stdout=psql.stdin, pass_fds=lock_fds
                ) as pg:
                    try:
                        if pg.wait():
                            raise InstallationError(
                                "Could not read the PostgreSQL dump."
                            )
                    finally:
                        if pg.poll() is None:
                            pg.kill()
                # pg_restore resets search_path for security. The certified SQL
                # assertions use the application's public schema.
                psql.stdin.write(b"\nSET LOCAL search_path TO public;\n")
                with (package / "verify.sql").open("rb") as verify:
                    shutil.copyfileobj(verify, psql.stdin)
                psql.stdin.write(_FINISH_RESTORE_SQL.encode())
                psql.stdin.close()
                if psql.wait():
                    raise InstallationError("PostgreSQL restore or validation failed.")
            except BaseException:
                psql.kill()
                # Popen.__exit__ must not flush buffered data after a failure.
                try:
                    psql.stdin.close()
                except BrokenPipeError:
                    pass
                raise
