"""Runtime-only contract for versioned Compose installations."""

import hashlib
import os
import re
from datetime import date
from pathlib import Path
from typing import Self

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class RuntimeSettings(BaseModel):
    api_port: int = Field(ge=1, le=65535)
    web_port: int = Field(ge=1, le=65535)
    refresh: bool
    interval: int = Field(ge=60)

    @classmethod
    def from_environment(cls) -> Self:
        return cls.model_validate(
            {
                "api_port": os.getenv("API_PORT", "8000"),
                "web_port": os.getenv("WEB_PORT", "3000"),
                "refresh": os.getenv("AUTO_PRICE_REFRESH", "true"),
                "interval": os.getenv("PRICE_REFRESH_INTERVAL_SECONDS", "21600"),
            }
        )

    def render(self, compose: str, *, trial: bool = False) -> str:
        values = {
            "${API_PORT:-8000}": str(self.api_port),
            "${WEB_PORT:-3000}": str(self.web_port),
            "${AUTO_PRICE_REFRESH:-true}": str(self.refresh and not trial).lower(),
            "${PRICE_REFRESH_INTERVAL_SECONDS:-21600}": str(self.interval),
        }
        for key, value in values.items():
            compose = compose.replace(key, value)
        return compose


class IncompatibleRuntimeError(ValueError):
    """A verified release that cannot be applied to this installation."""


class CalculationStep(BaseModel):
    """One supported formula transition, ordered oldest to newest."""

    previous: str = Field(min_length=1)
    target: str = Field(min_length=1)
    indicators: tuple[str, ...] = Field(min_length=1)


class RuntimeContract(BaseModel):
    transitions: tuple[CalculationStep, ...] = ()

    def affected(self, previous: str) -> tuple[str, ...]:
        """Resolve all required changes once, in dependency order."""
        current = previous
        affected: dict[str, None] = {}
        for step in self.transitions:
            if current == self.calculation_contract:
                break
            if step.previous == current:
                affected.update(dict.fromkeys(step.indicators))
                current = step.target
        if current != self.calculation_contract:
            raise IncompatibleRuntimeError(
                "Incompatible runtime contract: calculation_contract"
            )
        return tuple(affected)

    postgres_major: int
    mongo_major: int
    postgres_image: str
    mongo_image: str
    source_parser: str
    calculation_contract: str
    code_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Manifest(BaseModel):
    version: str = Field(pattern=r"^\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}$")
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    schema_revision: str = Field(alias="schema", pattern=r"^[a-zA-Z0-9_]+$")
    software: RuntimeContract = Field(
        validation_alias=AliasChoices("software", "snapshot")
    )
    files: dict[str, str]
    images: dict[str, str]


class Runtime(BaseModel):
    """Keep the exact manifest bytes so its installation binding is reproducible."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    manifest: str
    compose: str

    @classmethod
    def installed(cls, package: Path) -> Self:
        return cls(
            manifest=(package / "release-manifest.json").read_bytes().decode(),
            compose=(package / "compose.yaml").read_bytes().decode(),
        )

    @property
    def metadata(self) -> Manifest:
        return Manifest.model_validate_json(self.manifest)

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.manifest.encode()).hexdigest()

    @model_validator(mode="after")
    def validate_runtime(self) -> Self:
        meta = self.metadata
        date.fromisoformat(meta.version[:10].replace(".", "-"))
        if not meta.version.endswith(meta.commit[:12]):
            raise ValueError("Runtime commit mismatch")
        if hashlib.sha256(self.compose.encode()).hexdigest() != meta.files.get(
            "compose.yaml"
        ):
            raise ValueError("Runtime Compose checksum mismatch")
        if set(meta.images) != {"backend", "frontend", "postgres", "mongo"}:
            raise ValueError("Missing runtime images")
        for name, image in meta.images.items():
            if not re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}", image):
                raise ValueError("Unpinned runtime image")
            if name in ("postgres", "mongo") and image != getattr(
                meta.software, name + "_image"
            ):
                raise ValueError("Database image mismatch")
        return self

    def template(self) -> str:
        result = self.compose
        for key, image in self.metadata.images.items():
            if "image: " + image + "\n" not in result:
                raise ValueError("Compose image mismatch")
            result = result.replace("image: " + image + "\n", "image: " + key + "\n")
        return result

    def check_successor(self, other: Self) -> None:
        old, new = self.metadata, other.metadata
        if new.version[:10] < old.version[:10]:
            raise ValueError("Refusing a downgrade")
        if new.version == old.version and other.digest != self.digest:
            raise ValueError("Published version changed identity")
        if self.template() != other.template():
            raise IncompatibleRuntimeError("Unsupported Compose layout change")
        new.software.affected(old.software.calculation_contract)
        for key in (
            "postgres_major",
            "mongo_major",
            "source_parser",
        ):
            if getattr(old.software, key) != getattr(new.software, key):
                raise IncompatibleRuntimeError(f"Incompatible runtime contract: {key}")
