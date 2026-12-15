"""Which warehouse item categories each state's return reports, from the bundled `tax_depts.json`."""

# Standard library imports
import json
from functools import cache
from importlib.resources import files

__all__ = ["reported_categories"]


@cache
def _tax_depts() -> dict[str, tuple[str, ...]]:
  raw = files("scheduled_report_aggregator.jobs.taxes_job").joinpath("tax_depts.json").read_text(encoding="utf-8")
  return {state: tuple(categories) for state, categories in json.loads(raw).items()}


def reported_categories(state: str) -> tuple[str, ...]:
  """The `ItemInformation.Category1` values *state*'s return reports (two-letter code, e.g. "WI").

  Anything outside the list is deliberately not reported: verifying item categories is out of the
  tax job's scope (owner, 2026-10-15). The list carries over from the old FTXTaxProgram.
  """
  return _tax_depts()[state.upper()]
