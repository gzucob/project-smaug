"""Lock and durable state for the packaged Compose installation."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO, Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from smaug.shared.errors import SmaugError
from smaug.shared.runtime_release import Runtime, RuntimeSettings

INSTALLATION_ROOT = Path("/data/installation")


class InstallationError(SmaugError):
    """Preparation cannot safely continue."""


class Edition(StrEnum):
    FULL = "full"
    BACKEND = "backend"


class ReleaseBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    release: str = Field(pattern=r"^\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}$")
    manifest_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class PendingUpgrade(BaseModel):
    candidate: Runtime
    phase: Literal[
        "staged",
        "backing_up",
        "migrating",
        "verifying",
        "rolling_back",
        "recovery_required",
    ]
    backup_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class InstallationState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format_version: Literal[1, 2] = 1
    settings: RuntimeSettings | None = None
    active: Runtime | None = None
    previous: Runtime | None = None
    pending: PendingUpgrade | None = None
    installation_id: UUID
    edition: Edition
    phase: Literal["reserved", "preparing", "ready"]
    release: ReleaseBinding
    postgres_identity: str | None = Field(default=None, pattern=r"^\d+:\d+$")

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        if (self.postgres_identity is None) != (self.phase == "reserved"):
            raise ValueError("Invalid installation phase and target binding")
        return self

    def require_edition(self, requested: Edition | None) -> None:
        if requested is not None and requested != self.edition:
            raise InstallationError(
                f"This installation is {self.edition}; rerun with that edition."
            )


@contextmanager
def installation_lock(root: Path) -> Iterator[BinaryIO]:
    """Hold the stable lock inode for the whole preparation, including child tools."""
    if sys.platform == "win32":
        raise InstallationError("Run preparation in the Linux Compose container.")
    import fcntl

    with (root / ".lock").open("a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise InstallationError("Smaug installation is already running.") from exc
        yield handle


def load_state(root: Path) -> InstallationState | None:
    try:
        return InstallationState.model_validate_json((root / "state.json").read_bytes())
    except FileNotFoundError:
        return None


def fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def save_state(root: Path, state: InstallationState) -> None:
    temporary = root / "state.tmp"
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(state.model_dump_json() + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(root / "state.json")
    fsync_directory(root)


def reserve_installation(
    root: Path, edition: Edition | None, release: ReleaseBinding
) -> InstallationState:
    state = load_state(root)
    if state is None:
        state = InstallationState(
            phase="reserved",
            edition=edition or Edition.FULL,
            installation_id=uuid4(),
            release=release,
        )
        save_state(root, state)
    state.require_edition(edition)
    return state
