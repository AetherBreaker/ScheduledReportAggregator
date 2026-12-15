"""Which warehouse item categories each state's return reports."""

# Standard library imports
from typing import Final

__all__ = ["REPORTED_CATEGORIES", "reported_categories"]

# `ItemInformation.Category1` values by state, carried over from the old FTXTaxProgram's tax_depts.json.
# Each state's list stands alone: one state adding or dropping a category doesn't touch the others.
REPORTED_CATEGORIES: Final[dict[str, tuple[str, ...]]] = {
  "MI": (
    "21+ Cigarillos Budget",
    "21+ Little Cigars",
    "21+ Wraps/Papers",
    "Bag Tobacco",
    "Premium Cigar Budget",
    "Premium Point Cigars",
    "PremiumCigars",
    "T21OralTobacco",
  ),
  "WI": (
    "21+ Cigarillos Budget",
    "21+ Little Cigars",
    "21+ Wraps/Papers",
    "Bag Tobacco",
    "Batteries",
    "Dispos 0Nic",
    "Disposable Vapes",
    "Ecig Coils & Pods",
    "Ecigarette Accessories",
    "Prefilled Nicotine Pods",
    "PreHerb",
    "PreHerb Controlled",
    "Premium Cigar Budget",
    "Premium Point Cigars",
    "PremiumCigars",
    "T21OralNicotine",
    "T21OralTobacco",
    "Vapor Devices",
  ),
  "IA": (
    "21+ Cigarillos Budget",
    "21+ Little Cigars",
    "21+ Wraps/Papers",
    "Bag Tobacco",
    "Batteries",
    "Dispos 0Nic",
    "Disposable Vapes",
    "Ecig Coils & Pods",
    "Ecigarette Accessories",
    "Prefilled Nicotine Pods",
    "PreHerb",
    "PreHerb Controlled",
    "Premium Cigar Budget",
    "Premium Point Cigars",
    "PremiumCigars",
    "T21OralNicotine",
    "T21OralTobacco",
    "Vapor Devices",
  ),
  "OH": (
    "Batteries",
    "Disposable Vapes",
    "Ecig Coils & Pods",
    "Ecigarette Accessories",
    "Prefilled Nicotine Pods",
    "Vape Liquid",
    "Vapor Devices",
  ),
}


def reported_categories(state: str) -> tuple[str, ...]:
  """The `ItemInformation.Category1` values *state*'s return reports (two-letter code, e.g. "WI").

  Anything outside the list is deliberately not reported: verifying item categories is out of the
  tax job's scope (owner, 2026-10-15).
  """
  return REPORTED_CATEGORIES[state.upper()]
