# Standard library imports
from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from json import dumps
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import TYPE_CHECKING

# Third party imports
import pytest

# First party imports
from scheduled_report_aggregator.environment_init_vars import SETTINGS
from scheduled_report_aggregator.jobs import base, timeclock_job
from scheduled_report_aggregator.jobs.timeclock_job import ManifestEntry, OverUnderEntry, RejectedEntry, TimeclockJob

if TYPE_CHECKING:
  # Standard library imports
  from email.message import EmailMessage

BAD_ENTRY = RejectedEntry(
  store_number=15,
  employee="0100001 - JANE DOE",
  in_time="11/30/2026 12:58 PM",
  out_time="11/28/2026 09:11 PM",
  time_worked="-39.79 Hours",
  reasons=("Out Time is before In Time", "Negative hours worked"),
)


@pytest.fixture
def job() -> TimeclockJob:
  # Bypasses __init__: in debug runs it empties the working tree's file_holding manifest and rebuilds
  # the playground symlinks. The methods under test only read class attributes and what each test sets.
  return object.__new__(TimeclockJob)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[EmailMessage]:
  outbox: list[EmailMessage] = []
  monkeypatch.setattr(timeclock_job, "batch_send_emails", outbox.extend)
  return outbox


def overunder(store: int, tmp_path: Path, over_under_hours: str = "5") -> OverUnderEntry:
  pdf, csv = tmp_path / f"{store}.pdf", tmp_path / f"{store}.csv"
  pdf.write_bytes(b"%PDF-1.4\n")
  csv.write_text("x\n")
  return OverUnderEntry(
    store=store,
    week_ending=date(2026, 11, 29),
    allotted_hours=100,
    worked_hours=Decimal(100) + Decimal(over_under_hours),
    over_under_hours=Decimal(over_under_hours),
    training_hours=Decimal(0),
    pdf_path=pdf,
    csv_path=csv,
  )


def test_load_manifest_reads_store_weeks_and_rejected_entries(tmp_path: Path):
  # Shape written by timeclock_entry_processor 3.x (checked against a real run on the 2026-12-01 report).
  manifest = tmp_path / "manifest.json"
  manifest.write_text(
    dumps(
      {
        "stores": {"15": {"2026-11-29": {"csv": "/out/SFT015/w.csv", "pdf": "/out/SFT015/w.pdf"}}},
        "rejected_entries": [
          {
            "store_number": 15,
            "employee": "0100001 - JANE DOE",
            "in_time": "11/30/2026 12:58 PM",
            "out_time": "11/28/2026 09:11 PM",
            "time_worked": "-39.79 Hours",
            "reasons": ["Out Time is before In Time", "Negative hours worked"],
          }
        ],
      }
    )
  )

  output = TimeclockJob.load_manifest(manifest)

  assert output.weeks == {15: {date(2026, 11, 29): ManifestEntry(csv=Path("/out/SFT015/w.csv"), pdf=Path("/out/SFT015/w.pdf"))}}
  assert output.rejected == [BAD_ENTRY]


@pytest.mark.parametrize(
  ("report_name", "week_ending"),
  [
    ("Automated-Schedule-Report_2026-12-01_13-01-53.csv", date(2026, 11, 29)),  # the vendor's Tuesday send
    ("Automated-Schedule-Report_2026-12-03_19-30-42.csv", date(2026, 11, 29)),  # a manual re-send later that week
  ],
)
async def test_report_week_is_the_monday_to_sunday_week_before_it_was_generated(
  job: TimeclockJob, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report_name: str, week_ending: date
):
  thursday = datetime(2026, 12, 3, 14, 0, tzinfo=SETTINGS.tz)
  monkeypatch.setattr(timeclock_job, "today", lambda tzinfo=None: thursday.replace(hour=0, minute=0))
  monkeypatch.setattr(base, "today", lambda tzinfo=None: thursday.replace(hour=0, minute=0))
  sftp = SimpleNamespace(
    listdir=lambda _path: [SimpleNamespace(filename=report_name, modified_time=1)],
    download_file=lambda _remote, write: write(b"report"),
  )
  monkeypatch.setattr(job, "ftp_session", lambda _key: nullcontext(sftp), raising=False)
  job.reports_pickup_folder = PurePosixPath("/upload/Automated Schedule Report")
  job.schedule_local_holding = tmp_path

  report = await job.get_next_timeclock_report()

  assert report.path == tmp_path / report_name
  assert report.week_ending == week_ending


def test_no_store_weeks_means_no_overunder_results(job: TimeclockJob):
  # Every entry set aside leaves an empty manifest; that must not reach the Sheets lookup.
  assert job.calculate_overunder_hours({}) == set()


def test_rejected_entries_get_their_own_alert_email(job: TimeclockJob, sent: list[EmailMessage]):
  job.send_results(set(), [BAD_ENTRY])

  assert len(sent) == 1
  body = sent[0].get_content()
  for expected in ("SFT015", "0100001 - JANE DOE", "11/30/2026 12:58 PM", "11/28/2026 09:11 PM", "-39.79 Hours", *BAD_ENTRY.reasons):
    assert expected in body
  assert sent[0]["To"] == ", ".join(TimeclockJob.email_recipients)


def test_overunder_email_notes_entries_left_out_only_for_their_store(job: TimeclockJob, sent: list[EmailMessage], tmp_path: Path):
  job.send_results({overunder(15, tmp_path), overunder(2, tmp_path)}, [BAD_ENTRY])

  bodies = {msg["Subject"][:6]: msg.get_body(("plain",)).get_content() for msg in sent if msg["Subject"].startswith("SFT")}  # type: ignore[union-attr]
  assert set(bodies) == {"SFT015", "SFT002"}
  assert "left out" in bodies["SFT015"]
  assert "left out" not in bodies["SFT002"]


def test_no_rejected_entries_sends_only_the_overunder_emails(job: TimeclockJob, sent: list[EmailMessage], tmp_path: Path):
  job.send_results({overunder(2, tmp_path)}, [])

  assert [msg["Subject"][:6] for msg in sent] == ["SFT002"]
