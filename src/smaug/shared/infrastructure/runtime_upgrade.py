"""Coordinate a recoverable Compose upgrade under the installation lock."""

import hashlib
import sys
from collections.abc import Callable, Iterator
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
from smaug.shared.runtime_release import (
    IncompatibleRuntimeError,
    Runtime,
    RuntimeSettings,
)

REPOSITORY = "https://api.github.com/repos/gzucob/project-smaug"


def _releases(client: httpx.Client) -> Iterator[dict[str, object]]:
    """Read stable releases in GitHub release order, including older pages."""
    page = 1
    while True:
        releases = (
            client.get(REPOSITORY + "/releases", params={"per_page": 100, "page": page})
            .raise_for_status()
            .json()
        )
        for release in releases:
            if not release["draft"] and not release["prerelease"]:
                yield release
        if len(releases) < 100:
            return
        page += 1


def published(current: Runtime) -> Runtime:
    """Skip incompatible software, never a failed authenticity check."""
    with httpx.Client(timeout=10, follow_redirects=True) as client:
        for release in _releases(client):
            if release["tag_name"] == current.metadata.version:
                return current
            entries = release["assets"]
            if not isinstance(entries, list):
                raise InstallationError("Invalid release assets")
            assets = [a for a in entries if a["name"] == "smaug-runtime.json"]
            if not assets:
                continue
            if len(assets) != 1 or not 0 < assets[0]["size"] <= 1024 * 1024:
                raise InstallationError("Invalid runtime asset")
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
            if candidate.metadata.version[:10] < current.metadata.version[:10]:
                continue
            try:
                current.check_successor(candidate)
            except IncompatibleRuntimeError:
                continue
            pair = current.metadata.commit + "..." + candidate.metadata.commit
            comparison = client.get(
                REPOSITORY + "/compare/" + pair, params={"per_page": 1}
            ).raise_for_status()
            if comparison.json()["status"] != "ahead":
                raise InstallationError("Target must descend from the installed commit")
            return candidate
    return current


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
        contract = self.active.metadata.software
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

    def run(
        self,
        update: bool,
        *,
        first_use: bool = False,
        confirm: Callable[[str], bool] | None = None,
    ) -> None:
        """Regenerate transient files under the lock, including after relocation."""
        try:
            self._run(update, first_use, confirm)
        finally:
            for name in (
                "candidate.json",
                "previous-schema",
                "previous-calculation",
                "candidate.yaml",
                "trial.yaml",
            ):
                (self.output / name).unlink(missing_ok=True)

    def _run(
        self, update: bool, first_use: bool, confirm: Callable[[str], bool] | None
    ) -> None:
        print("Current:", self.active.metadata.version, file=sys.stderr)
        if self.state.pending:
            with installation_source_lock(Path("/data/sources")):
                self.recover(self.state.pending)
            print("Recovery complete. Run update again to retry.", file=sys.stderr)
            return
        # A completed upgrade may have been interrupted before file cleanup.
        self.pg.path.unlink(missing_ok=True)
        candidate = self.active
        if update or first_use:
            try:
                candidate = published(self.active)
            except httpx.HTTPError:
                if not first_use:
                    raise
                print("Offline. Using validated local software.", file=sys.stderr)
        previous = self.active.metadata.software.calculation_contract
        affected = candidate.metadata.software.affected(previous)
        if affected:
            self.host("active", "databases")
            self.owners()
            if not self.pg.mirror_ready():
                print("Waiting for the initial data sync.", file=sys.stderr)
                if not first_use:
                    return
                candidate = self.active
        if candidate != self.active and update and confirm is not None:
            if not confirm(candidate.metadata.version):
                print("Update cancelled.", file=sys.stderr)
                return
        print("Target:", candidate.metadata.version, file=sys.stderr)
        old = self.active.metadata.schema_revision
        new = candidate.metadata.schema_revision
        if candidate.digest == self.active.digest:
            self.host("active", "databases")
            self.owners()
            self.pg.require_schema(old)
            self.start("active")
            if first_use:
                self.persist(None, candidate)
            return
        self.render("candidate", candidate)
        (self.output / "candidate.json").write_text(
            candidate.model_dump_json(), encoding="utf-8"
        )
        (self.output / "previous-schema").write_text(old, encoding="ascii")
        (self.output / "previous-calculation").write_text(previous, encoding="ascii")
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
                if old != new or affected:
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
                if affected:
                    self.host("candidate", "recalculate")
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
