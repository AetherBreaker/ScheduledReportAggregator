# Standard library imports
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

# Third party imports
import pandas as pd
from openpyxl import load_workbook

# First party imports
from scheduled_report_aggregator.jobs.taxes_job.categories import reported_categories
from scheduled_report_aggregator.jobs.taxes_job.scoring import WISCONSIN, score_workbook
from scheduled_report_aggregator.jobs.taxes_job.states import wi
from scheduled_report_aggregator.jobs.taxes_job.stores import Store
from scheduled_report_aggregator.jobs.taxes_job.workbook import load_template, write_rows

if TYPE_CHECKING:
  # Standard library imports
  from pathlib import Path

SOLD = datetime(2026, 11, 2, 13, 30)  # noqa: DTZ001 - pyodbc hands back naive datetimes
STORES = {"SFT900": Store("Example Store LLC", "990000000")}


def line(**overrides: object) -> dict[str, object]:
  """One synthetic `lines_query` row: a premium 5-pack sold for $10.00 to a store on file."""
  return {
    "line": 1,
    "invoice": 27001,
    "date": SOLD,
    "account": "SFT900",
    "customer": "Store 900",
    "address": " 1 Main St ",
    "city": "Wausau",
    "state": "wi",
    "item": "000001",
    "product": "ROBUSTO SAMPLER 5PK",
    "category": "PremiumCigars",
    "cost": Decimal("10.00"),
    "qty": Decimal(1),
    "weight": Decimal(0),
    "cigar_count": Decimal(5),
    "msa_units": Decimal(5),
    "billed_each": Decimal("2.50"),
  } | overrides


def build(*lines: dict[str, object]) -> tuple[pd.DataFrame, list[str]]:
  warnings: list[str] = []
  return wi.uniform_rows(pd.DataFrame(list(lines)), STORES, warnings), warnings


def test_cigar_sale_is_one_row_capped_at_fifty_cents_a_cigar() -> None:
  rows, _ = build(line())

  row = rows.iloc[0]
  assert (row["schedule"], row["customer_type"], row["country"], row["state"]) == ("TT-2C", "Retailer", "USA", "WI")
  assert (row["doc_date"], row["doc_number"]) == (date(2026, 11, 2), "27001")
  assert (row["name"], row["fein"], row["address"]) == ("Example Store LLC", "990000000", "1 Main St")
  assert (row["fed_desc"], row["state_desc"], row["jurisdiction"]) == ("LARGE CIGAR", "Cigar", "WI")
  assert (row["unit"], row["quantity"], row["weight_volume"], row["sticks"]) == (1, 1, 1, 5)
  assert row["price"] == row["value"] == Decimal("10.00")
  assert row["taxable"] == Decimal("2.50")  # 5 cigars at $0.50, under 71% of $10.00


def test_return_is_quantity_minus_one_with_negative_sticks_and_the_same_capped_tax() -> None:
  rows, _ = build(line(qty=Decimal(-2)))

  row = rows.iloc[0]
  assert (row["unit"], row["quantity"], row["sticks"]) == (2, -1, -10)
  assert row["value"] == Decimal("20.00")
  assert row["taxable"] == Decimal("5.00")


def test_uncapped_cigars_pay_seventy_one_percent() -> None:
  rows, _ = build(line(cigar_count=Decimal(20), msa_units=Decimal(20)))

  assert rows.iloc[0]["taxable"] == Decimal("7.10")


def test_boxed_multipacks_count_cigars_by_msa_items_per_sell_unit() -> None:
  # A carton of 10 packs of 20 little cigars: CigCountNumUnits counts the packs.
  carton = 200
  rows, warnings = build(line(category="21+ Little Cigars", product="LITTLE CIGAR CARTON", cigar_count=Decimal(10), msa_units=Decimal(carton)))

  assert rows.iloc[0]["fed_desc"] == "SMALL CIGAR"
  assert rows.iloc[0]["sticks"] == carton
  assert not any("boxed multi-packs" in w for w in warnings)


def test_boxed_multipacks_counted_like_single_packs_are_noted() -> None:
  _, warnings = build(line(category="21+ Wraps/Papers", product="CIGARILLOS 2PK BX 15CT", item="000002", cigar_count=Decimal(15), msa_units=Decimal(15)))

  assert any("boxed multi-packs" in w and "000002" in w for w in warnings)


def test_premium_cigars_ignore_a_display_sized_msa_count_and_note_it() -> None:
  three_pack = 3
  rows, warnings = build(line(cigar_count=Decimal(three_pack), msa_units=Decimal(24), item="000003"))

  assert rows.iloc[0]["sticks"] == three_pack
  assert any("larger MSAItemsPerSellUnit" in w and "000003" in w for w in warnings)


def test_mini_cigarillos_from_premium_lines_are_small_cigars() -> None:
  rows, _ = build(line(product="RYJ MINI ORIGINAL 20CT"), line(product="ASHTON PRIME MINISTER BX25"), line(product="MINICIGARILLOS TIN"))

  assert list(rows["fed_desc"]) == ["SMALL CIGAR", "LARGE CIGAR", "SMALL CIGAR"]


def test_leaf_wraps_are_noted_as_possible_tobacco_products() -> None:
  _, warnings = build(
    line(category="21+ Wraps/Papers", product="LEAF WRAPS NATURAL BX 10CT", item="000004", cigar_count=Decimal(10), msa_units=Decimal(20)),
    line(category="21+ Wraps/Papers", product="CIGARILLOS 2PK BX 15CT", item="000005", cigar_count=Decimal(15), msa_units=Decimal(30)),
  )

  (note,) = [w for w in warnings if "aren't described as cigarillos" in w]
  assert "000004" in note
  assert "000005" not in note


def test_taxed_vapor_is_five_cents_a_millilitre() -> None:
  # Two packs of three 2 ml pods.
  rows, _ = build(line(category="Prefilled Nicotine Pods", weight=Decimal("2.0"), cigar_count=Decimal(3), msa_units=Decimal(3), qty=Decimal(2)))

  row = rows.iloc[0]
  assert (row["fed_desc"], row["state_desc"], row["jurisdiction"]) == ("VAPOR PRODUC", "Vapor", "WI")
  assert row["weight_volume"] == Decimal(12)
  assert row["sticks"] == 0
  assert row["taxable"] == Decimal("0.60")


def test_untaxed_vapor_products_carry_no_tax_and_a_volume_of_one() -> None:
  rows, _ = build(line(category="T21OralNicotine", weight=Decimal("1.76"), cigar_count=Decimal(4), msa_units=Decimal(4)))

  row = rows.iloc[0]
  assert (row["jurisdiction"], row["weight_volume"], row["sticks"]) == ("Untaxed", 1, 0)
  assert row["taxable"] is None


def test_moist_snuff_carries_its_ounces_in_weight_volume_and_no_sticks() -> None:
  # A roll of ten 1.2 oz cans, taxed at 100% of the price.
  rows, _ = build(line(category="T21OralTobacco", cost=Decimal("20.00"), weight=Decimal("1.20"), cigar_count=Decimal(10), msa_units=Decimal(10)))

  row = rows.iloc[0]
  assert (row["fed_desc"], row["state_desc"]) == ("SNUFF", "Moist Snuff")
  assert row["weight_volume"] == Decimal(12)
  assert row["sticks"] == 0
  assert row["taxable"] == Decimal("20.00")


def test_store_without_legal_name_falls_back_and_is_noted() -> None:
  rows, warnings = build(line(account="SFT999", customer=" Store 999 "))

  assert (rows.iloc[0]["name"], rows.iloc[0]["fein"]) == ("Store 999", "")
  assert any("SFT999" in w and "tax stores file" in w for w in warnings)


def test_categories_no_filing_has_shown_are_noted() -> None:
  _, warnings = build(line(category="21+ Cigarillos Budget"))

  assert any("no filed return has shown" in w and "21+ Cigarillos Budget" in w for w in warnings)


def test_rows_foot_to_the_tax_the_invoice_cut_down_to_the_cent() -> None:
  # 71% of 2 x $6.50 is $9.23, or $4.615 a unit, which the invoice charges as $4.61.
  sold = line(cost=Decimal("6.50"), qty=Decimal(2), cigar_count=Decimal(20), msa_units=Decimal(20), billed_each=Decimal("4.61"))
  _, foots = build(sold)
  _, off = build(sold | {"billed_each": Decimal("4.62"), "item": "000006"})

  assert "TT101: all 1 rows foot to the Wisconsin tax charged on their invoice lines." in foots
  assert any("don't foot" in w and "000006" in w for w in off)


def test_category_rules_cover_exactly_the_wisconsin_categories() -> None:
  assert set(wi.CATEGORY_RULES) == set(reported_categories("WI"))


def save(path: Path, rows: pd.DataFrame) -> Path:
  wb = load_template(wi.TEMPLATE)
  write_rows(wb[wi.SHEET], wi.HEADER, wi.as_cells(rows), wi.NUMBER_FORMATS, data_starts=wi.DATA_STARTS)
  wb.save(path)
  return path


def test_rows_land_below_the_templates_three_header_rows_with_text_dates() -> None:
  rows, _ = build(line(), line(line=2, product="TORO 10CT"))
  ws = load_template(wi.TEMPLATE)[wi.SHEET]
  blank = [[c.value for c in r] for r in ws.iter_rows(min_row=1, max_row=3)]

  assert write_rows(ws, wi.HEADER, wi.as_cells(rows), wi.NUMBER_FORMATS, data_starts=wi.DATA_STARTS) == len(rows)
  assert [[c.value for c in r] for r in ws.iter_rows(min_row=1, max_row=3)] == blank
  assert (ws["A4"].value, ws["B4"].value, ws["C4"].value, ws["P5"].value) == ("TT-2C", "11/2/2026", "27001", "TORO 10CT")
  assert ws["B4"].number_format == ws["C4"].number_format == ws["F4"].number_format == "@"
  assert ws["A6"].value is None


def test_wisconsin_scoring_pairs_rows_and_normalises_excel_artifacts(tmp_path: Path) -> None:
  rows, _ = build(line(), line(line=2, qty=Decimal(-1)))
  generated = save(tmp_path / "gen.xlsx", rows)
  filed = save(tmp_path / "filed.xlsx", rows)
  edited = load_workbook(filed)
  edited[wi.SHEET]["Z4"] = 2.5000000000000004  # Excel's float noise
  edited[wi.SHEET]["N5"] = Decimal("99.99")
  edited.save(filed)

  lines = score_workbook(generated, filed, skip_columns=(), layout=WISCONSIN)

  assert "TT101: generated 2 rows, filed 2 | matched 2, only generated 0, only filed 0" in lines
  assert "  Z: 2/2" in lines
  assert "  N: 1/2  (N5)" in lines
  assert not any("99" in line for line in lines[1:])
