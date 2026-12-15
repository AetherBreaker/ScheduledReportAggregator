"""Score a generated return workbook against the one actually filed, for iterating on the schedule rules.

Output is counts and cell references only, never cell values: filed returns other than June 2026
are private, and the score has to be safe to print for any month. Rows pair up by each layout's key
columns (Michigan: invoice number and brand code; Wisconsin: document number, product and quantity
sign); columns compare after normalising what Excel and the CPA vary (dates typed as text, floats
like 0.30000000000000004, ZIP codes as numbers).
"""

# Standard library imports
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING

# Third party imports
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Callable, Iterable
  from pathlib import Path

  # Third party imports
  from openpyxl.worksheet.worksheet import Worksheet


__all__ = ["MICHIGAN", "WISCONSIN", "Layout", "score_workbook"]

CENT = Decimal("0.01")
FINE = Decimal("0.0001")
NOISE = Decimal("1E-9")  # below float noise: Excel stores 0.05 * 0.7 as 0.034999999999999996
REFS_SHOWN = 8


def _date(v: object) -> object:
  if isinstance(v, datetime):
    return v.date()
  if isinstance(v, str):
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
      try:
        return datetime.strptime(v.strip(), fmt).date()  # noqa: DTZ007 - calendar dates, no zone
      except ValueError:
        pass
  return v


def _money(v: object) -> object:
  try:
    return None if v in (None, "") else Decimal(str(v)).quantize(NOISE, ROUND_HALF_UP).quantize(CENT, ROUND_HALF_UP)
  except InvalidOperation:
    return str(v)


def _number(v: object) -> object:
  try:
    return None if v in (None, "") else Decimal(str(v)).quantize(FINE, ROUND_HALF_UP).normalize()
  except InvalidOperation:
    return str(v)


def _text(v: object) -> str:
  return "" if v is None else str(v).strip().upper()


@dataclass(frozen=True)
class Layout:
  """Where one state's schedule rows sit and how they pair up and compare."""

  header_text: str  # column A of the header row, upper-cased
  data_offset: int  # data starts this many rows below the header row
  width: int  # columns scored, from A
  key: tuple[int, ...]  # 0-based columns that pair a generated row with a filed one
  normalise: dict[str, Callable[[object], object]] = field(default_factory=dict)  # by column letter; others compare as text


MICHIGAN = Layout(
  "BRAND CODE",
  2,
  14,
  (5, 0),
  {"A": lambda v: _text(v)[:3], "D": _date, "E": _date, "L": _money, "M": lambda v: int(v) if isinstance(v, int | float) else 0, "N": _money},
)
WISCONSIN = Layout(
  "SCHEDULE CODE",
  3,
  26,
  (2, 15, 23),
  {"B": _date, "N": _money, "R": _number, "U": _number, "V": _number, "W": _money, "X": _number, "Y": _number, "Z": _money},
)


def _rows(ws: Worksheet, layout: Layout) -> dict[tuple[str, ...], tuple[int, list[object]]]:
  """The sheet's schedule rows keyed by the layout's key columns plus an occurrence count, with their sheet row numbers."""
  header = next((r for r in range(1, ws.max_row + 1) if _text(ws.cell(r, 1).value) == layout.header_text), None)
  if header is None:
    return {}
  seen: Counter[tuple[str, ...]] = Counter()
  keyed = {}
  first = header + layout.data_offset
  for number, row in enumerate(ws.iter_rows(min_row=first, max_col=layout.width, values_only=True), start=first):
    if all(v in (None, "") for v in row):
      continue
    values = [layout.normalise.get(get_column_letter(c), _text)(v) for c, v in enumerate(row, start=1)]
    key = tuple(str(values[k]) for k in layout.key)
    keyed[(*key, str(seen[key]))] = (number, values)
    seen[key] += 1
  return keyed


def score_workbook(generated: Path, filed: Path, skip_columns: Iterable[str] = ("B", "C"), layout: Layout = MICHIGAN) -> list[str]:
  """Per-sheet match counts of *generated* against *filed*; mismatches are listed as cells of the filed sheet."""
  ours, theirs = load_workbook(generated), load_workbook(filed, data_only=True)  # the CPA types formulas such as =+D7
  skip = set(skip_columns)
  lines = [f"{filed.name} (columns {', '.join(sorted(skip)) or 'none'} not scored)"]
  for sheet in theirs.sheetnames:
    if sheet not in ours.sheetnames or sheet == "Instructions":
      continue
    gen, fil = _rows(ours[sheet], layout), _rows(theirs[sheet], layout)
    if not gen and not fil:
      continue
    both = gen.keys() & fil.keys()
    lines.append(
      f"{sheet}: generated {len(gen)} rows, filed {len(fil)} | matched {len(both)}, "
      f"only generated {len(gen.keys() - both)}, only filed {len(fil.keys() - both)}"
    )
    if only_filed := sorted(fil[k][0] for k in fil.keys() - both):
      lines.append(
        f"  filed rows with no generated match: {', '.join(map(str, only_filed[:REFS_SHOWN]))}{' ...' if len(only_filed) > REFS_SHOWN else ''}"
      )
    for c in range(layout.width):
      letter = get_column_letter(c + 1)
      if letter in skip or not both:
        continue
      bad = sorted(fil[k][0] for k in both if gen[k][1][c] != fil[k][1][c])
      refs = ", ".join(f"{letter}{n}" for n in bad[:REFS_SHOWN]) + (" ..." if len(bad) > REFS_SHOWN else "")
      lines.append(f"  {letter}: {len(both) - len(bad)}/{len(both)}" + (f"  ({refs})" if bad else ""))
  return lines
