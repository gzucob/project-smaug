"""Coordinate a recoverable Compose upgrade under the installation lock."""

import hashlib
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
from pymongo import MongoClient

from smaug.ingestion.infrastructure.source_retention import installation_source_lock
from smaug.shared.infrastructure.installation_postgres import postgres_receipt
from smaug.shared.infrastructure.upgrade_postgres import UpgradePostgres
from smaug.shared.installation_state import (
    InstallationError,
    InstallationState,
    PendingUpgrade,
    save_state,
)
from smaug.shared.runtime_release import Runtime, RuntimeSettings

REPOSITORY = "https://api.github.com/repos/gzucob/project-smaug"


def published(current: Runtime) -> Runtime:
    """Fetch only the runtime asset, bound to GitHub's digest and release tag."""
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        release = client.get(REPOSITORY + "/releases/latest").raise_for_status().json()
        assets = [a for a in release["assets"] if a["name"] == "smaug-runtime.json"]
        if len(assets) != 1 or not 0 < assets[0]["size"] <= 1024 * 1024:
            raise InstallationError("No supported runtime in the published release")
        asset = assets[0]
        data = client.get(asset["browser_download_url"]).raise_for_status().content
        if (
            len(data) != asset["size"]
            or "sha256:" + hashlib.sha256(data).hexdigest() != asset["digest"]
        ):
            raise InstallationError("Runtime asset checksum mismatch")
        candidate = Runtime.model_validate_json(data)
        if candidate.metadata.version != release["tag_name"]:
            raise InstallationError("Release tag mismatch")
        current.check_successor(candidate)
        if current.digest != candidate.digest:
            pair = current.metadata.commit + "..." + candidate.metadata.commit
            comparison = client.get(
                REPOSITORY + "/compare/" + pair, params={"per_page": 1}
            ).raise_for_status()
            if comparison.json()["status"] != "ahead":
                raise InstallationError("Target must descend from the installed commit")
        return candidate


class Upgrade:
    """The host executes a fixed set of Compose actions without a Docker socket."""

    def __init__(
        self,
        root: Path,
        output: Path,
        state: InstallationState,
        package: Runtime,
        postgres: UpgradePostgres,
        mongo_uri: str,
        host: Callable[[str, str], None],
    ) -> None:
        if (
            state.phase != "ready"
            or package.digest != state.release.manifest_digest
            or package.metadata.version != state.release.release
        ):
            raise InstallationError("Use the original ready Compose installation")
        self.root = root
        self.output = output
        self.state = state
        self.pg = postgres
        self.mongo_uri = mongo_uri
        self.host = host
        self.active = state.active or package
        package.check_successor(self.active)
        self.settings = state.settings or RuntimeSettings.from_environment()
        self.render("active", self.active)

    def render(self, name: str, runtime: Runtime) -> None:
        temp = self.output / (name + ".tmp")
        temp.write_text(
            self.settings.render(runtime.compose, trial=name == "trial"),
            encoding="utf-8",
        )
        temp.replace(self.output / (name + ".yaml"))

    def owners(self) -> None:
        contract = self.active.metadata.snapshot
        target = self.pg.inspect(contract.postgres_major)
        if (
            target.identity != self.state.postgres_identity
            or target.receipt != postgres_receipt(self.state.installation_id)
        ):
            raise InstallationError("PostgreSQL ownership mismatch")
        with MongoClient[dict[str, object]](
            self.mongo_uri, serverSelectionTimeoutMS=10000
        ) as client:
            marker = client["smaug"]["__smaug_installation"].find_one()
            if (
                marker != {"_id": str(self.state.installation_id)}
                or client.server_info()["versionArray"][0] != contract.mongo_major
            ):
                raise InstallationError("MongoDB ownership or version mismatch")

    def persist(
        self, pending: PendingUpgrade | None, activate: Runtime | None = None
    ) -> None:
        new = self.state.model_copy(
            update={
                "format_version": 2,
                "settings": self.settings,
                "pending": pending,
                "active": activate or self.active,
                "previous": self.active if activate else self.state.previous,
            }
        )
        save_state(self.root, new)
        self.state = new

    def start(self, name: str) -> None:
        self.host(name, "start")
        self.host(name, "probe")

    def recover(self, pending: PendingUpgrade) -> None:
        print("Recovering the previous version", file=sys.stderr)
        pending.phase = "rolling_back"
        self.persist(pending)
        try:
            self.render("active", self.active)
            self.host("active", "stop")
            self.host("active", "databases")
            self.owners()
            self.pg.cleanup_verification()
            if pending.backup_digest:
                self.pg.recover(pending.backup_digest)
            self.pg.require_schema(self.active.metadata.schema_revision)
            self.start("active")
        except Exception:
            pending.phase = "recovery_required"
            self.persist(pending)
            raise
        self.persist(None)
        self.pg.path.unlink(missing_ok=True)

    def run(self, update: bool) -> None:
        """Regenerate transient files under the lock, including after relocation."""
        try:
            self._run(update)
        finally:
            for name in (
                "candidate.json",
                "previous-schema",
                "candidate.yaml",
                "trial.yaml",
            ):
                (self.output / name).unlink(missing_ok=True)

    def _run(self, update: bool) -> None:
        print("Current:", self.active.metadata.version, file=sys.stderr)
        if self.state.pending:
            with installation_source_lock(Path("/data/sources")):
                self.recover(self.state.pending)
            print("Recovery complete. Run update again to retry.", file=sys.stderr)
            return
        candidate = published(self.active) if update else self.active
        print("Target:", candidate.metadata.version, file=sys.stderr)
        old = self.active.metadata.schema_revision
        new = candidate.metadata.schema_revision
        if candidate.digest == self.active.digest:
            self.host("active", "databases")
            self.owners()
            self.pg.require_schema(old)
            self.start("active")
            return
        self.render("candidate", candidate)
        (self.output / "candidate.json").write_text(
            candidate.model_dump_json(), encoding="utf-8"
        )
        (self.output / "previous-schema").write_text(old, encoding="ascii")
        self.render("trial", candidate)
        for name in ("active", "candidate"):
            self.host(name, "validate")
        self.host("candidate", "check")
        self.host("active", "databases")
        self.owners()
        self.pg.require_schema(old)
        with installation_source_lock(Path("/data/sources")):
            pending = PendingUpgrade(candidate=candidate, phase="staged")
            self.persist(pending)
            try:
                self.host("active", "stop")
                if old != new:
                    pending.phase = "backing_up"
                    self.persist(pending)
                    pending.backup_digest = self.pg.backup(old)
                    pending.phase = "migrating"
                    self.persist(pending)
                self.host("candidate", "databases")
                self.owners()
                if old != new:
                    self.host("candidate", "migrate")
                self.pg.require_schema(new)
                pending.phase = "verifying"
                self.persist(pending)
                self.start("trial")
                # Keep Compose service labels pointing at a durable file. The
                # journal still owns the old version until both probes pass.
                self.render("active", candidate)
                self.start("active")
            except Exception:
                self.recover(pending)
                raise
            self.persist(None, candidate)
            self.pg.path.unlink(missing_ok=True)
