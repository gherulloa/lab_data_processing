"""RiverLab hourly dissolved-oxygen reporting application."""

from __future__ import annotations

import argparse
import csv
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence


MIN_VALID_READINGS = 10
MIN_VALID_DO_MG_L = 0.0
MAX_VALID_DO_MG_L = 20.0
LOW_OXYGEN_THRESHOLD_MG_L = 5.0
REPORTING_START_UTC = datetime(2026, 6, 14, 8, tzinfo=timezone.utc)
REPORTING_END_UTC = datetime(2026, 6, 14, 14, tzinfo=timezone.utc)
STATION_IDS = ("ST-01", "ST-02", "ST-03")

INPUT_COLUMNS = (
    "record_id",
    "station_id",
    "sensor_id",
    "observed_at_utc",
    "received_at_utc",
    "sequence_no",
    "dissolved_oxygen_mg_l",
)
OUTPUT_COLUMNS = (
    "station_id",
    "hour_start_utc",
    "unique_reading_count",
    "valid_reading_count",
    "hourly_mean_do_mg_l",
    "quality_status",
    "low_oxygen_alert",
)


@dataclass(frozen=True)
class Reading:
    record_id: str
    station_id: str
    sensor_id: str
    observed_at_utc: datetime
    received_at_utc: datetime
    sequence_no: int
    dissolved_oxygen_mg_l: str | None


@dataclass
class HourlySummary:
    station_id: str
    hour_start_utc: datetime
    unique_reading_count: int
    valid_reading_count: int
    hourly_mean_do_mg_l: float | None
    quality_status: str
    low_oxygen_alert: bool = False


def _parse_utc_timestamp(value, column, line_number):
    try:
        timestamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid {column} timestamp {value!r}") from exc
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def load_readings(input_path):
    readings: list[Reading] = []
    with Path(input_path).open("r", newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames is None:
            raise ValueError("input CSV is missing its header row")
        missing_columns = set(INPUT_COLUMNS).difference(reader.fieldnames)
        if missing_columns:
            raise ValueError(
                "input CSV is missing required columns: "
                + ", ".join(sorted(missing_columns))
            )

        for line_number, row in enumerate(reader, start=2):
            try:
                observed_at = _parse_utc_timestamp(
                    row["observed_at_utc"] or "", "observed_at_utc", line_number
                )
                received_at = _parse_utc_timestamp(
                    row["received_at_utc"] or "", "received_at_utc", line_number
                )
            except ValueError as exc:
                print(
                    f"Warning: {input_path}:{line_number}: {exc}; row skipped",
                    file=sys.stderr,
                )
                continue

            try:
                sequence_no = int(row["sequence_no"])
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"{input_path}:{line_number}: sequence_no must be an integer"
                ) from exc

            station_id = (row["station_id"] or "").strip()
            sensor_id = (row["sensor_id"] or "").strip()
            record_id = (row["record_id"] or "").strip()
            if not station_id or not sensor_id or not record_id:
                raise ValueError(
                    f"{input_path}:{line_number}: record_id, station_id, "
                    "and sensor_id must not be empty"
                )

            raw_value = row["dissolved_oxygen_mg_l"]
            readings.append(
                Reading(
                    record_id=record_id,
                    station_id=station_id,
                    sensor_id=sensor_id,
                    observed_at_utc=observed_at,
                    received_at_utc=received_at,
                    sequence_no=sequence_no,
                    dissolved_oxygen_mg_l=(
                        raw_value.strip() if raw_value is not None else None
                    ),
                )
            )
    return readings


def deduplicate_readings(readings):
    selected: dict[tuple[str, str, datetime], Reading] = {}
    for reading in readings:
        key = (
            reading.station_id,
            reading.sensor_id,
            reading.observed_at_utc,
        )
        current = selected.get(key)
        if current is None or reading.sequence_no > current.sequence_no:
            selected[key] = reading
    return list(selected.values())


def validate_reading(reading):
    if reading.dissolved_oxygen_mg_l is None:
        return None
    try:
        value = float(reading.dissolved_oxygen_mg_l)
    except ValueError:
        return None
    if (
        not math.isfinite(value)
        or value < MIN_VALID_DO_MG_L
        or value > MAX_VALID_DO_MG_L
    ):
        return None
    return value


def group_readings_by_hour(
    readings,
    period_start_utc: datetime = REPORTING_START_UTC,
    period_end_utc: datetime = REPORTING_END_UTC,
):
    grouped: dict[tuple[str, datetime], list[Reading]] = {}
    for reading in readings:
        observed_at = reading.observed_at_utc
        if not period_start_utc <= observed_at < period_end_utc:
            continue
        hour_start = observed_at.replace(minute=0, second=0, microsecond=0)
        grouped.setdefault((reading.station_id, hour_start), []).append(reading)
    return grouped


def calculate_hourly_mean(readings,):
    values = [
        value
        for reading in readings
        if (value := validate_reading(reading)) is not None
    ]
    if len(values) < MIN_VALID_READINGS:
        return len(values), None, "INSUFFICIENT_DATA"
    return len(values), sum(values) / len(values), "COMPLETE"


def generate_alerts(summaries):
    for summary in summaries:
        summary.low_oxygen_alert = (
            summary.quality_status == "COMPLETE"
            and summary.hourly_mean_do_mg_l is not None
            and summary.hourly_mean_do_mg_l < LOW_OXYGEN_THRESHOLD_MG_L
        )


def process_readings(readings):
    unique_readings = deduplicate_readings(readings)
    grouped = group_readings_by_hour(unique_readings)
    summaries: list[HourlySummary] = []

    hour_count = int(
        (REPORTING_END_UTC - REPORTING_START_UTC) / timedelta(hours=1)
    )
    for station_id in STATION_IDS:
        for hour_index in range(hour_count):
            hour_start = REPORTING_START_UTC + timedelta(hours=hour_index)
            hour_readings = grouped.get((station_id, hour_start), [])
            valid_count, mean, status = calculate_hourly_mean(hour_readings)
            summaries.append(
                HourlySummary(
                    station_id=station_id,
                    hour_start_utc=hour_start,
                    unique_reading_count=len(hour_readings),
                    valid_reading_count=valid_count,
                    hourly_mean_do_mg_l=mean,
                    quality_status=status,
                )
            )

    generate_alerts(summaries)
    return summaries


def _format_hour(timestamp):
    return timestamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")


def write_report(summaries, output_path):
    with Path(output_path).open("w", newline="", encoding="utf-8") as destination:
        writer = csv.DictWriter(destination, fieldnames=OUTPUT_COLUMNS)
        writer.writeheader()
        for summary in summaries:
            writer.writerow(
                {
                    "station_id": summary.station_id,
                    "hour_start_utc": _format_hour(summary.hour_start_utc),
                    "unique_reading_count": summary.unique_reading_count,
                    "valid_reading_count": summary.valid_reading_count,
                    "hourly_mean_do_mg_l": (
                        f"{summary.hourly_mean_do_mg_l:.2f}"
                        if summary.hourly_mean_do_mg_l is not None
                        else ""
                    ),
                    "quality_status": summary.quality_status,
                    "low_oxygen_alert": str(summary.low_oxygen_alert).upper(),
                }
            )


def main(argv: Sequence[str] | None = None):
    parser = argparse.ArgumentParser(
        description="Create RiverLab hourly dissolved-oxygen summaries."
    )
    parser.add_argument("input_csv", type=Path, help="path to sensor readings CSV")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="output CSV path (default: <input>_hourly_report.csv)",
    )
    args = parser.parse_args(argv)
    output_path = args.output or args.input_csv.with_name(
        f"{args.input_csv.stem}_hourly_report.csv"
    )

    try:
        readings = load_readings(args.input_csv)
        summaries = process_readings(readings)
        write_report(summaries, output_path)
    except (OSError, ValueError, csv.Error) as exc:
        print(f"RiverLab processing failed: {exc}", file=sys.stderr)
        return 1

    print(f"Wrote {len(summaries)} hourly rows to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
