"""Weekly timeclock job: processes schedule reports and alerts stores over/under allotted hours."""

if __name__ == "__main__":
  # First party imports
  from aeth_ext.logging.init import init_logging

  init_logging()

# Standard library imports
from asyncio import StreamReader, create_subprocess_exec
from asyncio.tasks import create_task, gather
from atexit import register
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from json import load
from logging import getLogger
from multiprocessing import Queue
from multiprocessing.managers import BaseManager
from os import environ
from pathlib import Path
from re import compile
from secrets import token_bytes
from shutil import get_terminal_size, which
from subprocess import PIPE, CalledProcessError
from sys import executable, stderr as sys_stderr, stdout as sys_stdout
from typing import TYPE_CHECKING, NamedTuple, Self, TextIO, override

# Third party imports
from dateutil.relativedelta import relativedelta
from dateutil.rrule import DAILY, MO, SA, SU, WEEKLY, rrule
from gspread.auth import authorize
from gspread.http_client import BackOffHTTPClient
from gspread.utils import DateTimeOption, Dimension, ValueRenderOption
from pandas import notna, read_csv

# First party imports
from aeth_ext.central_log_server.client import AsyncioQueueDrainer
from aeth_ext.types import EmailMessageParts
from aeth_ext.utils import batch_send_emails, prepare_email_message, today
from scheduled_report_aggregator.environment_init_vars import CWD, SCRATCH_DIR, SETTINGS
from scheduled_report_aggregator.jobs.base import CanRescheduleJobError, JobBase
from scheduled_report_aggregator.jobs.timeclock_job.allotted_hours_model import AllottedHoursModel

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Sequence
  from re import Pattern
  from types import TracebackType

  # Third party imports
  from gspread.client import Client

  # First party imports
  from scheduled_report_aggregator.custom_types import StoreNum

logger = getLogger(__name__)

__all__ = ["TimeclockJob"]

TIMECLOCK_PLAYGROUND = SCRATCH_DIR / "timeclock_playground"
SUBPROCESS_EMPLOYEE_INPUT = TIMECLOCK_PLAYGROUND / "employee_input"
SUBPROCESS_FONT_INPUT = TIMECLOCK_PLAYGROUND / "font_input"
SUBPROCESS_OUTPUT_FOLDER = TIMECLOCK_PLAYGROUND / "output"

SUBPROCESS_PERSISTED_DATA_FOLDER = TIMECLOCK_PLAYGROUND / "persisted_data"

SUBPROCESS_MANIFEST_PATH = TIMECLOCK_PLAYGROUND / "manifest.json"


def newest_manual_employee_list() -> Path:
  """Returns the most recently modified CSV in the timeclock employee-input folder.

  Resolved per run rather than once at module scope. At module scope this ran during import --
  before `initialize()` had configured logging or alerting -- so on a fresh volume (or an empty
  input folder) it crashed the process with a bare stderr traceback pointing at a pydantic
  `default_factory` lambda, with no log line and no alert. It also froze the choice for the
  container's whole multi-week life, so an operator dropping in an updated list was silently
  ignored by every later run.

  Raises:
    CanRescheduleJobError: The folder is missing or holds no files, so this run cannot proceed but
      a later one may.
  """
  try:
    return max(SETTINGS.timeclock_employee_input_loc.iterdir(), key=lambda f: f.stat().st_mtime)
  except (OSError, ValueError) as e:
    # OSError: the folder is absent or unreadable. ValueError: `max()` on an empty folder.
    raise CanRescheduleJobError(f"no employee list available in {SETTINGS.timeclock_employee_input_loc}", count_error=True) from e


def assemble_schedule_report_filename_pattern(now: datetime | None = None) -> Pattern[str]:
  """Regex matching schedule reports whose generation date falls in `now`'s Sunday-Saturday week.

  The filename's dash-separated ISO date (`Automated-Schedule-Report_2026-08-25_12-01-18.csv`) lets
  the week's seven dates be enumerated wholesale, so no year/month/day cross-product is needed and
  no out-of-week date can slip through at a month or year boundary.
  """
  now = today(tzinfo=SETTINGS.tz) if now is None else now
  dates = rrule(
    DAILY,
    dtstart=now - relativedelta(weekday=SU(-1), hour=0, minute=0, second=0, microsecond=0),
    until=now + relativedelta(weekday=SA(+1), hour=23, minute=59, second=59, microsecond=999999),
  )
  dates_part = "|".join(sorted({dt.strftime("%Y-%m-%d") for dt in dates}))
  return compile(
    r"^Automated-Schedule-Report_"
    r"(?P<timestamp>"
    rf"(?P<date>{dates_part})"
    r"_(?P<hour>\d{2})-(?P<minute>\d{2})-(?P<second>\d{2})"
    r")\.csv$"
  )


WEEK_DATA_EXPECTED_COLUMNS = (
  "Store",
  "Employee Name",
  "In Time",
  "Out Time",
  "Time Worked",
  "Hours Worked",
  "Date",
  "Store Number",
)

EMPLOYEE_INFO_EXPECTED_COLUMNS = (
  "Employee #",
  "First Name",
  "Last Name",
  "Status",
  "Manager",
  "Hire Date",
  "Group",
  "Work Type",
  "Notes",
  "Created",
  "Updated",
)


class ManifestEntry(NamedTuple):
  csv: Path
  pdf: Path


class RejectedEntry(NamedTuple):
  """An entry timeclock_entry_processor left out of every week, with the report's own text for its times."""

  store_number: StoreNum | None
  employee: str
  in_time: str
  out_time: str
  time_worked: str
  reasons: tuple[str, ...]


class ProcessorOutput(NamedTuple):
  weeks: dict[StoreNum, dict[date, ManifestEntry]]
  rejected: list[RejectedEntry]


class ScheduleReport(NamedTuple):
  path: Path
  week_ending: date  # Sunday ending the Monday-Sunday week the report covers


class OverUnderEntry(NamedTuple):
  store: StoreNum
  week_ending: date
  allotted_hours: int
  worked_hours: Decimal
  over_under_hours: Decimal  # positive for over, negative for under
  training_hours: Decimal
  pdf_path: Path
  csv_path: Path


class StoreHoursData(NamedTuple):
  allotted_hours: int
  training_hours_used: Decimal


async def _tee(src: StreamReader | None, buf: StringIO, dest: TextIO) -> None:
  if src is None:
    raise RuntimeError("Subprocess stdout or stderr is None; cannot tee output")
  async for line in src:
    decoded = line.decode()
    dest.write(decoded)
    dest.flush()
    buf.write(decoded)


_mp_queue: Queue | None = None


def _init_shared_queue(queue: Queue) -> None:
  # Runs inside the spawned manager server process to bind its own module-level
  # _mp_queue, since the parent process's global does not propagate to it.
  global _mp_queue
  _mp_queue = queue


class QueueManager(BaseManager):
  if TYPE_CHECKING:

    def get_shared_queue(self) -> Queue: ...

  async def __aenter__(self) -> Self:
    global _mp_queue
    _mp_queue = Queue()
    self.start(initializer=_init_shared_queue, initargs=(_mp_queue,))

    return self

  async def __aexit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: TracebackType | None) -> None:
    global _mp_queue
    self.shutdown()
    if _mp_queue is not None:
      _mp_queue.close()
      _mp_queue.join_thread()
      _mp_queue = None


def get_shared_queue() -> Queue:
  if _mp_queue is None:
    raise RuntimeError("Shared queue has not been initialized")
  return _mp_queue


MAX_STORENUM = 999


class TimeclockJob(JobBase):
  """Runs timeclock_entry_processor on the week's schedule report and emails over/under alerts."""

  sheet_tab_store_range = "'{sheet_name}'!R2C1:C1"
  sheet_tab_allotted_hours_range = "'{sheet_name}'!R2C3:C3"
  sheet_tab_training_range = "'{sheet_name}'!R2C7:C7"

  email_recipients = (
    # "denirosaco@sweetfiretobacco.com",
    # "jacob.ogden@sweetfiretobacco.com",
    # "franksaco@sweetfiretobacco.com",
    # "spt@sweetfiretobacco.com",
    # "pauline@sweetfiretobacco.com",
    "timeclockhoursreports@sweetfiretobacco.com",
  )

  def __post_init__(self) -> None:
    """Prepare folders, reset the manifest, and (re)create the subprocess playground symlinks."""
    self.output_folder = self.job_holding_folder / "output"
    self.manifest_path = self.job_holding_folder / "manifest.json"

    self.manifest_path.touch(exist_ok=True)
    self.output_folder.mkdir(exist_ok=True)
    TIMECLOCK_PLAYGROUND.mkdir(parents=True, exist_ok=True)

    # ensure manifest file is empty
    self.manifest_path.write_text("")

    SUBPROCESS_EMPLOYEE_INPUT.unlink(missing_ok=True)
    SUBPROCESS_FONT_INPUT.unlink(missing_ok=True)
    SUBPROCESS_OUTPUT_FOLDER.unlink(missing_ok=True)
    SUBPROCESS_PERSISTED_DATA_FOLDER.unlink(missing_ok=True)
    SUBPROCESS_MANIFEST_PATH.unlink(missing_ok=True)

    SUBPROCESS_EMPLOYEE_INPUT.symlink_to(SETTINGS.timeclock_employee_input_loc, target_is_directory=True)
    SUBPROCESS_FONT_INPUT.symlink_to(SETTINGS.timeclock_font_input_loc, target_is_directory=True)
    SUBPROCESS_OUTPUT_FOLDER.symlink_to(self.output_folder, target_is_directory=True)
    SUBPROCESS_PERSISTED_DATA_FOLDER.symlink_to(SETTINGS.persisted_dir_loc, target_is_directory=True)
    SUBPROCESS_MANIFEST_PATH.symlink_to(self.manifest_path, target_is_directory=False)

    register(SUBPROCESS_EMPLOYEE_INPUT.unlink, missing_ok=True)
    register(SUBPROCESS_FONT_INPUT.unlink, missing_ok=True)
    register(SUBPROCESS_OUTPUT_FOLDER.unlink, missing_ok=True)
    register(SUBPROCESS_PERSISTED_DATA_FOLDER.unlink, missing_ok=True)
    register(SUBPROCESS_MANIFEST_PATH.unlink, missing_ok=True)

    self.schedule_local_holding = self.job_holding_folder / "schedule_reports"
    self.schedule_local_holding.mkdir(exist_ok=True)

    self.reports_pickup_folder = self.reports_pickup_base_folder / "Automated Schedule Report"

  @property
  def client(self) -> Client:
    """A gspread client authorized with this job's service-account credentials."""
    return authorize(self.creds, http_client=BackOffHTTPClient)

  @override
  async def main_job(self, shift: timedelta | None = None) -> None:
    logger.info("TimeclockJob starting")
    next_report = await self.get_next_timeclock_report(shift)
    logger.info("Schedule report acquired: %s (week ending %s)", next_report.path.name, next_report.week_ending)

    manifest_data = await self.run_processor(next_report.path, next_report.week_ending)
    store_count = len(manifest_data.weeks)
    week_count = sum(len(weeks) for weeks in manifest_data.weeks.values())
    logger.info(
      "Processor complete: %d store(s), %d week(s) total, %d entr(ies) set aside", store_count, week_count, len(manifest_data.rejected)
    )

    overunder_data = self.calculate_overunder_hours(manifest_data.weeks)
    logger.info("Over/under calculation complete: %d result(s)", len(overunder_data))

    self.send_results(overunder_data, manifest_data.rejected)
    logger.info("TimeclockJob finished")

  async def get_next_timeclock_report(self, shift: timedelta | None = None) -> ScheduleReport:
    """Download the targeted week's newest schedule report from SFTP, rescheduling if none exists yet.

    The targeted week is the current Sunday-Saturday week, offset by `shift` when given (testing, or
    rerunning a previous week). Candidates are filtered by the generation timestamp in the filename
    *before* taking the newest, so a shifted run is never blinded by newer files from other weeks.

    The report covers the Monday-Sunday week before the one it was generated in (the vendor sends
    it the following Tuesday; manual re-sends come later that week), so its week ends on the last
    Sunday strictly before the generation date.
    """
    now = today(tzinfo=SETTINGS.tz)
    if shift is not None:
      now += shift
    pattern = assemble_schedule_report_filename_pattern(now)

    logger.debug("Connecting to FTP to retrieve schedule report from %s", self.reports_pickup_folder)
    with self.ftp_session("sft") as ftp:
      remote_files = list(ftp.listdir(self.reports_pickup_folder.as_posix()))
      logger.debug("Found %d remote file(s) in pickup folder", len(remote_files))

      filtered_files = filter(lambda f: pattern.match(f.filename), remote_files)

      try:
        youngest_file = max(filtered_files, key=lambda f: f.modified_time)
      except ValueError:
        raise CanRescheduleJobError(
          "Error in locating timeclock schedule report",
          reason=f"No schedule files for the targeted week in {self.reports_pickup_folder}",
          count_error=False,
        ) from None

      matched = pattern.match(youngest_file.filename)
      assert matched is not None
      timestamp = datetime.strptime(matched.group("timestamp"), "%Y-%m-%d_%H-%M-%S").replace(tzinfo=SETTINGS.tz)

      if self.check_if_this_week(timestamp, shift):
        remote_file = self.reports_pickup_folder / youngest_file.filename
        local_file = self.schedule_local_holding / youngest_file.filename
        logger.debug("Downloading report: %s", youngest_file.filename)

        with local_file.open("wb") as f:
          ftp.download_file(remote_file.as_posix(), f.write)

        logger.debug("Report downloaded to %s", local_file)
        return ScheduleReport(path=local_file, week_ending=timestamp.date() - timedelta(days=timestamp.weekday() + 1))

      else:
        raise CanRescheduleJobError(
          "No schedule files from the targeted week",
          reason=f"Youngest matching file {youngest_file.filename} (generated {timestamp}) is not from the targeted week",
          count_error=False,
        ) from None

  async def run_processor(self, csv_file: Path, week_ending: date | None = None) -> ProcessorOutput:
    """Run timeclock_entry_processor as a subprocess on the CSV and load the manifest it writes.

    With `week_ending`, the processor sets aside any entry clocked in outside that Monday-Sunday week,
    so a mis-dated entry can't make `calculate_overunder_hours` ask for a sheet tab that doesn't exist.
    """
    logger.info("Running timeclock_entry_processor on %s", csv_file.name)

    self.manifest_path.touch(exist_ok=True)
    self.manifest_path.write_text("")  # ensure manifest is empty before processing

    timeclock_exec = which("timeclock-entry-processor", path=str(Path(executable).parent))
    if timeclock_exec is None:
      raise FileNotFoundError("timeclock-entry-processor not found in venv scripts directory")

    key = token_bytes(32)

    exec_args = [
      timeclock_exec,
      str(csv_file),
      str(self.manifest_path),
      str(self.output_folder),
      key.hex(),
    ]
    if week_ending is not None:
      exec_args += ["--week-ending", week_ending.isoformat()]

    logger.debug("Launching queue manager for logging")

    manager = QueueManager(address=("127.0.0.1", 50000), authkey=key)

    manager.register("get_shared_queue", callable=get_shared_queue)

    logger.debug("Launching subprocess: %s", exec_args[0])
    stdout_buf = StringIO()
    stderr_buf = StringIO()
    subprocess_env = environ.copy()
    subprocess_env["COLUMNS"] = str(get_terminal_size().columns)

    logger.debug("Launching subprocess: %s", exec_args[0])

    async with manager:  # noqa: SIM117
      async with AsyncioQueueDrainer(get_shared_queue(), target="timeclock_entry_processor"):
        proc = await create_subprocess_exec(*exec_args, cwd=str(TIMECLOCK_PLAYGROUND), stdout=PIPE, stderr=PIPE, env=subprocess_env)

        t_out = create_task(_tee(proc.stdout, stdout_buf, sys_stdout))
        t_err = create_task(_tee(proc.stderr, stderr_buf, sys_stderr))

        await gather(t_out, t_err)

        returncode = await proc.wait()

    captured_stdout = stdout_buf.getvalue()
    captured_stderr = stderr_buf.getvalue()

    logger.debug("Subprocess exited with code %d", returncode)
    if returncode != 0:
      if captured_stderr:
        logger.error("timeclock_entry_processor stderr:\n%s", captured_stderr)
      if captured_stdout:
        logger.error("timeclock_entry_processor stdout:\n%s", captured_stdout)
      raise CalledProcessError(returncode, exec_args, captured_stdout, captured_stderr)

    return self.load_manifest(self.manifest_path)

  @staticmethod
  def load_manifest(manifest_path: Path) -> ProcessorOutput:
    """Parse the processor's manifest JSON into per-store, per-week output files and the entries it set aside."""
    # ensure that manifest file was created and has content
    if not manifest_path.exists() or manifest_path.stat().st_size == 0:
      raise RuntimeError(f"Expected manifest file at {manifest_path} was not created or is empty after processing")

    with manifest_path.open("r") as f:
      manifest = load(f)

    weeks = {
      int(store): {
        date.fromisoformat(week): ManifestEntry(csv=Path(entry["csv"]), pdf=Path(entry["pdf"])) for week, entry in store_weeks.items()
      }
      for store, store_weeks in manifest["stores"].items()
    }
    rejected = [RejectedEntry(**{**entry, "reasons": tuple(entry["reasons"])}) for entry in manifest["rejected_entries"]]
    return ProcessorOutput(weeks=weeks, rejected=rejected)

  def get_allotted_hours[Date_T: date](self, week_ending_dates: list[Date_T]) -> dict[Date_T, dict[StoreNum, StoreHoursData]]:
    """Fetch each week's per-store allotted and training hours from the Google Sheet tabs."""
    collected = {}

    logger.debug("Fetching allotted hours from Google Sheet (id=%s)", SETTINGS.allotted_hours_sheet_id)
    for week_ending in week_ending_dates:
      sheet_tab_name = f"Week Ending {week_ending.strftime('%m-%d-%Y')}"

      result = self.client.http_client.values_batch_get(
        id=SETTINGS.allotted_hours_sheet_id,
        ranges=[
          self.sheet_tab_store_range.format(sheet_name=sheet_tab_name),
          self.sheet_tab_allotted_hours_range.format(sheet_name=sheet_tab_name),
          self.sheet_tab_training_range.format(sheet_name=sheet_tab_name),
        ],
        params={
          "majorDimension": Dimension.rows,
          "valueRenderOption": ValueRenderOption.unformatted,
          "dateTimeRenderOption": DateTimeOption.formatted_string,
        },
      )

      allotted_hours = {}

      stores_col = result["valueRanges"][0].get("values", [])
      alloted_col = result["valueRanges"][1].get("values", [])
      training_col = result["valueRanges"][2].get("values", [])

      # replace all empty values with a list with a single None
      stores_col = [[None] if not row else row for row in stores_col]
      alloted_col = [[None] if not row else row for row in alloted_col]
      training_col = [[None] if not row else row for row in training_col]

      # ensure all three columns are padded to empty values up to the length of the longest column
      max_len = max(len(stores_col), len(alloted_col), len(training_col))

      stores_col.extend([[None]] * (max_len - len(stores_col)))
      alloted_col.extend([[None]] * (max_len - len(alloted_col)))
      training_col.extend([[None]] * (max_len - len(training_col)))

      for store, allotted_hrs, training_hrs in zip(stores_col, alloted_col, training_col, strict=False):
        if not store or not allotted_hrs:
          continue  # skip rows with missing values
        if store[0] is not None and not allotted_hrs[0] and not training_hrs[0]:
          # Placeholder row for a not-yet-open store: only the store number is filled in. Skipping
          # is equivalent to validating it -- downstream treats an absent store as 0 allotted and 0
          # training hours -- so this is not worth an error-level log line every week.
          logger.debug("Skipping placeholder row for store '%s' in allotted hours sheet '%s'", store[0], sheet_tab_name)
          continue
        try:
          validated_row = AllottedHoursModel.model_validate(
            {"store": store[0], "allotted_hours": allotted_hrs[0], "training_hours": training_hrs[0]}
          )
        except Exception:
          if allotted_hrs and allotted_hrs[0]:
            logger.warning(
              "Skipping row with invalid data in allotted hours sheet '%s' for store '%s'",
              sheet_tab_name,
              store[0] if store else "Unknown",
            )
          else:
            logger.exception(
              "Error validating allotted hours row for week ending %s: store=%s, allotted_hours=%s, training_hours=%s",
              week_ending,
              store,
              allotted_hrs,
              training_hrs,
            )
          continue
        allotted_hours[validated_row.store] = StoreHoursData(
          allotted_hours=validated_row.allotted_hours, training_hours_used=validated_row.training_hours
        )
      collected[week_ending] = allotted_hours

    logger.debug("Allotted hours fetched for %d store(s)", len(collected))
    return collected

  def calculate_overunder_hours(self, weeks_data: dict[StoreNum, dict[date, ManifestEntry]]) -> set[OverUnderEntry]:
    """Compare each store-week's worked hours against its allotment, yielding over/under entries."""
    overunder_data: set[OverUnderEntry] = set()
    logger.debug("Calculating over/under hours for %d store(s)", len(weeks_data))
    if not weeks_data:  # every entry was set aside
      return overunder_data

    dt_min = min(week for weeks in weeks_data.values() for week in weeks)
    dt_max = max(week for weeks in weeks_data.values() for week in weeks)

    until_anchor = dt_max + relativedelta(weekday=SU(+1), hour=23, minute=59, second=59, microsecond=999999)

    dtstart_anchor = dt_min - relativedelta(weekday=MO(-1), hour=0, minute=0, second=0, microsecond=0)

    valid_sheet_weeks = [dt.date() for dt in rrule(WEEKLY, dtstart=dtstart_anchor, until=until_anchor, byweekday=SU)]

    allotted_hours = self.get_allotted_hours(valid_sheet_weeks)

    employee_groups = read_csv(
      newest_manual_employee_list(),
      header=0,
      names=EMPLOYEE_INFO_EXPECTED_COLUMNS,
      usecols=(
        "Employee #",
        "Group",
      ),
      index_col="Employee #",
      dtype=str,
    )["Group"].to_dict()

    for store, weeks in weeks_data.items():
      for week, (week_csv, week_pdf) in weeks.items():
        store_allotted_hours_for_week = allotted_hours.get(week, {}).get(store)
        if store_allotted_hours_for_week:
          allotted_hrs = store_allotted_hours_for_week.allotted_hours or 0
          training_hrs = store_allotted_hours_for_week.training_hours_used or Decimal(0)
        else:
          allotted_hrs = 0
          training_hrs = Decimal(0)

        logger.debug("Processing store %s week ending %s", store, week.isoformat())
        week_df = read_csv(
          week_csv,
          header=0,
          names=WEEK_DATA_EXPECTED_COLUMNS,
          usecols=(
            # "Store Number",
            "Employee Name",
            "In Time",
            "Out Time",
            "Hours Worked",
          ),
          dtype=str,
        )

        week_df.loc[:, ["employee_id", "first_name", "last_name"]] = week_df["Employee Name"].str.extract(
          r"(?P<employee_id>\d+) - (?P<first_name>\w+) (?P<last_name>\w+)"
        )
        week_df.loc[:, "group"] = week_df["employee_id"].map(employee_groups)

        # map week_df "Hours Worked" to Decimal, treating non-convertible values as 0
        week_df["Hours Worked"] = week_df["Hours Worked"].map(lambda x: Decimal(x) if notna(x) else Decimal(0))

        week_worked_hours = Decimal(week_df["Hours Worked"].sum())

        overunder_data.add(
          OverUnderEntry(
            store=store,
            week_ending=week,
            allotted_hours=allotted_hrs,
            worked_hours=week_worked_hours,
            over_under_hours=(week_worked_hours - training_hrs) - allotted_hrs,
            training_hours=training_hrs,
            pdf_path=week_pdf,
            csv_path=week_csv,
          )
        )

    return overunder_data

  MAX_ALLOWED_OVER_HOURS = Decimal(1)
  MAX_ALLOWED_UNDER_HOURS = Decimal(-10)

  def send_results(self, overunder_data: set[OverUnderEntry], rejected_entries: Sequence[RejectedEntry] = ()):
    """Email an alert (with the store's PDF/CSV attached) for each store-week outside tolerance.

    Entries the processor set aside get one email of their own, listed as the timeclock system shows
    them so someone can correct them there; each affected store's alert says its hours are missing them.
    """
    logger.info("Preparing over/under alert emails")
    emails_to_send = []

    assert isinstance(SETTINGS.alerts_email, str), "SETTINGS.alerts_email must be a string"
    rejected_per_store = Counter(entry.store_number for entry in rejected_entries)
    if rejected_entries:
      logger.warning("%d timeclock entr(ies) were set aside by the processor", len(rejected_entries))
      listing = "\n\n".join(
        f"{'Unknown store' if e.store_number is None else f'SFT{e.store_number:0>3}'} - {e.employee}\n"
        f"  In: {e.in_time}\n"
        f"  Out: {e.out_time}\n"
        f"  Time Worked: {e.time_worked}\n"
        f"  Problem: {'; '.join(e.reasons)}"
        for e in rejected_entries
      )
      emails_to_send.append(
        prepare_email_message(
          EmailMessageParts(
            subject=f"Timeclock entries left out of the over/under hours report ({len(rejected_entries)})",
            body=(
              "These timeclock entries were left out of the hours used for this week's over/under alerts, because their "
              "times or hours can't be right. Please correct them in the timeclock system.\n\n"
              f"{listing}\n"
            ),
            from_addr=("SFT Bot", None, None, SETTINGS.alerts_email),
            to_addrs=self.email_recipients,
          )
        )
      )

    for store, week_ending, allotted_hours, worked_hours, over_under_hours, training_hrs, pdf_path, csv_path in sorted(
      overunder_data,
      key=lambda x: x.over_under_hours,
    ):
      if not (0 <= store < MAX_STORENUM):
        continue
      if self.MAX_ALLOWED_OVER_HOURS >= over_under_hours >= self.MAX_ALLOWED_UNDER_HOURS:
        logger.debug("Store %s week %s within tolerance (%.2f hrs), skipping", store, week_ending, over_under_hours)
        continue

      over_under_str = "Over" if over_under_hours > 0 else "Under"
      logger.info("Store %s week %s is %s by %.2f hrs", store, week_ending, over_under_str, abs(over_under_hours))
      message = (
        f"Store {store} is {over_under_str} allotted hours for the week ending {week_ending.isoformat()}.\n"
        f"  Allotted Hours: {allotted_hours}\n"
        f"  Worked Hours: {worked_hours}\n"
        f"  Training Hours used: {training_hrs}\n"
        f"  {over_under_str} Hours: {abs(over_under_hours)}\n"
      )
      if left_out := rejected_per_store[store]:
        message += (
          f"\nNote: {left_out} timeclock {'entry was' if left_out == 1 else 'entries were'} left out of these hours as invalid; "
          "see the separate 'Timeclock entries left out' email.\n"
        )

      emails_to_send.append(
        prepare_email_message(
          EmailMessageParts(
            subject=f"SFT{store:0>3} - Store {over_under_str} Allotted Hours by {abs(over_under_hours): >5} for Week Ending {week_ending.isoformat()}",
            body=message,
            from_addr=("SFT Bot", None, None, SETTINGS.alerts_email),
            to_addrs=self.email_recipients,
            attachments=[pdf_path, csv_path],
          )
        )
      )

    if emails_to_send:
      logger.info("Sending %d alert email(s)", len(emails_to_send))
      batch_send_emails(emails_to_send)
    else:
      logger.info("No stores outside tolerance; no alert emails sent")

  @staticmethod
  def _debug_get_fixed_timeclock_src() -> Path:
    # Standard library imports
    from site import getsitepackages

    # Resolve editable install source without relying on importing the package first.
    for site_dir in getsitepackages():
      site_path = Path(site_dir)
      for pth_file in site_path.glob("__editable__.timeclock_entry_processor-*.pth"):
        src_path = Path(pth_file.read_text(encoding="utf-8").strip())
        if src_path.exists():
          return src_path

    # Fallback: resolve from the installed module if .pth lookup is unavailable.
    # First party imports
    import timeclock_entry_processor

    return Path(timeclock_entry_processor.__file__).resolve().parents[1]

  @staticmethod
  def _create_fixed_env() -> dict[str, str]:
    # Standard library imports
    import os

    child_env = os.environ.copy()
    child_env["PWD"] = str(TIMECLOCK_PLAYGROUND)

    if __debug__:
      timeclock_src = TimeclockJob._debug_get_fixed_timeclock_src()
      existing_pythonpath = child_env.get("PYTHONPATH", "")
      child_env["PYTHONPATH"] = str(timeclock_src) if not existing_pythonpath else f"{timeclock_src}{os.pathsep}{existing_pythonpath}"

    return child_env

  async def test_job_specific_file(self, file: Path, week_ending: date | None = None) -> None:
    """Manually run the full pipeline on a specific local CSV (debug/testing helper)."""
    logger.info("TimeclockJob starting")
    logger.info("TimeclockJob starting with file: %s", file.name)

    manifest_data = await self.run_processor(file, week_ending)

    store_count = len(manifest_data.weeks)
    week_count = sum(len(weeks) for weeks in manifest_data.weeks.values())
    logger.info(
      "Processor complete: %d store(s), %d week(s) total, %d entr(ies) set aside", store_count, week_count, len(manifest_data.rejected)
    )

    overunder_data = self.calculate_overunder_hours(manifest_data.weeks)
    logger.info("Over/under calculation complete: %d result(s)", len(overunder_data))

    self.send_results(overunder_data, manifest_data.rejected)
    logger.info("TimeclockJob finished")

  def test_last_run(self, manifest_path: Path = CWD / "manifest.json") -> None:
    """Re-run the over/under calculation from an existing manifest (debug/testing helper)."""
    manifest_data = self.load_manifest(manifest_path)

    store_count = len(manifest_data.weeks)
    week_count = sum(len(weeks) for weeks in manifest_data.weeks.values())
    logger.info(
      "Processor complete: %d store(s), %d week(s) total, %d entr(ies) set aside", store_count, week_count, len(manifest_data.rejected)
    )

    overunder_data = self.calculate_overunder_hours(manifest_data.weeks)
    logger.info("Over/under calculation complete: %d result(s)", len(overunder_data))

    self.send_results(overunder_data, manifest_data.rejected)
    logger.info("TimeclockJob finished")


if __name__ == "__main__":
  # Third party imports
  import winloop as asyncio

  # First party imports
  from aeth_ext import initialize

  initialize(asyncio=True, logging="socket")
  # csv_file = CWD / "Time-Clock-Entry-Report_2026-05-14_19-31-12.csv"
  # TimeclockJob().run_processor(csv_file)
  # from scheduled_report_aggregator.custom_types import DayOfWeek
  # from scheduled_report_aggregator.scheduler_config import Scheduler

  # scheduler = Scheduler.init_scheduler()

  job = TimeclockJob()
  # job.init_job(
  #   scheduler=scheduler,
  #   job_id="test",
  #   **CronArgs(day_of_week=DayOfWeek.TUESDAY, hour=9, minute=0, second=0),
  # )

  # result = job.calculate_overunder_hours(job.load_manifest(CWD / "manifest.json"))
  # job.send_results(result)

  # job.get_allotted_hours([date(2026, 7, 26)])

  asyncio.run(job.main_job())
  # inp_file = CWD / "example files" / "Automated-Schedule-Report_2026-07-07_12-00-28.csv"

  # asyncio.run(job.test_job_specific_file(inp_file))
  # job.test_last_run()
  # asyncio.run(
  #   job.run_processor(HOLDING_FOLDER / "timeclockjob" / "schedule_reports" / "Automated-Schedule-Report_2026-07-28_12-02-37.csv")
  # )
