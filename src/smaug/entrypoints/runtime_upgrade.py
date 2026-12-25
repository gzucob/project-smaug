"""Container side of the Compose launcher protocol."""

import asyncio
import sys
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from mcp import Client, StdioServerParameters

from smaug.analysis.infrastructure.software_recalculation import (
    recalculate,
    required_indicators,
)
from smaug.shared.config import get_settings
from smaug.shared.infrastructure.runtime_upgrade import Upgrade
from smaug.shared.infrastructure.software_status import record_runtime
from smaug.shared.infrastructure.upgrade_postgres import UpgradePostgres
from smaug.shared.installation_state import (
    INSTALLATION_ROOT,
    Edition,
    InstallationError,
    installation_lock,
    load_state,
)
from smaug.shared.runtime_release import Runtime
from smaug.shared.sql_db import create_engine, create_session_factory


def check_image(package: Path, code_digest: Path = Path("/app/code_digest")) -> None:
    """Verify the candidate's code and migration path before stopping anything."""
    candidate = Runtime.model_validate_json((package / "candidate.json").read_bytes())
    previous = (package / "previous-schema").read_text()
    scripts = ScriptDirectory.from_config(Config("/app/alembic.ini"))
    head = scripts.get_current_head()
    if (
        head != candidate.metadata.schema_revision
        or code_digest.read_text().strip() != candidate.metadata.software.code_sha256
    ):
        raise InstallationError("Backend image does not match runtime")
    # Alembic rejects revisions outside this upgrade path.
    list(scripts.iterate_revisions(head, previous))
    required_indicators(
        candidate.metadata.software, (package / "previous-calculation").read_text()
    )


async def apply_calculations(package: Path) -> None:
    """Run the target image's registered local calculations after migrations."""
    runtime = Runtime.model_validate_json((package / "candidate.json").read_bytes())
    previous = (package / "previous-calculation").read_text()
    engine = create_engine(get_settings())
    try:
        await recalculate(
            create_session_factory(engine), runtime.metadata.software, previous
        )
    finally:
        await engine.dispose()


async def probe_mcp() -> None:
    """Exercise the same stdio command used by external clients in the API."""
    async with Client(
        StdioServerParameters(command="smaug-mcp", args=[]), read_timeout_seconds=30
    ) as client:
        result = await client.call_tool("list_analysis_summaries", {"limit": 1})
        if (
            result.is_error
            or not result.structured_content
            or not result.structured_content.get("items")
        ):
            raise InstallationError("MCP cannot read analyses")


def main(mode: str, edition: str = "") -> None:
    if mode == "recalculate":
        asyncio.run(apply_calculations(Path("/input")))
        return
    if mode == "probe":
        asyncio.run(probe_mcp())
        return
    if mode == "check":
        check_image(Path("/input"))
        return
    settings = get_settings()
    if settings.runtime_context != "installation" or mode not in {"update", "install"}:
        raise InstallationError("Use the installed Compose launcher")
    with installation_lock(INSTALLATION_ROOT):
        state = load_state(INSTALLATION_ROOT)
        if state is None:
            raise InstallationError("Missing installation state")
        state.require_edition(Edition(edition) if edition else None)
        selected = state.edition

        def host(name: str, action: str) -> None:
            print(name, action, selected, flush=True)
            if input().rstrip("\r") != "ok":
                raise InstallationError(f"Compose failed: {name} {action}")

        def confirm(version: str) -> bool:
            print("confirm", version, selected, flush=True)
            return input().strip() == "ok"

        pg = UpgradePostgres(
            settings.postgres_uri, INSTALLATION_ROOT, state.installation_id
        )
        upgrade = Upgrade(
            INSTALLATION_ROOT,
            Path("/output"),
            state,
            Runtime.installed(Path("/input")),
            pg,
            settings.mongo_uri,
            host,
        )
        upgrade.run(
            mode == "update",
            first_use=mode == "install" and state.active is None,
            confirm=confirm,
        )
        record_runtime(upgrade.state.active or upgrade.active)
        print("done", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
