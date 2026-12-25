"""Verify a logical backup on an isolated database before changing public."""

import os
import shutil
import subprocess
from pathlib import Path
from uuid import UUID

from sqlalchemy.engine import make_url

from smaug.shared.infrastructure.installation_postgres import PostgresInstallation
from smaug.shared.installation_state import InstallationError, fsync_directory
from smaug.shared.snapshot_contract import digest_file


class UpgradePostgres(PostgresInstallation):
    def __init__(self, uri: str, root: Path, installation_id: UUID) -> None:
        super().__init__(uri)
        self.path = root / "upgrade.sql"
        self.scratch = "smaug_verify_" + installation_id.hex
        url = make_url(uri)
        if not url.database or not url.host or not url.username:
            raise InstallationError("Missing PostgreSQL target")
        self.database = url.database
        self.env = {
            **self._env,
            "PGHOST": url.host,
            "PGPORT": str(url.port or 5432),
            "PGUSER": url.username,
            "PGDATABASE": self.database,
        }

    def _run(self, *args: str) -> None:
        subprocess.run(
            args,
            env=self.env,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )

    def _restore(self, database: str) -> None:
        # Preserve the database OID and installation receipt. Replace the entire
        # application schema, including objects introduced by a failed migration.
        self._run(
            "psql",
            "-Xq",
            "-v",
            "ON_ERROR_STOP=1",
            "-1",
            "-d",
            database,
            "-c",
            "DROP SCHEMA public CASCADE; CREATE SCHEMA public "
            "AUTHORIZATION pg_database_owner;",
            "-f",
            str(self.path),
        )

    def cleanup_verification(self) -> None:
        """Reconcile only the scratch database recorded after a successful create."""
        marker = self.path.with_suffix(".scratch")
        if marker.exists() and marker.read_text() == self.scratch:
            self._run("dropdb", "--if-exists", self.scratch)
            marker.unlink()

    def mirror_ready(self) -> bool:
        """The initial installation has an empty archive checkpoint."""
        return (
            self._query(
                "SELECT archives::jsonb <> '{}'::jsonb "
                "FROM refresh_checkpoint WHERE id=1"
            )
            == "t"
        )

    def backup(self, schema: str) -> str:
        size = int(self._query("SELECT pg_database_size(current_database())"))
        if shutil.disk_usage(self.path.parent).free < size * 2:
            raise InstallationError("Insufficient space for the recovery copy")
        self._run(
            "pg_dump",
            "--no-owner",
            "--no-privileges",
            "--file",
            str(self.path),
            self.database,
        )
        with self.path.open("rb") as stream:
            os.fsync(stream.fileno())
        fsync_directory(self.path.parent)
        digest = digest_file(self.path)
        self._run("createdb", "--template=template0", self.scratch)
        try:
            self.path.with_suffix(".scratch").write_text(self.scratch)
            self._restore(self.scratch)
            restored = subprocess.check_output(
                [
                    "psql",
                    "-XAt",
                    "-d",
                    self.scratch,
                    "-c",
                    "SELECT version_num FROM public.alembic_version",
                ],
                env=self.env,
                text=True,
            )
            if restored.strip() != schema:
                raise InstallationError("Backup restore schema mismatch")
        finally:
            self.cleanup_verification()
        return digest

    def recover(self, digest: str) -> None:
        if digest_file(self.path) != digest:
            raise InstallationError("Recovery backup checksum mismatch")
        self._restore(self.database)
