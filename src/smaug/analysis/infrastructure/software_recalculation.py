"""Declare the calculation contracts this software can upgrade from."""

from itertools import pairwise

from smaug.analysis.domain.indicators import (
    CALCULATION_CONTRACT_VERSION,
    PREVIOUS_CALCULATION_CONTRACTS,
)
from smaug.shared.runtime_release import CalculationStep, RuntimeContract

# Installed upgraders require a path between contracts and a name for its scope.
# The background synchronization recalculates every result saved under another
# contract, so the scope is always complete.
TRANSITIONS: tuple[CalculationStep, ...] = tuple(
    CalculationStep(previous=previous, target=target, indicators=("all",))
    for previous, target in pairwise(
        (*PREVIOUS_CALCULATION_CONTRACTS, CALCULATION_CONTRACT_VERSION)
    )
)


def check_contract(contract: RuntimeContract, previous: str) -> None:
    """Reject a release that differs from its image or cannot follow ``previous``."""
    if contract.calculation_contract != CALCULATION_CONTRACT_VERSION:
        raise ValueError("Unexpected target calculation contract")
    if contract.transitions != TRANSITIONS:
        raise ValueError("Runtime calculation transitions differ from image")
    contract.affected(previous)
