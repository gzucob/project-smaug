"""Composition root for the temporary Compose preparation task."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from subprocess import CalledProcessError
from typing import Annotated

import typer
from pydantic import BaseModel
from pymongo.errors import PyMongoError

from smaug.shared.compose_contract import validate_release
from smaug.shared.config import Settings, get_settings
from smaug.shared.db import init_database
from smaug.shared.errors import SmaugError
from smaug.shared.infrastructure.installation_prepare import prepare_databases
from smaug.shared.installation_state import (
    INSTALLATION_ROOT,
    Edition,
    InstallationError,
    InstallationState,
    ReleaseBinding,
    installation_lock,
    load_state,
    reserve_installation,
)

PACKAGE_ROOT = Path("/input")


class _ReleaseVersion(BaseModel):
    version: str


def _package_identity() -> ReleaseBinding:
    data = (PACKAGE_ROOT / "release-manifest.json").read_bytes()
    return ReleaseBinding(
        release=_ReleaseVersion.model_validate_json(data).version,
        manifest_digest=hashlib.sha256(data).hexdigest(),
    )


def _assert_installation_context() -> Settings:
    settings = get_settings()
    if settings.runtime_context != "installation":
        raise InstallationError("Run this command from the Compose installation task.")
    return settings


async def _initialize_mirror(settings: Settings) -> None:
    client = await init_database(settings)
    await client.close()


def installation_status(
    edition: Annotated[Edition | None, typer.Option()] = None,
    reserve: Annotated[bool, typer.Option()] = False,
) -> None:
    """Check the reserved or ready installation on its state volume."""
    try:
        _assert_installation_context()
        with installation_lock(INSTALLATION_ROOT):
            state: InstallationState | None
            if reserve:
                # A bad download must not permanently bind an empty installation.
                verified = validate_release(PACKAGE_ROOT)
                release = ReleaseBinding(
                    release=verified.version, manifest_digest=verified.manifest_digest
                )
                state = reserve_installation(INSTALLATION_ROOT, edition, release)
            else:
                release = _package_identity()
                state = load_state(INSTALLATION_ROOT)
            if state is None:
                raise InstallationError("The installation volumes have no reservation.")
            if state.release != release:
                raise InstallationError(
                    "Use the original package for this installation."
                )
            state.require_edition(edition)
            if state.pending or state.active:
                typer.echo("runtime")
                return
            status = {
                "reserved": "reserved",
                "preparing": "pending",
                "ready": state.edition,
            }
            typer.echo(status[state.phase])
    except (SmaugError, OSError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def prepare_installation(
    edition: Annotated[Edition | None, typer.Option()] = None,
    check_existing: Annotated[bool, typer.Option()] = False,
) -> None:
    """Verify and prepare or resume the local databases from the certified release."""
    try:
        settings = _assert_installation_context()
        with installation_lock(INSTALLATION_ROOT) as lock:
            state = load_state(INSTALLATION_ROOT)
            if state is None:
                raise InstallationError("The installation volumes have no reservation.")
            state.require_edition(edition)
            release = validate_release(PACKAGE_ROOT)
            asyncio.run(
                prepare_databases(
                    settings,
                    PACKAGE_ROOT,
                    INSTALLATION_ROOT,
                    state,
                    release,
                    lock,
                    _initialize_mirror,
                    check_existing=check_existing,
                )
            )
            typer.echo(state.edition)
    except (
        SmaugError,
        OSError,
        ValueError,
        CalledProcessError,
        PyMongoError,
    ) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
