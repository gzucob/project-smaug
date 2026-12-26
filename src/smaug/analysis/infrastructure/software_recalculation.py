"""Publish only the formula changes registered by the target software."""

from collections.abc import Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smaug.analysis.domain.indicators import CALCULATION_CONTRACT_VERSION
from smaug.shared.runtime_release import CalculationStep, RuntimeContract

# New calculation contracts ship their ordered changes and local analysis
# handlers together. Never run commands or SQL from release metadata.
TRANSITIONS: tuple[CalculationStep, ...] = ()
HANDLERS: dict[str, Callable[[AsyncSession], Awaitable[None]]] = {}


def required_indicators(contract: RuntimeContract, previous: str) -> tuple[str, ...]:
    """Reject missing handlers and discrepancies with the installed image."""
    if contract.calculation_contract != CALCULATION_CONTRACT_VERSION:
        raise ValueError("Unexpected target calculation contract")
    if contract.transitions != TRANSITIONS:
        raise ValueError("Runtime calculation transitions differ from image")
    affected = contract.affected(previous)
    if set(affected).difference(HANDLERS):
        raise ValueError("Missing software recalculation handler")
    return affected


async def recalculate(
    sessions: async_sessionmaker[AsyncSession], contract: RuntimeContract, previous: str
) -> None:
    """Commit the affected groups together, independently of source checkpoints."""
    affected = required_indicators(contract, previous)
    if not affected:
        return
    async with sessions.begin() as session:
        for indicator in affected:
            await HANDLERS[indicator](session)
        await session.execute(
            text("UPDATE ui_data_revision SET generation = generation + 1 WHERE id = 1")
        )
