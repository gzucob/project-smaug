"""RoutedDataSource: sends CAPITAL to the FRE source, statements to the default."""

from collections.abc import Sequence
from pathlib import Path

from smaug.ingestion.domain.ports import RawFetchResult
from smaug.ingestion.domain.runs import ParserIdentity
from smaug.ingestion.infrastructure.routed_source import RoutedDataSource
from smaug.shared.artifacts import SourceArtifact


class FakeSource:
    def __init__(self, name: str) -> None:
        self.name = name
        self.parser_identity = ParserIdentity(f"test.{name}", 1)
        self.calls: list[tuple[str, str]] = []

    async def fetch(self, ticker: str, module: str) -> Sequence[RawFetchResult]:
        self.calls.append((ticker, module))
        return [
            RawFetchResult(
                module=module,
                source=self.name,
                request={"source": self.name},
                http_status=200,
                payload={},
            )
        ]


async def test_routes_a_known_module_to_its_own_source() -> None:
    capital, statements = FakeSource("fre"), FakeSource("dfp")
    router = RoutedDataSource({"CAPITAL": capital}, default=statements)

    results = await router.fetch("PETR4", "CAPITAL")

    assert results[0].request["source"] == "fre"
    assert capital.calls == [("PETR4", "CAPITAL")]
    assert statements.calls == []


async def test_routes_every_other_module_to_the_default() -> None:
    capital, statements = FakeSource("fre"), FakeSource("dfp")
    router = RoutedDataSource({"CAPITAL": capital}, default=statements)

    results = await router.fetch("PETR4", "DRE")

    assert results[0].request["source"] == "dfp"
    assert capital.calls == []


async def test_module_routing_is_case_insensitive() -> None:
    capital, statements = FakeSource("fre"), FakeSource("dfp")
    router = RoutedDataSource({"CAPITAL": capital}, default=statements)

    await router.fetch("PETR4", "capital")

    assert capital.calls == [("PETR4", "capital")]


def test_reports_each_selected_parser_identity_once() -> None:
    capital, statements = FakeSource("fre"), FakeSource("dfp")
    router = RoutedDataSource({"CAPITAL": capital}, default=statements)

    assert router.parser_identities(("DRE", "BPA", "CAPITAL")) == (
        statements.parser_identity,
        capital.parser_identity,
    )


async def test_routes_archive_acquisition_and_cache_identity_to_the_selected_source(
    tmp_path: Path,
) -> None:
    archive = SourceArtifact("sha256:abc", "abc", 42, tmp_path / "fre.zip")

    class ArchiveSource(FakeSource):
        async def artifact(self) -> SourceArtifact:
            return archive

    capital = ArchiveSource("fre")
    statements = FakeSource("dfp")
    router = RoutedDataSource(
        {"CAPITAL": capital, "EVENT": capital}, default=statements
    )

    assert await router.artifact_for("capital") == archive
    assert await router.artifact_for("DRE") is None
    capital_key = router.cache_key("CAPITAL")
    assert capital_key is not None
    assert capital_key.startswith("test.fre:")
    assert router.cache_key("event") == capital_key
    assert router.cache_key("DRE") is None
