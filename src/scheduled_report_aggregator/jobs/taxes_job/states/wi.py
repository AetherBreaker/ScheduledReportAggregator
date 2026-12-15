"""Wisconsin's monthly TT-101 (Uniform Tobacco and Vapor Products Transaction Schedule), built from the warehouse database.

We are an out-of-state distributor, so the schedule lists only what we ship into Wisconsin: one row
per invoice line to our Wisconsin stores, transaction code 2C, customer type Retailer. Receipts
(codes 1A-1D) are not reported (TT-100 instructions; the CPA's June and November 2026 filings).

Two steps, kept apart so Iowa (the same uniform fields in a different sheet) can share the first:
1. `uniform_rows`: the month's invoice lines as uniform transaction rows (UNIFORM_FIELDS);
2. `as_cells`: those rows in the column order of the TT101 sheet of Wisconsin's import template.

Tax (TT-100 instructions): cigars the lower of 71% of the cost or $0.50 a cigar; moist snuff 100% of
the price; vapor products $0.05 a millilitre; devices sold without liquid untaxed. The "Extended
Taxable Amount" column carries that tax, as the CPA's filings do. Rules were fitted to the CPA's
November 2026 import file; CATEGORY_RULES marks the categories no filing has shown yet.

The quantity columns follow the CPA's accepted filings rather than the letter of the TT-101
instructions: Unit is the line's sell units, Quantity +1 (-1 for a return), Weight/Volume the line's
total millilitres (taxed vapor) or ounces (snuff, pipe tobacco) and 1 for anything else, Stick Count
the line's cigars (cigar rows only).
"""

# Standard library imports
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal
from math import isnan
from typing import TYPE_CHECKING

# Third party imports
import pandas as pd
from pypika import MSSQLQuery, Parameter, Tables

# First party imports
from scheduled_report_aggregator.jobs.taxes_job.categories import reported_categories
from scheduled_report_aggregator.jobs.taxes_job.workbook import TemplateSpec

if TYPE_CHECKING:
  # Third party imports
  import pyodbc
  from pypika.queries import QueryBuilder

  # First party imports
  from scheduled_report_aggregator.jobs.taxes_job.stores import Store
  from scheduled_report_aggregator.jobs.taxes_job.workbook import CellValue


__all__ = ["DATA_STARTS", "HEADER", "NUMBER_FORMATS", "SHEET", "TEMPLATE", "WisconsinSchedule", "as_cells", "build_schedule", "uniform_rows"]

WI_CATEGORIES = reported_categories("WI")

# The import template is only published inside My Tax Account, so there is no live copy to check;
# the bundled one is the CPA's November 2026 download with its data rows removed.
TEMPLATE = TemplateSpec("wi", "WI_TT-101_Import_Template.xlsx", None, 3)
SHEET = "TT101"
# Row 1 of the TT101 sheet; "Document" spans B:C (Date, Number on row 2), and data starts on row 4.
HEADER = (
  "Schedule Code", "Document", "", "Type of Customer", "Purchased From, Sold To, Ship/Bill To", "Customer FEIN",
  "Address", "City", "Country", "State", "Federal Description Code", "State Description Code", "MSA Status", "Price",
  "Tax Jurisdiction", "Product Description", "Manufacturer", "Manufacturer FEIN", "Brand Family", "Unit Description",
  "Unit", "Weight/", "Value", "Quantity", "Stick Count", "Extended Taxable Amount",
)  # fmt: skip
DATA_STARTS = 3  # rows below the header row

# The uniform transaction fields, in the TT101 sheet's column order.
UNIFORM_FIELDS = (
  "schedule", "doc_date", "doc_number", "customer_type", "name", "fein", "address", "city", "country", "state",
  "fed_desc", "state_desc", "msa", "price", "jurisdiction", "product", "manufacturer", "manufacturer_fein", "brand",
  "unit_desc", "unit", "weight_volume", "value", "quantity", "sticks", "taxable",
)  # fmt: skip
NUMBER_FORMATS = tuple("@" if f in {"doc_date", "doc_number", "fein"} else None for f in UNIFORM_FIELDS)

CIGAR_RATE, CIGAR_CAP, VAPOR_RATE = Decimal("0.71"), Decimal("0.50"), Decimal("0.05")
TAXED, UNTAXED = "WI", "Untaxed"

# What the CPA's filings put in the columns that never vary for us.
SCHEDULE, CUSTOMER_TYPE, COUNTRY, MSA_STATUS = "TT-2C", "Retailer", "USA", "N/A"
MANUFACTURER, MANUFACTURER_FEIN, BRAND, UNIT_DESCRIPTION = "OTHER MANUFACTURER", 123456789, "OTHER BRAND", "ECH"


# Which catalogue column counts the cigars in one sell unit. The budget lines sell by the box of
# multi-packs: MSAItemsPerSellUnit counts its cigars (a box of 15 two-packs: 30), CigCountNumUnits its
# packs (15). Premium boxes, tins and samplers are the other way round: CigCountNumUnits counts the
# cigars, and MSAItemsPerSellUnit sometimes a whole display (24 for eight 3-packs), which the CPA's
# November worksheet corrected by hand to CigCountNumUnits every time.
BY_PACK, BY_BOX = "cigar_count", "msa_units"


@dataclass(frozen=True)
class Treatment:
  """How one warehouse category is described and taxed on the schedule."""

  fed: str  # Federal Description Code
  kind: str  # State Description Code: Cigar, Moist Snuff, OTP or Vapor
  taxed: bool  # Tax Jurisdiction WI; otherwise Untaxed (vapor devices sold without liquid)
  confirmed: bool = True  # a filed return has shown it
  cigars: str = BY_PACK  # the catalogue column counting a sell unit's cigars (cigar rows only)


CIGAR, SNUFF, OTP, VAPOR = "Cigar", "Moist Snuff", "OTP", "Vapor"
SMALL_CIGAR, LARGE_CIGAR = "SMALL CIGAR", "LARGE CIGAR"
CATEGORY_RULES = {
  "21+ Little Cigars": Treatment(SMALL_CIGAR, CIGAR, taxed=True, cigars=BY_BOX),
  "21+ Wraps/Papers": Treatment(SMALL_CIGAR, CIGAR, taxed=True, cigars=BY_BOX),
  "Premium Cigar Budget": Treatment(LARGE_CIGAR, CIGAR, taxed=True),
  "Premium Point Cigars": Treatment(LARGE_CIGAR, CIGAR, taxed=True),
  "PremiumCigars": Treatment(LARGE_CIGAR, CIGAR, taxed=True),
  "T21OralTobacco": Treatment("SNUFF", SNUFF, taxed=True),
  "Disposable Vapes": Treatment("VAPOR PRODUC", VAPOR, taxed=True),
  "PreHerb Controlled": Treatment("VAPOR PRODUC", VAPOR, taxed=True),
  "Prefilled Nicotine Pods": Treatment("VAPOR PRODUC", VAPOR, taxed=True),
  "Batteries": Treatment("VAPOR PRODUC", VAPOR, taxed=False),
  "T21OralNicotine": Treatment("VAPOR PRODUC", VAPOR, taxed=False),
  # No filed return has shown these yet: best guesses, flagged in the review notes when they occur.
  "21+ Cigarillos Budget": Treatment(SMALL_CIGAR, CIGAR, taxed=True, confirmed=False, cigars=BY_BOX),
  "Bag Tobacco": Treatment("PIPE TOBACCO", OTP, taxed=True, confirmed=False),
  "Dispos 0Nic": Treatment("VAPOR PRODUC", VAPOR, taxed=True, confirmed=False),
  "PreHerb": Treatment("VAPOR PRODUC", VAPOR, taxed=True, confirmed=False),
  "Ecig Coils & Pods": Treatment("VAPOR PRODUC", VAPOR, taxed=False, confirmed=False),
  "Ecigarette Accessories": Treatment("VAPOR PRODUC", VAPOR, taxed=False, confirmed=False),
  "Vapor Devices": Treatment("VAPOR PRODUC", VAPOR, taxed=False, confirmed=False),
}
# The CPA files the mini cigarillos of the premium lines as small cigars (federally, cigars of at most
# 3 lb a thousand); the catalogue has no weights, so the description decides. "MINISTER" doesn't count.
MINI = re.compile(r"\bMINI(?:S|ATURE|CIGARILLOS?)?\b", re.IGNORECASE)
CIGARILLO = re.compile(r"CIGARILLO|\bRILLOS?\b", re.IGNORECASE)

RULES_TO_CONFIRM = (
  (
    "Returned items (negative quantities) are taxed by the same rule as sales, $0.50 cap included; the CPA's "
    "worksheet formula always took 71% of the price on those rows."
  ),
  (
    "Moist snuff rows carry their ounces in Weight/Volume and no Stick Count, per the TT-101 instructions (stick "
    "counts are for cigars); the CPA's filings put the ounces in Stick Count and 1 in Weight/Volume."
  ),
  (
    "The bundled TT101 template was resaved by openpyxl, which drops the sheet's drop-down lists; confirm My Tax "
    "Account accepts the file before relying on it."
  ),
)


# ---- the query ----------------------------------------------------------------------------------

OD, OH, C, II = Tables("OrderDetails", "OrderHeader", "Customers", "iteminformation")


def lines_query() -> QueryBuilder:
  """Every invoiced line shipped to Wisconsin in the month (bind the two `?`), in Wisconsin's categories.

  Joins only what a line has one of (its order, customer and item), so no line can repeat: the old
  FTXTaxProgram joined every ItemPackages row of the item and duplicated lines.
  """
  return (
    MSSQLQuery.from_(OD)
    .join(OH).on(OD.OrderID == OH.Row_ID)
    .join(C).on(OH.CustomerID == C.Row_ID)
    .join(II).on(OD.ItemRowID == II.Row_ID)
    .where(OH.OrderStatus == "Invoiced")
    .where(OH.InvoicedDate >= Parameter("?"))
    .where(OH.InvoicedDate < Parameter("?"))
    .where(OH.ShipToState == "WI")
    .where(II.Category1.isin(WI_CATEGORIES))
    .where(OD.ItemCost * OD.InvoiceQty != 0)
    .select(
      OD.Row_ID.as_("line"),
      OH.Row_ID.as_("invoice"),
      OH.InvoicedDate.as_("date"),
      C.AccountNumber.as_("account"),
      C.CustomerName.as_("customer"),
      OH.ShipToAddress1.as_("address"),
      OH.ShipToCity.as_("city"),
      OH.ShipToState.as_("state"),
      II.ItemNumber.as_("item"),
      II.ItemDesc.as_("product"),
      II.Category1.as_("category"),
      OD.ItemCost.as_("cost"),
      OD.InvoiceQty.as_("qty"),
      II.ItemWeight.as_("weight"),
      II.CigCountNumUnits.as_("cigar_count"),
      II.MSAItemsPerSellUnit.as_("msa_units"),
      OD.ItemTax.as_("billed_each"),  # the Wisconsin tax the invoice charged a unit, rounded to the cent
    )
    .orderby(OH.InvoicedDate, OH.Row_ID, OD.Row_ID)
  )  # fmt: skip


# ---- step 1: invoice lines to uniform rows --------------------------------------------------------


@dataclass
class WisconsinSchedule:
  """The TT101 rows (frame with UNIFORM_FIELDS) and the reviewer's notes."""

  rows: pd.DataFrame
  warnings: list[str] = field(default_factory=list)


def _number(value: object) -> Decimal:
  if value is None or (isinstance(value, float) and isnan(value)):
    return Decimal(0)
  return Decimal(str(value))


def _text(value: object) -> str:
  return "" if value is None or (isinstance(value, float) and isnan(value)) else str(value).strip()


type Line = dict[str, object]  # one row of `lines_query`


def _cigars_per_unit(line: Line, rule: Treatment) -> Decimal:
  """The cigars in one sell unit, from the rule's catalogue column, else the other one."""
  count = _number(line[rule.cigars])
  return count if count > 0 else max(_number(line[BY_PACK if rule.cigars == BY_BOX else BY_BOX]), Decimal(0))


def _fed(line: Line, rule: Treatment) -> str:
  return SMALL_CIGAR if rule.fed == LARGE_CIGAR and MINI.search(_text(line["product"])) else rule.fed


def _row(line: Line, rule: Treatment, stores: dict[str, Store]) -> dict[str, object]:
  qty = _number(line["qty"])
  units, sign = abs(qty), (1 if qty > 0 else -1)
  value = abs(_number(line["cost"]) * qty)
  weight, count = _number(line["weight"]), _number(line["cigar_count"])
  store = stores.get(_text(line["account"]).upper())

  sticks, volume, taxable = Decimal(0), Decimal(1), None
  if rule.kind == CIGAR:
    sticks = _cigars_per_unit(line, rule) * qty
  if rule.taxed and rule.kind != CIGAR and weight > 0:
    # ItemWeight is per pod, device or can (millilitres or ounces); CigCountNumUnits the pods or cans in a pack.
    volume = weight * (count if count > 0 else 1) * units
  if rule.taxed:
    taxable = {
      CIGAR: min(CIGAR_RATE * value, CIGAR_CAP * abs(sticks)) if sticks else CIGAR_RATE * value,
      SNUFF: value,
      OTP: CIGAR_RATE * value,
      VAPOR: VAPOR_RATE * volume if weight > 0 else Decimal(0),
    }[rule.kind]
  sold = line["date"]

  return {
    "schedule": SCHEDULE,
    "doc_date": sold.date() if isinstance(sold, datetime) else sold,
    "doc_number": _text(line["invoice"]),
    "customer_type": CUSTOMER_TYPE,
    "name": store.name if store else _text(line["customer"]),
    "fein": store.fein if store else "",
    "address": _text(line["address"]),
    "city": _text(line["city"]),
    "country": COUNTRY,
    "state": _text(line["state"]).upper(),
    "fed_desc": _fed(line, rule),
    "state_desc": rule.kind,
    "msa": MSA_STATUS,
    "price": value,
    "jurisdiction": TAXED if rule.taxed else UNTAXED,
    "product": _text(line["product"]),
    "manufacturer": MANUFACTURER,
    "manufacturer_fein": MANUFACTURER_FEIN,
    "brand": BRAND,
    "unit_desc": UNIT_DESCRIPTION,
    "unit": int(units),
    "weight_volume": volume,
    "value": value,
    "quantity": sign,
    "sticks": int(sticks),
    "taxable": taxable,
  }


ITEMS_SHOWN = 10  # per review note


def _items(lines: list[Line]) -> str:
  shown = sorted({_text(line["item"]) for line in lines})
  return ", ".join(shown[:ITEMS_SHOWN]) + (f" and {len(shown) - ITEMS_SHOWN} more" if len(shown) > ITEMS_SHOWN else "")


CENT = Decimal("0.01")


def _footing(lines: list[Line], rows: list[dict[str, object]]) -> str:
  """Whether each row's tax foots to the tax its invoice line charged the store.

  The invoice charges each unit's tax cut down to the cent (every November 2026 line does), so a row
  foots when its tax a unit, cut down the same way, is what the invoice charged a unit.
  """
  off = [
    line
    for line, row in zip(lines, rows, strict=True)
    if (_number(row["taxable"]) / abs(_number(line["qty"]))).quantize(CENT, ROUND_DOWN) != _number(line["billed_each"])
  ]
  if not off:
    return f"TT101: all {len(rows)} rows foot to the Wisconsin tax charged on their invoice lines."
  return (
    f"TT101: {len(off)} of {len(rows)} rows don't foot to the Wisconsin tax charged on their invoice lines (items "
    f"{_items(off)}); either the invoice charged the wrong tax or this schedule's rule for those items is wrong."
  )


def uniform_rows(lines: pd.DataFrame, stores: dict[str, Store], warnings: list[str]) -> pd.DataFrame:
  """The month's lines (from `lines_query`) as TT-2C rows, noting what the reviewer must check."""
  records: list[Line] = [{str(k): v for k, v in r.items()} for r in lines.to_dict("records")]
  ruled = [(line, CATEGORY_RULES[_text(line["category"])]) for line in records]
  built = [_row(line, rule, stores) for line, rule in ruled]
  rows = pd.DataFrame(built, columns=list(UNIFORM_FIELDS))
  warnings.append(_footing(records, built))

  accounts = [_text(line["account"]).upper() for line in records]
  if missing := sorted(set(accounts) - set(stores)):
    warnings.append(
      f"TT101: no legal name or FEIN on file for {', '.join(missing)} ({sum(a in missing for a in accounts)} rows): they carry "
      "the warehouse customer name and a blank FEIN, which the import rejects. Add them to the tax stores file."
    )
  if unconfirmed := [line for line, rule in ruled if not rule.confirmed]:
    warnings.append(
      f"TT101: {len(unconfirmed)} rows in categories no filed return has shown yet "
      f"({', '.join(sorted({_text(line['category']) for line in unconfirmed}))}); check their description codes and tax."
    )
  cigars = [(line, rule) for line, rule in ruled if rule.kind == CIGAR]
  if uncounted := [line for line, rule in cigars if _cigars_per_unit(line, rule) == 0]:
    warnings.append(f"TT101: {len(uncounted)} cigar rows have no cigar count, so the $0.50 cap can't apply (items {_items(uncounted)}).")
  same = [line for line, rule in cigars if rule.cigars == BY_BOX and _number(line[BY_BOX]) == _number(line[BY_PACK])]
  if same:
    warnings.append(
      f"TT101: {len(same)} rows of boxed multi-packs have MSAItemsPerSellUnit equal to CigCountNumUnits (items "
      f"{_items(same)}): if a box holds packs of 2 or more, MSAItemsPerSellUnit should count every cigar in it, "
      "and until it does the stick count and the $0.50 cap are short."
    )
  if display := [line for line, rule in cigars if rule.cigars == BY_PACK and _number(line[BY_BOX]) > _number(line[BY_PACK]) > 0]:
    warnings.append(
      f"TT101: {len(display)} premium cigar rows have a larger MSAItemsPerSellUnit than CigCountNumUnits (items "
      f"{_items(display)}); the stick count uses CigCountNumUnits, as the CPA corrected these by hand."
    )
  if leaf := [line for line, _ in cigars if _text(line["category"]) == "21+ Wraps/Papers" and not CIGARILLO.search(_text(line["product"]))]:
    warnings.append(
      f"TT101: {len(leaf)} Wraps/Papers rows aren't described as cigarillos (items {_items(leaf)}); leaf wraps may "
      "be tobacco products (71% of list price, no $0.50 cap) rather than small cigars."
    )
  if unweighed := [line for line, rule in ruled if rule.kind == VAPOR and rule.taxed and _number(line["weight"]) <= 0]:
    warnings.append(f"TT101: {len(unweighed)} taxed vapor rows have no ItemWeight, so no millilitres and no tax (items {_items(unweighed)}).")
  return rows


def _fetch(cursor: pyodbc.Cursor, query: QueryBuilder, start: date, end: date) -> pd.DataFrame:
  """Run *query* for [start, end) and keep pyodbc's Decimals (`from_records` doesn't coerce to float)."""
  cursor.execute(query.get_sql(), start, end)
  return pd.DataFrame.from_records([tuple(r) for r in cursor.fetchall()], columns=[d[0] for d in cursor.description])


def build_schedule(cursor: pyodbc.Cursor, period_start: date, stores: dict[str, Store]) -> WisconsinSchedule:
  """The TT101 rows for the month starting *period_start*."""
  start = period_start.replace(day=1)
  end = date(start.year + start.month // 12, start.month % 12 + 1, 1)
  warnings: list[str] = []
  rows = uniform_rows(_fetch(cursor, lines_query(), start, end), stores, warnings)
  return WisconsinSchedule(rows, [*warnings, *RULES_TO_CONFIRM])


# ---- step 2: uniform rows to the TT101 sheet -------------------------------------------------------


def as_cells(rows: pd.DataFrame) -> list[tuple[CellValue, ...]]:
  """*rows* as TT101 cell values: dates as m/d/yyyy text, as the CPA's accepted filings have them."""
  frame = rows[list(UNIFORM_FIELDS)].astype(object)
  cells = [list(r) for r in frame.where(frame.notna(), None).itertuples(index=False)]
  at = UNIFORM_FIELDS.index("doc_date")
  for row in cells:
    sold = row[at]
    row[at] = f"{sold.month}/{sold.day}/{sold.year}" if isinstance(sold, date) else sold
  return [tuple(row) for row in cells]
