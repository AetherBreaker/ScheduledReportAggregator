# Standard library imports
import json
from typing import TYPE_CHECKING

# Third party imports
import pytest

# First party imports
from scheduled_report_aggregator.jobs.taxes_job.stores import Store, load_stores

if TYPE_CHECKING:
  # Standard library imports
  from pathlib import Path


def test_missing_file_means_no_stores(tmp_path: Path) -> None:
  assert load_stores(tmp_path / "tax_stores.json") == {}


def test_accounts_are_normalised_and_values_trimmed(tmp_path: Path) -> None:
  path = tmp_path / "tax_stores.json"
  path.write_text(json.dumps({" sft900 ": {"name": " Example Store LLC ", "fein": "990000000"}}), encoding="utf-8")

  assert load_stores(path) == {"SFT900": Store("Example Store LLC", "990000000")}


def test_malformed_entry_names_the_account_but_not_its_values(tmp_path: Path) -> None:
  path = tmp_path / "tax_stores.json"
  path.write_text(json.dumps({"SFT900": {"name": "Secret Name LLC"}}), encoding="utf-8")

  with pytest.raises(ValueError, match="SFT900") as caught:
    load_stores(path)
  assert "Secret" not in str(caught.value)
