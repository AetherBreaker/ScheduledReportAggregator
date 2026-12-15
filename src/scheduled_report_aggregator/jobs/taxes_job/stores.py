"""The stores' legal names and FEINs for tax returns, kept in a local file because the repository is public."""

# Standard library imports
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
  # Standard library imports
  from pathlib import Path

__all__ = ["Store", "load_stores"]


@dataclass(frozen=True)
class Store:
  """A store as the tax returns name it."""

  name: str
  fein: str


def load_stores(path: Path) -> dict[str, Store]:
  """Account number (`Customers.AccountNumber`, e.g. "SFT062") -> legal name and FEIN; empty when *path* doesn't exist.

  The file is a JSON object: `{"SFT062": {"name": "...", "fein": "..."}, ...}`. A malformed file raises
  ValueError naming the account, never echoing values.
  """
  if not path.is_file():
    return {}
  stores = {}
  for account, entry in json.loads(path.read_text(encoding="utf-8-sig")).items():
    try:
      stores[str(account).strip().upper()] = Store(str(entry["name"]).strip(), str(entry["fein"]).strip())
    except (KeyError, TypeError) as e:
      msg = f"{path.name}: entry {account!r} needs a name and a fein"
      raise ValueError(msg) from e
  return stores
