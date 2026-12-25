"""Read-only software discovery, independent of financial refresh state."""

import logging
from pathlib import Path

import httpx
from pydantic import BaseModel

from smaug.shared.infrastructure.runtime_upgrade import published
from smaug.shared.installation_state import InstallationError
from smaug.shared.runtime_release import Runtime

LOCAL_RUNTIME = Path("/data/cache/installed-runtime.json")


class SoftwareStatus(BaseModel):
    """Represent a pending check separately from an up-to-date installation."""

    installed: str | None = None
    available: str | None = None
    pending: bool = False


def record_runtime(runtime: Runtime, path: Path = LOCAL_RUNTIME) -> None:
    """Expose only public release metadata to the read API and terminal."""
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(runtime.model_dump_json().encode())
    temporary.replace(path)


def software_status(
    path: Path = LOCAL_RUNTIME, *, running_commit: str | None = None
) -> SoftwareStatus:
    """Never block access to local data on an unavailable release service."""
    if not path.exists():
        return SoftwareStatus()
    installed = None
    try:
        current = Runtime.model_validate_json(path.read_bytes())
        # The trial API starts before the launcher commits the new runtime.
        # Retry locally instead of caching discovery for the previous release.
        if running_commit is not None and current.metadata.commit != running_commit:
            return SoftwareStatus(pending=True)
        installed = current.metadata.version
        candidate = published(current)
        return SoftwareStatus(
            installed=installed,
            available=candidate.metadata.version if current != candidate else None,
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        httpx.HTTPError,
        InstallationError,
    ):
        logging.getLogger(__name__).warning("Software release check pending")
        return SoftwareStatus(installed=installed, pending=True)
